"""Own events, timers, and safe lifecycle; related: climate.py, actuator.py, storage.py, thermal_model.py."""

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time as ClockTime, timedelta
from functools import partial
import logging
from math import exp, floor, isfinite
import time
from zoneinfo import ZoneInfo

from .actuator import SwitchActuator
from .const import (
    CONF_CLIMATE_HIGH, CONF_CLIMATE_LOW, CONF_HEATER, CONF_MODE, CONF_OUTDOOR_TEMPERATURE_SENSOR,
    CONF_SUNRISE_WEATHER_ENTITY, CONF_TEMPERATURE_SENSOR, CONF_ZONES,
    CONF_WORKDAY, CONF_TOMORROW,
    MIN_PEAK_OBSERVATION_HOURS, MAX_PEAK_OBSERVATION_HOURS,
    MODE_MULTI_ZONE_INTEGRATED, DEFAULT_PREDICTION_MODE, DOMAIN,
    HEATER_RECOVERY_OVERRIDE_GRACE, HEATER_UNAVAILABLE_DELAY, PREDICTION_MODES, OFF_MODELS,
    MAX_CLOCK_SKEW_SECONDS, MAX_PERSISTED_TIMER_FUTURE, MAX_PERSISTED_TIMER_PAST,
    OVERHEAT_TEMPERATURE, RECOVERY_INTERVAL, STARTUP_RETRY_INTERVAL, STARTUP_SETTLE_SECONDS,
)
from .controller import Decision, Settings, ThermostatController, temperature_celsius
from .curve_learning import (
    BUCKET_SECONDS, MIN_RUNTIME_SAMPLES, SOLAR_START_DELAY_SECONDS,
    CurveCycle, CurveStandards, CurveTracker, SolarGainObservation,
)
from .curve_storage import CYCLE_RETENTION_DAYS, FORECAST_HISTORY_BACKFILL, HEATER_HISTORY_BACKFILL, CurveStore
from .history import ThermalObservation, peak_profile
from .extension_history import ExtensionHistory, copy_evidence, plan_evidence, saving_evidence
from . import operation_history_backfill
from . import morning_optimizer
from .predictive_off_control import PredictiveOffControl
from .start_feedback import shadow_feedback
from .start_learning import StartTrace, below_prediction, compare_delay, delay_context, start_delay
from .start_minimum import minimum_forecast
from .natural_cooling import NaturalCooling
from .departure_cooling import DepartureObserver, morning_runtime, regular_coverage, safe_until, solar_deadline
from .storage import RuntimeStore, ThermalLearningStore
from . import startup_diagnostics
from .thermal_model import ThermalLearningModel
from .peak_prediction import ForecastCalibration, HYBRID_VERSION, WEIGHTED_VERSION, primary_peak_snapshot, valid_peak_snapshot, valid_forecast

_LOGGER = logging.getLogger(__name__)
MIN_PREDICTIVE_ACTIVATION_SAMPLES = 10


@dataclass(frozen=True)
class PredictiveStop:
    """Keep the original OFF decision through delayed actuator confirmation."""

    cycle_id: str
    target: float
    forecast: dict
    sunrise_saving: bool
    sunrise_response_minutes: float | None = None


class HeatingRuntime(PredictiveOffControl):
    """Run one standalone thermostat on HA's event loop with one actuator owner."""

    # Keep preset and effective tolerances in one place. Related: controller.py, switch.py.
    @property
    def preset(self):
        return self.controller.preset

    @preset.setter
    def preset(self, value):
        self.controller.preset = value

    def __init__(self, hass, entry, settings: Settings) -> None:
        self.hass, self.entry = hass, entry
        # Never restore a workday extension across restarts. Related: predictive_off_control.py.
        self._morning_limit = self._morning_tick = None
        self.heaters = (
            tuple(zone[CONF_HEATER] for zone in entry.data.get(CONF_ZONES, []))
            if entry.data.get(CONF_MODE) == MODE_MULTI_ZONE_INTEGRATED
            else (entry.data[CONF_HEATER],)
        )
        self.heater = self.heaters[0]
        # Climate setpoints are stored in °C. See config_flow.py and actuator.py.
        self.climate_targets = (
            {False: entry.options[CONF_CLIMATE_LOW], True: entry.options[CONF_CLIMATE_HIGH]}
            if self.heater.startswith("climate.") else None
        )
        self._heater_states: dict[str, bool | None] = {
            entity_id: None for entity_id in self.heaters
        }
        self._heater_unavailable_started: float | None = None
        # Hold learning reports until heater continuity is verified; related: curve_learning.py, history.py.
        self._learning_outage_deadline: float | None = None
        self._learning_outage_reports: list[Callable[[], None]] = []
        self._confirmed_on_since: float | None = None
        self._maximum_on_deadline: float | None = None
        self._runtime_limit_stop_pending = False
        # Extended after each confirmed ON→OFF edge: configured minimum is a
        # floor, while a long floor-heating run gets a configurable interval to coast.
        self._minimum_off_until: float | None = None
        self._restored_climate_off_at: float | None = None
        self._reload_off_until = 0.0
        # Follow the selected indoor sensor after the safe reload; related: __init__.py, config_flow.py.
        self.sensor = entry.options.get(CONF_TEMPERATURE_SENSOR, entry.data[CONF_TEMPERATURE_SENSOR])
        self.temperature_last_reported = None
        # Collection-only observer; never queried by a predictor. Related: natural_cooling.py, storage.py.
        self.natural_cooling = NaturalCooling()
        self._natural_cooling_writes = set()
        options = entry.options
        self.outdoor_sensor = options.get(CONF_OUTDOOR_TEMPERATURE_SENSOR)
        self.sunrise_weather_entity = options.get(CONF_SUNRISE_WEATHER_ENTITY)
        self.workday_sensor = options.get(CONF_WORKDAY)
        self.tomorrow_workday_sensor = options.get(CONF_TOMORROW)
        self.morning_plan = {}
        # Track observed deferral separately from the control plan. Related: storage.py, curve_storage.py.
        self._saving_wait = None
        self._saving_start = None
        self._saving_review_reason = None
        self._solar_observation: SolarGainObservation | None = None
        self._solar_sunrise: float | None = None
        self._solar_finished: float | None = None
        # Share five-minute snapshots across control and learning; related: controller.py, history.py.
        self._optional_sensors = {
            entity_id for entity_id in (
                self.outdoor_sensor,
            ) if entity_id
        }
        self._sensor_samples: dict[str, object | None] = {}
        self._sensor_misses: dict[str, int] = {}
        self._next_sensor_check = 0.0
        self.controller = ThermostatController(settings)
        self.peak_observation_seconds = settings.peak_observation_hours * 3600
        self.observation = ThermalObservation(
            max_report_gap=settings.sensor_timeout,
            max_peak_wait_seconds=self.peak_observation_seconds,
        )
        self.store = RuntimeStore(hass, entry.entry_id)
        self.learning_store = ThermalLearningStore(hass, entry.entry_id)
        self.thermal_model = ThermalLearningModel()
        self.preset = "home"
        self.prediction_on = False
        self.prediction_mode = DEFAULT_PREDICTION_MODE
        self.controller.prediction_on = self.prediction_on
        self.controller.prediction_mode = self.prediction_mode
        self.sunrise_enabled = False
        self.departure_time = ClockTime()
        self.departure = DepartureObserver()
        self.automatic_saving = False
        self._sunrise_daylight = False
        self._sunrise_anticipated = False
        self._reprice_extension_spent = 0.0
        self._sunrise_diagnostic = None
        self._predictive_stop: PredictiveStop | None = None
        self._sunrise_coast = False
        self.start_prediction = {"status": "insufficient_data", "predicted_minimum": None}
        self._start_request = None
        # Diagnostic history never enters the predictive request. Related: start_learning.py.
        self._start_trace = StartTrace()
        self.heating_prediction_info = {"model": None}
        # Curve observation is separate from the existing thermal model and actuator.
        # Related: curve_learning.py, curve_storage.py, select.py.
        self.curve_tracker = CurveTracker(
            self.peak_observation_seconds, minimum_heating_seconds=self.controller.settings.minimum_on_time,
        )
        self.curve_store = (
            CurveStore(hass, entry.entry_id, settings.peak_observation_hours * 60)
            if callable(getattr(getattr(hass, "config", None), "path", None)) else None
        )
        self._curve_tasks: set[asyncio.Task] = set()
        self._curve_cleanup_at = 0.0
        self.curve_fallback_reason: str | None = None
        self._curve_storage_failed = False
        self._off_predictions: dict = {}
        self._off_peak_deadlines: dict = {}
        self.last_peak_comparison: dict | None = None
        self.last_cooling_prediction: dict | None = None
        # Correct repeatable model under/over-prediction without allowing an unbounded shift.
        self.prediction_bias = {"curve": 0.0, "existing": 0.0}
        # Keep recent confirmed Peak errors as the empirical prediction-quality signal.
        # Related: storage.py, climate.py, frontend/panel.js.
        self.prediction_errors = {"curve": [], "existing": []}
        # Keep the new predictor's validation separate from legacy errors; related: storage.py, peak_prediction.py.
        self.additive_feedback = {"bias": 0.0, "errors": []}
        self.hybrid_feedback = {"bias": 0.0, "errors": []}
        self._hybrid_calibration = ForecastCalibration()
        # Keep optional review evidence separate from control. Related: extension_history.py, storage.py.
        self._extension_history = ExtensionHistory()
        self._extension_review_context = None
        self._pending_plan_changes = []
        self._plan_change_dropped = 0
        self._residual_wait_context = None
        self._off_peak_forecast = None
        # Retain confirmed OFF diagnostics after control forecasts expire; related: sensor.py, storage.py.
        self._off_prediction_confidences: dict = {}
        self.last_off_prediction: dict | None = None
        self._off_diagnostic_at: float | None = None
        self.off_prediction: dict | None = None
        # The learned cutoff has one deadline for each active heating cycle.
        self._runtime_off_started_at: float | None = None
        self._runtime_off_planned_at: float | None = None
        self.runtime_off_plan: dict | None = None
        self._restored_runtime_off_plan = False
        self._off_transition_pending = False
        self._heater_recovery_deadlines: dict[str, float | None] = {}
        self._recovery_overrides: dict[str, tuple[bool, bool]] = {}
        # Return to the previous mode after a genuine manual override; related: _latch_external_override.
        self._external_override_resume_mode: str | None = None
        self._override_recovery_deadline: float | None = None
        self.actuator = SwitchActuator(
            self._send, self._queue_evaluate, self._fault, hass.loop.time,
            confirmed=self._climate_confirmed if self.climate_targets is not None else None,
            confirmation_delay=settings.climate_command_wait if self.climate_targets is not None else 0,
            command_confirmed=self._climate_command_confirmed if self.climate_targets is not None else None,
            stability_state=self._climate_raw_state if self.climate_targets is not None else None,
            stability_seconds=3 if self.climate_targets is not None else 0,
        )
        self.decision = Decision(False, "STARTUP")
        self.started = False
        self._closed = False
        self._timer = None
        self._queued = None
        self._climate_target_timer = None
        self._start_lock = asyncio.Lock()
        self._learning_reset_lock = asyncio.Lock()
        self._learning_reset_pending = False
        self._learning_reset_in_progress = False
        self._unsubs: list[Callable[[], None]] = []
        # The HA stop listener is one-shot; keep it apart so it is never removed twice.
        self._stop_unsub: Callable[[], None] | None = None
        self._listeners: set[Callable[[], None]] = set()
        # Bounded startup settle, persisted temperature fallback, and restart resume state.
        self._wall_clock_offset = time.time() - hass.loop.time()
        self._startup_started_at: float | None = None
        self._startup_settle_until: float | None = None
        self._ha_started = False
        self._startup_sensor_ready = False
        self._startup_heater_ready = False
        self._next_learning_sample = 0.0
        self._startup_persisted_temperature: float | None = None
        self._startup_persisted_temperature_at: float | None = None
        self._last_valid_temperature: float | None = None
        self._last_valid_temperature_at: float | None = None
        self._pending_operating_state: dict | None = None
        self._pending_reset_off_wait = False
        self._pending_tracker_restore: tuple[float, dict, set[str]] | None = None
        self._startup_resumed_on = False
        self._startup_forced_off = False
        # Set when this runtime hands a running heater to the next runtime; related: __init__.py.
        self._heater_held_on = False
        self._startup_held_on = False

    @property
    def in_startup_settle(self) -> bool:
        """Return whether startup settle grace is currently active."""
        return (self.started and self._startup_settle_until is not None
                and self.hass.loop.time() < self._startup_settle_until)

    def _startup_sensor_waiting(self, now: float) -> bool:
        return (self.started and not self._startup_sensor_ready
                and self._startup_settle_until is not None and now < self._startup_settle_until)

    def _startup_heater_waiting(self, now: float) -> bool:
        return (self.started and not self._startup_heater_ready
                and self._startup_settle_until is not None and now < self._startup_settle_until)

    @property
    def startup_waiting(self) -> bool:
        """Return whether startup is still waiting for indoor sensor or heater entities."""
        return startup_diagnostics.startup_waiting(
            self.in_startup_settle, self._startup_sensor_ready, self._startup_heater_ready,
        )

    @property
    def startup_waiting_entities(self) -> list[str]:
        """List entities still unavailable during the startup settle window."""
        return startup_diagnostics.startup_waiting_entities(
            self.in_startup_settle, self._startup_sensor_ready, self._startup_heater_ready,
            self.sensor, self.heaters, self._heater_states,
        )

    @property
    def startup_status(self) -> str | None:
        """Expose a concise startup grace diagnostic for climate attributes; related: climate.py."""
        return startup_diagnostics.startup_status(
            self.in_startup_settle, self._startup_sensor_ready, self._startup_heater_ready,
        )

    def _can_startup_hold(self, now: float, wall_now: float) -> bool:
        """Hold a confirmed resumed ON run during startup settle while the indoor sensor is late."""
        if (not self.started or self._startup_sensor_ready
                or self._startup_settle_until is None or now >= self._startup_settle_until):
            return False
        if (self.actuator.observed is not True or not self._startup_resumed_on
                or not self.controller.startup_off_seen
                or self.controller.mode not in ("heat", "auto")
                or self.controller.stopping or self.controller.faults or self.controller.sensor_fault
                or self._predictive_stop is not None):
            return False
        if now < self._extended_off_deadline():
            return False
        temp = self._startup_persisted_temperature
        temp_at = self._startup_persisted_temperature_at
        if (temp is None or temp_at is None
                or not (-MAX_CLOCK_SKEW_SECONDS <= wall_now - temp_at <= self.controller.settings.sensor_timeout)):
            if not self._startup_sensor_ready:
                self._startup_persisted_temperature = None
                self._startup_persisted_temperature_at = None
                self.controller.temperature = None
            return False
        if temp >= OVERHEAT_TEMPERATURE:
            self.controller.faults.add("overheat")
            return False
        return self.controller.temperature == temp

    def _mono_to_wall(self, mono: float | None) -> float | None:
        """Convert monotonic time to a stable UTC epoch without sub-second jitter."""
        if mono is None or not isfinite(mono):
            return None
        current_offset = time.time() - self.hass.loop.time()
        if abs(current_offset - self._wall_clock_offset) > 2.0:
            self._wall_clock_offset = current_offset
        return round(mono + self._wall_clock_offset, 1)

    async def async_start(self, *, clear_idle_reload_wait: bool = True) -> None:
        """Serialize entity-triggered starts so shared state initializes once."""
        async with self._start_lock:
            await self._async_start_locked(clear_idle_reload_wait=clear_idle_reload_wait)

    async def _async_start_locked(self, *, clear_idle_reload_wait: bool) -> None:
        """Restore intent, subscribe, and establish a new startup OFF baseline."""
        if self.started:
            return
        from homeassistant.core import callback
        from homeassistant.helpers.start import async_at_started

        data = await self.store.load(
            default_target=self.controller.settings.home_temperature,
            home_temperature=self.controller.settings.home_temperature,
            away_temperature=self.controller.settings.away_temperature,
        )
        self.controller = ThermostatController(self.controller.settings)
        self.observation = ThermalObservation(
            max_report_gap=self.controller.settings.sensor_timeout,
            max_peak_wait_seconds=self.peak_observation_seconds,
        )
        self.thermal_model = ThermalLearningModel()
        try:
            learned = await self.learning_store.load()
            if learned is not None:
                self.thermal_model = ThermalLearningModel.from_snapshot(learned)
        except Exception as err:
            _LOGGER.warning("Thermal model could not be restored (%s); restarting learning", type(err).__name__)
        self.controller.target, self.controller.mode = data["target"], data["mode"]
        self.preset = data["preset"]
        self.prediction_on = data["prediction_on"]
        self.prediction_mode = data["prediction_mode"]
        self.controller.prediction_on = self.prediction_on
        self.controller.prediction_mode = self.prediction_mode
        self.sunrise_enabled = data["sunrise_enabled"]
        self.departure_time = ClockTime.fromisoformat(data.get("departure_time", "00:00:00"))
        self.departure = DepartureObserver(data.get("departure_history"), state=data.get("departure_state"))
        self.natural_cooling = NaturalCooling(data.get("natural_cooling"), restart=True)
        self._departure_event_sequence = self.departure.sequence
        self.automatic_saving = data.get("automatic_saving") is True
        self._predictive_stop = None
        self._sunrise_coast = False
        self.curve_tracker = CurveTracker(
            self.peak_observation_seconds, minimum_heating_seconds=self.controller.settings.minimum_on_time,
        )
        self.curve_tracker.preset = self.preset
        self.last_peak_comparison = data.get("last_peak_comparison")
        self._extension_history = ExtensionHistory((data.get("operating_state") or {}).get("extension_history"))
        self._pending_plan_changes = (data.get("operating_state") or {}).get("plan_changes") or []
        self._plan_change_dropped = (data.get("operating_state") or {}).get("plan_change_dropped", 0)
        self.last_cooling_prediction = data.get("last_cooling_prediction")
        self.prediction_bias = data["prediction_bias"]
        self.additive_feedback = data.get("additive_feedback", {"bias": 0.0, "errors": []})
        self.hybrid_feedback = data.get("hybrid_feedback", {"bias": 0.0, "errors": []})
        self.prediction_errors = data["prediction_errors"]
        self.last_off_prediction = data.get("last_off_prediction")
        self._off_diagnostic_at = None
        self._off_prediction_confidences = {}
        self._off_predictions = {}
        self._off_peak_deadlines = {}
        self._curve_storage_failed = False
        if self.curve_store is not None:
            try:
                await self.curve_store.open()
                await self.curve_store.cleanup()
                self._restore_control_feedback()
            except Exception as err:
                _LOGGER.error("Curve storage could not be opened (%s)", type(err).__name__)
                self._curve_storage_failed = True
                self.curve_store = None
        self.controller.faults = set(data["faults"])
        self.controller.auto_external_override = data.get("auto_external_override", False)
        self._heater_recovery_deadlines.clear()
        self._recovery_overrides.clear()
        self._learning_reset_pending = data.get("learning_reset_pending", False)
        if self._learning_reset_pending:
            try:
                await self._finish_learning_reset()
            except Exception as err:
                _LOGGER.error("Could not resume learning reset (%s)", type(err).__name__)
        self._closed = False
        self.started = True
        now = self.hass.loop.time()
        wall_now = time.time()
        self._wall_clock_offset = wall_now - now
        # Resume a persisted external override recovery countdown after restart; related: storage.py.
        self._external_override_resume_mode = None
        self._override_recovery_deadline = None
        recovery = data.get("external_override_recovery")
        if (isinstance(recovery, dict) and self.controller.mode == "off"
                and "external_override" in self.controller.faults
                and self.controller.settings.external_override_auto_recovery_minutes > 0):
            remaining = recovery["deadline"] - wall_now
            if remaining <= MAX_PERSISTED_TIMER_FUTURE:
                self._external_override_resume_mode = recovery["mode"]
                self._override_recovery_deadline = now + max(0.0, remaining)
        self._startup_started_at = now
        # Begin the recovery deadline at HA started, not at integration setup.
        # Related: const.py, tests/components/adaptive_floor_heating/test_restart_resume.py.
        self._ha_started = False
        self._startup_settle_until = float("inf")
        self._startup_sensor_ready = False
        self._startup_heater_ready = False
        saved_temp = data.get("last_temperature")
        saved_temp_at = data.get("last_temperature_at")
        if (saved_temp is not None and saved_temp_at is not None
                and -MAX_CLOCK_SKEW_SECONDS <= wall_now - saved_temp_at <= self.controller.settings.sensor_timeout):
            self._startup_persisted_temperature = saved_temp
            self._startup_persisted_temperature_at = saved_temp_at
            self._last_valid_temperature = saved_temp
            self._last_valid_temperature_at = saved_temp_at
        else:
            self._startup_persisted_temperature = None
            self._startup_persisted_temperature_at = None
            self._last_valid_temperature = None
            self._last_valid_temperature_at = None
        self._pending_operating_state = None
        self._pending_reset_off_wait = False
        self._pending_tracker_restore = None
        self._startup_resumed_on = False
        self._startup_forced_off = False
        self._startup_held_on = False
        if isinstance(self.curve_store, CurveStore) and not self._learning_reset_pending:
            try:
                self._pending_tracker_restore = await self.curve_store.take_pending_tracker()
            except Exception as err:
                _LOGGER.warning("Pending curve cycle could not be loaded (%s)", type(err).__name__)
        self._curve_cleanup_at = now + 24 * 3600
        self._sensor_samples.clear()
        self._sensor_misses.clear()
        self._next_sensor_check = now
        self._next_learning_sample = now + BUCKET_SECONDS
        self._read_current_temperature(now, learn=False)

        # Re-evaluate solar weather even without a workday schedule.
        # Related: config_flow.py, predictive_off_control.py, test_runtime.py.
        schedule_entities = {"sun.sun"}
        if self.sunrise_weather_entity:
            schedule_entities.add(self.sunrise_weather_entity)
        if self.workday_sensor:
            schedule_entities.update(x for x in (self.workday_sensor, self.tomorrow_workday_sensor) if x)

        @callback
        def event_filter(data):
            if data.get("entity_id") in schedule_entities:
                return getattr(data.get("new_state"), "state", None) != getattr(data.get("old_state"), "state", None)
            return data.get("entity_id") in self.heaters

        @callback
        def event_received(event):
            if event.data.get("entity_id") in schedule_entities:
                self.evaluate()
            else:
                self._state_event(event.data)

        self._unsubs.append(self.hass.bus.async_listen(
            "state_changed", event_received, event_filter=event_filter
        ))
        self._unsubs.append(self.hass.bus.async_listen(
            "state_reported", event_received,
            event_filter=event_filter,
        ))
        self._stop_unsub = self.hass.bus.async_listen_once(
            "homeassistant_stop", self._shutdown
        )
        for entity_id in self.heaters:
            self._heater_states[entity_id] = self._heater_state(
                self.hass.states.get(entity_id)
            )
        any_heater_missing = any(state is None for state in self._heater_states.values())
        self._startup_heater_ready = not any_heater_missing
        observed = self._aggregate_heater_state()
        self.actuator.observe(observed, initial=True)
        self._record_confirmed_run(observed, self.actuator.changed_at)
        if isinstance(self.curve_store, CurveStore):
            stamp = time.time()
            self._queue_operation("heater", stamp, {"on": observed})
            if not self._learning_reset_pending:
                self._track_operation(self._backfill_forecast_history(
                    self.curve_store, deepcopy(self.last_off_prediction), deepcopy(self.last_cooling_prediction),
                ))
                self._track_operation(self._backfill_heater_history(self.curve_store, stamp))
        # Carry a new stop through reload or reinstallation; related: __init__.py, controller.py.
        reload_off = self.hass.data.get(DOMAIN, {}).get("reload_off", {})
        reset_off_wait = clear_idle_reload_wait and any(heater in reload_off for heater in self.heaters)
        stopped_at = []
        self._reload_off_until = 0.0
        for heater in self.heaters:
            stop = reload_off.get(heater)
            if stop is not None:
                off_at, deadline = stop
                deadline = max(deadline, off_at + self.controller.settings.minimum_off_time)
                if deadline > now:
                    stopped_at.append(off_at)
                    self._reload_off_until = max(self._reload_off_until, deadline)
                    continue
            reload_off.pop(heater, None)
        if reset_off_wait:
            self._minimum_off_until = None
        confirmed_off_at = None
        if observed is False and stopped_at:
            self._set_off_changed_at(max(stopped_at))
        elif observed is False and self.climate_targets is None:
            # Resume the minimum-OFF clock from HA's restored switch timestamps.
            # Related: actuator.py, controller.py, tests/components/adaptive_floor_heating/test_runtime.py.
            off_timestamps = []
            for entity_id in self.heaters:
                state = self.hass.states.get(entity_id)
                changed = getattr(state, "last_changed", None)
                if self._switch_state(state) is not False or changed is None:
                    off_timestamps = []
                    break
                off_timestamps.append(changed.timestamp())
            if len(off_timestamps) == len(self.heaters):
                confirmed_off_at = max(off_timestamps)
                elapsed_off = max(
                    float(self.controller.settings.minimum_off_time),
                    time.time() - confirmed_off_at,
                    0.0,
                )
                self._set_off_changed_at(now - elapsed_off)
        elif observed is False and (self.store.is_new or reset_off_wait):
            # An already idle Climate starts without a new wait. See storage.py and controller.py.
            self._set_off_changed_at(now - self.controller.settings.minimum_off_time)
        resumed_on = self._restore_operating_state(
            data.get("operating_state"), now, wall_now, observed, reset_off_wait=reset_off_wait,
        )
        self._startup_resumed_on = resumed_on
        if observed is True and not resumed_on:
            # Adopting an ON run without a restored ON edge must not arm a new minimum wait.
            self.actuator.changed_at = now - self.controller.settings.minimum_off_time
        self.observation.seed_heater(observed)
        self.controller.startup_off_seen = (observed is False) or resumed_on
        if observed is None:
            self._mark_heater_unavailable(now)
        mixed_known_heaters = len(self.heaters) > 1 and not any_heater_missing and observed is None
        if mixed_known_heaters or (len(self.heaters) > 1 and observed is True and not resumed_on):
            self.actuator.request(False, retry=True, force=True)
        if self.climate_targets is not None and observed is not None and not resumed_on:
            self.actuator.request(False, retry=True)
        if self._pending_tracker_restore is not None:
            if self._tracker_restore_ready():
                self._resolve_pending_tracker_restore(wall_now, observed, self.controller.temperature)
        else:
            initial_temperature = self.controller.temperature if self._startup_sensor_ready else None
            self.curve_tracker.seed(observed, initial_temperature, wall_now, confirmed_off_at=confirmed_off_at)
        @callback
        def ha_started(_hass):
            if not self.started or self._closed:
                return
            self._ha_started = True
            self._startup_started_at = self.hass.loop.time()
            self._startup_settle_until = self._startup_started_at + STARTUP_SETTLE_SECONDS
            if not self._startup_sensor_ready:
                self._next_sensor_check = min(self._next_sensor_check, self._startup_started_at)
            self.evaluate()

        self._unsubs.append(async_at_started(self.hass, ha_started))
        self.evaluate()

    def _restore_operating_state(
        self, state: dict | None, now: float, wall_now: float, observed: bool | None, *,
        reset_off_wait: bool,
    ) -> bool:
        """Restore validated wall-clock timers without shortening running waits; related: storage.py."""
        if not isinstance(state, dict):
            return False
        if not reset_off_wait:
            min_off_wall = state.get("minimum_off_until")
            if (min_off_wall is not None
                    and wall_now < min_off_wall <= wall_now + MAX_PERSISTED_TIMER_FUTURE):
                mono_deadline = now + (min_off_wall - wall_now)
                self._set_minimum_off_deadline(mono_deadline, extend=True)
        if self.controller.mode == "off" and state.get("off_transition_pending") is True:
            self._off_transition_pending = True
        if observed is None:
            self._pending_operating_state = state
            self._pending_reset_off_wait = reset_off_wait
            return False
        self._pending_operating_state = None
        saved_observed = state.get("actuator_observed")
        changed_wall = state.get("actuator_changed_at")
        valid_changed = (
            isinstance(changed_wall, (int, float)) and not isinstance(changed_wall, bool)
            and wall_now - MAX_PERSISTED_TIMER_PAST <= changed_wall <= wall_now + MAX_CLOCK_SKEW_SECONDS
        )
        # A run kept ON by the previous runtime may report OFF until its switch is restored.
        if state.get("held_on") is True and valid_changed:
            self._startup_held_on = True
        if observed is False:
            # Keep the original ON plan while a restoring entity may still report OFF.
            # Related: curve_learning.py, tests/components/adaptive_floor_heating/test_restart_resume.py.
            if self._startup_held_on and saved_observed is True:
                self._pending_operating_state = state
                self._pending_reset_off_wait = reset_off_wait
                return False
            if not reset_off_wait and saved_observed is False and valid_changed:
                # Restore a confirmed Climate OFF edge, not the entity's last_changed timestamp.
                # Related: actuator.py, controller.py, storage.py.
                if self.climate_targets is not None:
                    self._set_off_changed_at(min(now, now + (changed_wall - wall_now)), retain_climate=True)
                configured_end = changed_wall + self.controller.settings.minimum_off_time
                if wall_now < configured_end <= wall_now + MAX_PERSISTED_TIMER_FUTURE:
                    mono_deadline = now + (configured_end - wall_now)
                    self._set_minimum_off_deadline(mono_deadline, extend=True)
            if state.get("sunrise_coast") is True:
                self._sunrise_coast = True
            return False

        # Heater is confirmed ON: restore ON-phase timers and plans with strict bounds.
        if saved_observed is not True:
            return False
        self._reprice_extension_spent = state.get("reprice_extension_spent", 0.0)
        resumed_on = False
        if valid_changed:
            self.actuator.changed_at = min(now, now + (changed_wall - wall_now))
        confirmed_on_wall = state.get("confirmed_on_since")
        if (confirmed_on_wall is not None
                and wall_now - MAX_PERSISTED_TIMER_PAST <= confirmed_on_wall <= wall_now + MAX_CLOCK_SKEW_SECONDS):
            mono_on = min(now, now + (confirmed_on_wall - wall_now))
            self._confirmed_on_since = mono_on
            cap_deadline = mono_on + 60 * self.controller.settings.initial_maximum_on_minutes
            max_on_wall = state.get("maximum_on_deadline")
            if (max_on_wall is not None
                    and confirmed_on_wall <= max_on_wall <= wall_now + MAX_PERSISTED_TIMER_FUTURE):
                self._maximum_on_deadline = min(cap_deadline, now + (max_on_wall - wall_now))
            else:
                self._maximum_on_deadline = cap_deadline
            self._runtime_limit_stop_pending = state.get("runtime_limit_stop_pending") is True
            resumed_on = self.controller.mode in ("heat", "auto") and not self.controller.faults

        plan = state.get("runtime_off_plan")
        plan_started_wall = state.get("runtime_off_started_at")
        plan_off_wall = state.get("runtime_off_planned_at")
        if (isinstance(plan, dict) and plan_started_wall is not None and plan_off_wall is not None
                and wall_now - MAX_PERSISTED_TIMER_PAST <= plan_started_wall <= wall_now + MAX_CLOCK_SKEW_SECONDS
                and plan_started_wall <= plan_off_wall <= wall_now + MAX_PERSISTED_TIMER_FUTURE):
            if valid_changed and abs(plan_started_wall - changed_wall) <= 2.0:
                mono_started = self.actuator.changed_at
            else:
                mono_started = min(now, now + (plan_started_wall - wall_now))
                self.actuator.changed_at = mono_started
            self._runtime_off_started_at = mono_started
            self._runtime_off_planned_at = mono_started + (plan_off_wall - plan_started_wall)
            self.runtime_off_plan = deepcopy(plan)
            self._restored_runtime_off_plan = True
            self.heating_prediction_info = dict(self.runtime_off_plan)
            # Resume recorded display evidence without generating a new prediction timestamp.
            # Related: storage.py stop_forecast and primary/runtime snapshots.
            if plan.get("stop_forecast"):
                self.off_prediction = deepcopy(plan["stop_forecast"])

        # Bind the absolute grant to this confirmed ON edge; expired grants remain due.
        # Related: storage.py _decode_morning_limit and _apply_morning_limit below.
        morning = state.get("morning_limit")
        if (morning and valid_changed and self.controller.mode == "auto" and morning["target"] == self.controller.target
                and abs(morning["started_at"] - changed_wall) <= 2
                and morning["started_at"] <= morning["until"] <= wall_now + MAX_PERSISTED_TIMER_FUTURE):
            key = (morning["cycle_id"], self.actuator.changed_at, morning["target"],
                   morning["lower"], morning["upper"], morning["departure_at"])
            self._morning_limit = key, now + (morning["until"] - wall_now)

        stop_raw = state.get("predictive_stop")
        if isinstance(stop_raw, dict):
            self._predictive_stop = PredictiveStop(
                stop_raw["cycle_id"], stop_raw["target"], deepcopy(stop_raw["forecast"]),
                stop_raw["sunrise_saving"], stop_raw.get("sunrise_response_minutes"),
            )
            resumed_on = False
            if self.controller.mode != "off":
                self.actuator.request(False, retry=True)
        return resumed_on

    # Share normal restore readiness without changing forced restart-gap closure.
    # Related: curve_learning.py, storage.py, test_restart_resume.py.
    def _tracker_restore_ready(self) -> bool:
        return (self._pending_tracker_restore is not None and self._ha_started
                and self._startup_sensor_ready and self._startup_heater_ready
                and self._pending_operating_state is None)

    def _resolve_pending_tracker_restore(
        self, wall_now: float, observed: bool | None, temperature: float | None, *,
        force_close_reason: str | None = None,
    ) -> None:
        """Apply or close the saved in-progress cycle once startup state is known; related: curve_learning.py."""
        pending = self._pending_tracker_restore
        if pending is None:
            return
        self._pending_tracker_restore = None
        _saved_at, payload, saved_types = pending
        if force_close_reason is not None:
            status = self.curve_tracker.restore_state(
                payload, now=wall_now, heater=observed, temperature=temperature,
                max_gap=-1.0, saved_curve_types=saved_types,
            )
        else:
            status = self.curve_tracker.restore_state(
                payload, now=wall_now, heater=observed, temperature=temperature,
                max_gap=float(self.controller.settings.sensor_timeout),
                saved_curve_types=saved_types,
            )
        if status == "closed_incomplete":
            self._queue_curve_results()
        elif status == "skipped":
            self.curve_tracker.seed(observed, temperature, wall_now)

    def _refresh_startup_heaters(self, now: float) -> None:
        """Poll unavailable heater entities on the fast startup retry cadence."""
        if self._startup_heater_ready or not self._startup_heater_waiting(now):
            return
        for entity_id in self.heaters:
            if self._heater_states.get(entity_id) is not None:
                continue
            state = self.hass.states.get(entity_id)
            if self._heater_state(state) is not None:
                self._state_event({"entity_id": entity_id, "new_state": state, "startup_poll": True})

    @staticmethod
    def _switch_state(state) -> bool | None:
        if state is None or state.state not in ("on", "off"):
            return None
        return state.state == "on"

    def _heater_state(self, state) -> bool | None:
        """Read actual heat, with setpoint fallback for Climate entities without action."""
        if self.climate_targets is None:
            return self._switch_state(state)
        if state is not None and state.state == "heat" and "hvac_action" in state.attributes:
            action = state.attributes["hvac_action"]
            if action == "heating":
                return True
            if action in ("idle", "off"):
                return False
            return None
        return self._reported_climate_request(state)

    def _reported_climate_request(self, state) -> bool | None:
        """Read the requested heat state independently of action. Related: actuator.py."""
        if state is None:
            return None
        if state.state == "off":
            return False
        if state.state != "heat":
            return None
        reported = state.attributes.get("temperature")
        if type(reported) not in (int, float):
            return None
        precision = 0.5 if self.hass.config.units.temperature_unit == "°F" else 0.05
        low_error = abs(reported - self._climate_target(False))
        high_error = abs(reported - self._climate_target(True))
        if min(low_error, high_error) <= precision + 1e-6 and low_error != high_error:
            return high_error < low_error
        return None

    def _climate_target(self, heating: bool) -> float:
        target = self.climate_targets[heating]
        if self.hass.config.units.temperature_unit == "°F":
            return target * 9 / 5 + 32
        return target

    def _climate_confirmed(self, heating: bool) -> bool:
        """Check the reported setpoint in HA's configured unit; related: actuator.py."""
        return self._reported_climate_request(self.hass.states.get(self.heater)) is heating

    # Separate unconfirmed Climate reports from control and learning; related: actuator.py.
    def _climate_raw_state(self) -> tuple[bool | None, bool | None]:
        state = self.hass.states.get(self.heater)
        return self._reported_climate_request(state), self._heater_state(state)

    def _climate_command_confirmed(self, heating: bool) -> None:
        """Release the latest physical state to learning. Related: actuator.py, curve_learning.py."""
        state = self.hass.states.get(self.heater)
        self._state_event({
            "entity_id": self.heater, "new_state": state,
            "climate_confirmed": True, "confirmed_request": heating,
            "confirmed_since": self.actuator._stable_since,
        })

    @staticmethod
    def _temperature(state) -> float | None:
        if state is None:
            return None
        return temperature_celsius(
            state.state, state.attributes.get("unit_of_measurement"),
            state.attributes.get("device_class"),
        )

    def _state_event(self, data) -> None:
        """Consume current observations synchronously before dispatching decisions."""
        if self._closed:
            return
        entity_id = data.get("entity_id")
        state = data.get("new_state")
        now = self.hass.loop.time()
        if entity_id in self._heater_states:
            if (self.climate_targets is not None and self.actuator.pending is not None
                    and not data.get("climate_confirmed")):
                raw = (self._reported_climate_request(state), self._heater_state(state))
                self.actuator.observe_raw(raw)
                if raw[1] is not None:
                    return
            was_pending = self.actuator.busy
            previous = self.actuator.observed
            on_started_at = self._confirmed_on_since
            requested = data.get("confirmed_request", self.actuator.pending)
            climate_confirmed = data.get("climate_confirmed", False)
            observed = self._heater_state(state)
            source_mode = getattr(state, "state", None)
            previous_source_mode = getattr(data.get("old_state"), "state", None)
            if source_mode in (None, "unknown", "unavailable"):
                self._heater_recovery_deadlines[entity_id] = None
            elif "old_state" in data and previous_source_mode in (None, "unknown", "unavailable"):
                self._heater_recovery_deadlines.setdefault(entity_id, None)
            if (observed is not None and entity_id in self._heater_recovery_deadlines
                    and self._heater_recovery_deadlines[entity_id] is None):
                self._heater_recovery_deadlines[entity_id] = now + HEATER_RECOVERY_OVERRIDE_GRACE
            recovery_deadline = self._heater_recovery_deadlines.get(entity_id)
            previous_member = self._heater_states[entity_id]
            if (self.climate_targets is not None and self.actuator.pending is not None
                    and source_mode == "heat" and "hvac_action" not in state.attributes):
                # Without action, hold the last observation until the setpoint is confirmed.
                observed = previous_member
            self._heater_states[entity_id] = observed
            aggregate = self._aggregate_heater_state()
            first_heater_ready = False
            if not self._startup_heater_ready and all(v is not None for v in self._heater_states.values()):
                self._startup_heater_ready = True
                first_heater_ready = True
            limited_stop = self._runtime_limit_stop_pending
            if aggregate is not False and self._solar_observation is not None:
                self._solar_finished = self._solar_observation.sunrise_at
                self._solar_observation = None
            if aggregate is None and self._heater_unavailable_started is None:
                self._mark_heater_unavailable(now)
            elif aggregate is not None:
                self._heater_unavailable_started = None
                self.controller.faults.discard("heater_unavailable")
                # Recover a transient command fault only after the source switch reports
                # a known state again; re-arm the exhausted OFF retries with it.
                # Related: actuator.py, controller.py.
                if previous_member is None:
                    self.controller.faults.discard("actuation_fault")
                    self.actuator.clear_off_exhausted()
            external = self.actuator.observe(aggregate)
            if (climate_confirmed and aggregate is not previous
                    and data.get("confirmed_since") is not None):
                if aggregate is False:
                    self._set_off_changed_at(data["confirmed_since"])
                else:
                    self.actuator.changed_at = data["confirmed_since"]
            if (aggregate is False and previous is None and self._restored_climate_off_at is not None):
                self._set_off_changed_at(self._restored_climate_off_at)
            elif aggregate is True:
                self._restored_climate_off_at = None
            if (self._pending_operating_state is not None and aggregate is not None
                    and (first_heater_ready or (self._startup_held_on and aggregate is True))):
                resumed_on = self._restore_operating_state(
                    self._pending_operating_state, now, time.time(), aggregate,
                    reset_off_wait=self._pending_reset_off_wait,
                )
                if resumed_on:
                    self._startup_resumed_on = True
                    self.controller.startup_off_seen = True
            if aggregate is False:
                self._startup_resumed_on = False
            if aggregate is not previous and not (len(self.heaters) > 1 and aggregate is None and was_pending):
                recorded_at = time.time() - (now - self.actuator.changed_at) if climate_confirmed else time.time()
                self._queue_operation("heater", recorded_at, {"on": aggregate})
            self._record_confirmed_run(aggregate, self.actuator.changed_at)
            if (aggregate is False and previous_member is None and self._restored_climate_off_at is None
                    and now >= self._reload_off_until
                    and (self._minimum_off_until is None or now >= self._minimum_off_until)):
                # A restored OFF state after HA reconnect starts with no cooldown.
                # Related: controller.py, tests/components/adaptive_floor_heating/test_runtime.py.
                self._set_off_changed_at(now - self.controller.settings.minimum_off_time)
                self._minimum_off_until = None
            if previous_member is not None and observed is not None and previous_member != observed:
                expected = self.actuator.pending
                external = external or expected is None or observed != expected
            if self.climate_targets is not None:
                old_request = self._reported_climate_request(data.get("old_state"))
                new_request = self._reported_climate_request(state)
                # A Climate may cycle its action while retaining the commanded setpoint.
                external = not was_pending and old_request is not None and new_request is not None and (
                    old_request != new_request and new_request != self.actuator.desired
                )
            # Preserve explicit thermostat OFF protection; related: climate.py, actuator.py.
            explicit_climate_off = (
                self.climate_targets is not None and self.controller.mode != "off"
                and previous_source_mode == "heat" and source_mode == "off" and requested is not False
            )
            if explicit_climate_off:
                external = True
            # Suppress startup-era bounces without letting an unwanted ON enter minimum-ON.
            startup_bounce = (
                external and self.in_startup_settle and not self._off_transition_pending
            )
            if startup_bounce:
                external = False
                if aggregate is True and self._startup_held_on:
                    # The switch is only now catching up with the run this runtime inherited.
                    self._startup_held_on = False
                    self._startup_resumed_on = True
                    self.controller.startup_off_seen = True
                elif aggregate is True and self.controller.mode != "off" and not self.actuator.desired:
                    self.actuator.request(False, retry=True, force=True)
            if external:
                self._clear_runtime_off_schedule(reason="EXTERNAL_OVERRIDE")
            # A return from a transient mismatch can itself look like an external edge.
            # Keep the original observation until it changes; related: actuator.py, const.py.
            candidate = self._recovery_overrides.get(entity_id)
            if candidate is not None:
                candidate_running, candidate_climate_off = candidate
                if observed is not candidate_running or (candidate_climate_off and source_mode != "off"):
                    self._recovery_overrides.pop(entity_id)
                    if not explicit_climate_off and not (candidate_climate_off and observed is True):
                        external = False
            temperature = self.controller.temperature if self._startup_sensor_ready else None
            transitioning = len(self.heaters) > 1 and aggregate is None and was_pending
            if transitioning:
                return
            physical_changed_at = self.actuator.changed_at
            startup_forced_off = False
            if aggregate is False:
                startup_forced_off = previous is True and self._startup_forced_off and not external
                self._startup_forced_off = False
            if aggregate is False and previous is True and on_started_at is not None:
                self._restored_climate_off_at = None
                if startup_forced_off:
                    # A startup-forced OFF (missing sensor / aborted hold) must not arm a new cooldown;
                    # preserve any restored _minimum_off_until while clearing the fresh changed_at floor.
                    self._set_off_changed_at(now - self.controller.settings.minimum_off_time)
                else:
                    run_seconds = max(0.0, physical_changed_at - on_started_at)
                    off_seconds = self._minimum_off_duration(run_seconds)
                    # Wait for the learned response from the ON edge. Related: controller.py, curve_learning.py.
                    stop = self._predictive_stop
                    if not external and requested is False and stop and stop.sunrise_response_minutes is not None:
                        off_seconds = max(off_seconds, stop.sunrise_response_minutes * 60 - run_seconds)
                    self._set_minimum_off_deadline(physical_changed_at + off_seconds)
            elif aggregate is False and previous is True and startup_forced_off:
                self._set_off_changed_at(now - self.controller.settings.minimum_off_time)
            elif aggregate is True and previous is not True and not first_heater_ready:
                self._restored_climate_off_at = None
                self._minimum_off_until = None
                self.heating_prediction_info = {"model": None}
            # Keep safety observations live while deferring Climate learning. Related: actuator.py.
            learning_held = self.climate_targets is not None and (
                (was_pending and not climate_confirmed) or "actuation_fault" in self.controller.faults
            )
            if aggregate is not None and not learning_held:
                previous_learning = self.curve_tracker.heater if self.climate_targets is not None else previous
                learning_now = physical_changed_at if climate_confirmed and aggregate is not previous_learning else now
                resumed_learning = self._resolve_learning_outage(now, aggregate)
                if aggregate is not previous_learning and not resumed_learning:
                    wall_now = time.time() - (now - learning_now)
                    cycle = self.curve_tracker.cycle
                    predictive_stop = None
                    if previous_learning is not None:
                        predictive_stop = self._predictive_stop
                        self._predictive_stop = None
                        if (aggregate is not False or previous_learning is not True or external
                                or cycle is None or (predictive_stop and predictive_stop.cycle_id != cycle.id)):
                            predictive_stop = None
                        sunrise_stop = predictive_stop if predictive_stop and predictive_stop.sunrise_saving else None
                        self._sunrise_coast = sunrise_stop is not None
                    else:
                        sunrise_stop = None
                    # Capture both models before the OFF edge clears the active ON trace.
                    # Related: off_response.py; preserve the forecast used by AUTO.
                    restored_forecast = ((self.runtime_off_plan or {}).get("stop_forecast") or {}
                                         if self.decision.state == "PREDICTIVE_OFF" else {})
                    live_forecast = predictive_stop.forecast if predictive_stop else self.off_prediction or restored_forecast
                    if (self.controller.mode == "auto" and predictive_stop is None
                            and not restored_forecast and live_forecast.get("off_control") is not None):
                        live_forecast = {}
                    if (aggregate is False and previous_learning is True and not external
                            and not startup_forced_off and not self._learning_reset_pending):
                        try:
                            self._off_predictions = self._predict_both_off(learning_now, live_forecast=live_forecast)
                        except Exception as err:
                            self._off_predictions = {}
                            self._off_prediction_confidences = {}
                            self._off_peak_deadlines = {}
                            self._off_peak_forecast = None
                            _LOGGER.warning("OFF comparison unavailable (%s)", type(err).__name__)
                        self._off_diagnostic_at = wall_now
                        self.last_off_prediction = {
                            "off_at": self._off_diagnostic_at, "predictions": dict(self._off_predictions),
                            "confidences": dict(self._off_prediction_confidences),
                            "comparison_counts": {
                                model: (0 if model == "curve" and live_forecast.get("off_learning_source") == "long_term"
                                        else self._prediction_confidence(self._feedback_model(model, self._off_peak_forecast))[1])
                                for model in self._off_predictions
                            },
                            "selected_model": "curve",
                            "runtime_sample_count": live_forecast.get("accepted_cycles"),
                            "runtime_curve_range": live_forecast.get("runtime_curve_range"),
                            "runtime_extrapolated": live_forecast.get("runtime_extrapolated"),
                        }
                        # Freeze the measured ON baseline with this OFF record. Related: storage.py, frontend/panel.js.
                        # Retain request-time representative and runtime values through delayed OFF confirmation.
                        # Related: peak_prediction.py, storage.py and curve_storage.py prediction accuracy.
                        for key in ("primary_forecast", "runtime_forecast"):
                            if valid_peak_snapshot(live_forecast.get(key)):
                                self.last_off_prediction[key] = dict(live_forecast[key])
                        if cycle is not None and cycle.baseline is not None:
                            self.last_off_prediction["heating_start_temperature"] = cycle.baseline
                        if self.controller.mode == "auto":
                            control = live_forecast.get("off_control")
                            if control is None:
                                forecast, comparable = self._hybrid_peak(now)
                                control = {
                                    "action": "base_control", "reason": (
                                        "BASE_CONTROL" if forecast else "INSUFFICIENT_HYBRID_EVIDENCE"),
                                    "comparable_cycles": comparable, "planned_minutes": None,
                                    "forecast_available": forecast is not None,
                                }
                                # Record a confirmation-time diagnostic separately from control feedback.
                                # Related: storage.py, curve_storage.py, frontend/panel.js.
                                peak = forecast.get("predicted_peak") if isinstance(forecast, dict) else None
                                if type(peak) in (int, float) and isfinite(peak) and abs(peak) <= 100:
                                    self.last_off_prediction["diagnostic_forecast"] = {
                                        "predicted_peak": peak, "generated_at": wall_now,
                                        "target": self._predictive_off_target(),
                                        "source": "off_confirmation",
                                    }
                            self.last_off_prediction["off_control"] = dict(control)
                            # Prefer the frozen request over later reports. Related: extension_history.py, curve_storage.py.
                            history = self._extension_history.snapshot(cycle.id) if cycle is not None else None
                            if history is not None and "extension_history" not in control:
                                self.last_off_prediction["off_control"]["extension_history"] = history
                            # Carry the command snapshot across delayed confirmations. Related: storage.py, panel.js.
                            saving = (live_forecast.get("automatic_saving") if predictive_stop
                                      else self._saving_evidence(False))
                            if saving is not None:
                                saving = dict(saving)
                                deadline = live_forecast.get("saving_planned_off_at") if predictive_stop else None
                                if saving["saving_off"] and deadline is not None:
                                    saving["advance_minutes"] = max(0, deadline - wall_now) / 60
                                self.last_off_prediction["off_control"]["automatic_saving"] = saving
                            if "residual_preview" in live_forecast:
                                self.last_off_prediction["residual_preview"] = dict(live_forecast["residual_preview"])
                        if sunrise_stop is not None:
                            self.last_off_prediction["sunrise_saving"] = True
                            for key in ("sunrise_anticipated", "sunrise_daylight_at_decision"):
                                if key in live_forecast:
                                    self.last_off_prediction[key] = live_forecast[key]
                        if "diagnostic_forecast" in live_forecast:
                            self.last_off_prediction["diagnostic_forecast"] = deepcopy(live_forecast["diagnostic_forecast"])
                        if predictive_stop:
                            self.last_off_prediction["decision_target"] = predictive_stop.target
                            advance = live_forecast.get("advance_minutes")
                            if advance is not None:
                                self.last_off_prediction["advance_minutes"] = advance
                        if "outdoor_conditioned" in live_forecast:
                            self.last_off_prediction["outdoor_conditioned"] = live_forecast["outdoor_conditioned"]
                        if "curve" in self._off_predictions:
                            feedback_model = self._feedback_model("curve", self._off_peak_forecast)
                            self.last_off_prediction["off_model"] = (
                                "runtime" if feedback_model == "curve" else
                                "hybrid" if feedback_model == "weighted_residual" else feedback_model)
                            if live_forecast.get("off_learning_source") == "long_term":
                                self.last_off_prediction["off_model"] = live_forecast["off_model"]
                                self.last_off_prediction["off_learning_source"] = "long_term"
                        if self._off_peak_forecast is not None:
                            self.last_off_prediction["peak_forecast"] = dict(self._off_peak_forecast)
                            if predictive_stop:
                                self.last_off_prediction["decision_forecast"] = {
                                    "cycle_id": predictive_stop.cycle_id,
                                    "generated_at": live_forecast["generated_at"],
                                    "forecast": dict(self._off_peak_forecast),
                                }
                        # Freeze the shadow forecast at the same confirmed OFF; related: storage.py, curve_storage.py.
                        cycle = self.curve_tracker.cycle
                        if (self.last_off_prediction.get("off_model") == "hybrid"
                                and (self._off_peak_forecast or {}).get("kind") == HYBRID_VERSION
                                and self.last_off_prediction.get("off_learning_source") != "long_term"
                                and self.curve_store is not None and cycle is not None
                                and temperature is not None and not cycle.invalid_reason):
                            wall_now = self._off_diagnostic_at
                            try:
                                summary_peak = self.curve_store.model.predict_hybrid_summary(
                                    temperature, (wall_now - cycle.started_at) / 60,
                                    self._optional_temperature(self.outdoor_sensor, now), wall_now,
                                )
                                if summary_peak is not None:
                                    self.last_off_prediction["hybrid_summary_peak"] = summary_peak
                            except Exception as err:
                                _LOGGER.warning("Hybrid summary comparison unavailable (%s)", type(err).__name__)
                        self._queue_operation("off_prediction", self._off_diagnostic_at, self.last_off_prediction)
                    elif aggregate is True or external:
                        self._off_predictions = {}
                        self._off_diagnostic_at = None
                    # Attribute confirmed heat to the original ON command; related: actuator.py, curve_learning.py.
                    start_reason = (
                        "PREDICTIVE_START" if aggregate is True and not external
                        and self.actuator.predictive_start_requested
                        else "THRESHOLD_START" if not external and (
                            requested is True or (self.climate_targets is not None and self.actuator.desired)
                        ) else "UNKNOWN"
                    )
                    if aggregate is True:
                        # Bind the pending delay only to this confirmed ON. Related: curve_learning.py.
                        self._saving_start = self._saving_wait if start_reason != "UNKNOWN" else None
                        self._saving_wait = None
                        self.actuator.predictive_start_requested = False
                    off_reason = (
                        "EXTERNAL_STOP" if external else
                        "MAXIMUM_RUNTIME_LIMIT" if limited_stop and aggregate is False else
                        "TARGET_REACHED" if predictive_stop and predictive_stop.forecast.get("stop_state") == "IDLE" else
                        "PREDICTIVE_STOP" if predictive_stop or self.decision.state == "PREDICTIVE_OFF" else
                        "TARGET_REACHED" if self.decision.state == "IDLE" else
                        "SAFETY_STOP" if self.decision.state == "FAULT" else
                        "MANUAL_STOP" if self.controller.mode == "off" else "UNKNOWN"
                    )
                    # Share the configured stop tolerance with curve_learning.py and curve_storage.py.
                    stop_tolerance = self.controller.stop_tolerance()
                    # Capture overlap before switch() closes or replaces the old cooling cycle.
                    # Related: natural_cooling.py, curve_tracker.py.
                    natural_post_heat = self._natural_cooling_overlap()
                    # Close ON bins with held samples, then share the confirmed OFF baseline with both observers.
                    # Related: curve_tracker.py switch/advance, history.py observe_heater and residual learning.
                    if aggregate is False and self.curve_tracker.heater is True:
                        self.curve_tracker.advance(wall_now)
                        self.curve_tracker.temperature = temperature
                    self.curve_tracker.switch(
                        aggregate, wall_now, start_reason=start_reason,
                        off_reason=off_reason, mode=self.prediction_mode.upper(),
                        # Match both models with the same measured OFF conditions; related: history.py.
                        off_context=self.observation.off_context(learning_now) if aggregate is False else None,
                        off_slope=self.observation.temperature_slope,
                        response_observed=self.observation.response_observed if aggregate is False else None,
                        sunrise_saving=self._sunrise_coast,
                        sunrise_peak_excess=(
                            self._sunrise_peak_baseline(wall_now) if aggregate is False
                            and self._off_diagnostic_at == wall_now else None
                        ),
                        sunrise_prediction=(
                            {"off_model": live_forecast.get("off_model"),
                             "predicted_peak": live_forecast.get("predicted_peak")}
                            if sunrise_stop else None
                        ),
                        off_setpoint=self.controller.target if aggregate is False else None,
                        off_stop_tolerance=stop_tolerance if aggregate is False else None,
                        target_peak_temperature=(predictive_stop.target if predictive_stop
                                                 else self.controller.stop_target()),
                        outdoor_temperature=self._optional_temperature(self.outdoor_sensor, now),
                        outdoor_expires_at=wall_now + max(0.0, self._next_sensor_check - now) + BUCKET_SECONDS,
                        hold_settings={
                            "target_temperature": self.controller.target,
                            "hot_tolerance": stop_tolerance,
                            "cold_tolerance": self.controller.settings.cold_tolerance,
                        } if aggregate is True else None,
                    )
                    tracked = self.curve_tracker.cycle
                    # Match only the acknowledged predictive request. Related: actuator.py, curve_tracker.py.
                    if aggregate is True:
                        if tracked is not None and start_reason == "PREDICTIVE_START" and tracked.started_at == wall_now:
                            tracked.start_request = self._start_request
                        # Bind only an acknowledged local start. Related: curve_tracker.py, curve_storage.py.
                        if tracked is not None and tracked.started_at == wall_now and start_reason != "UNKNOWN":
                            # Freeze passive observations before clearing OFF continuity. Related: natural_cooling.py.
                            try:
                                self._observe_natural_cooling(wall_now, False, post_heat=natural_post_heat)
                                zone = getattr(getattr(self.hass, "config", None), "time_zone", None)
                                self.natural_cooling.freeze(tracked.id, wall_now, ZoneInfo(zone) if zone else UTC,
                                    self.controller.settings.natural_cooling_start_hour, self.controller.mode,
                                    self.preset, start_reason, self.controller.target, self.controller.settings.sensor_timeout)
                            except Exception as err:
                                _LOGGER.warning("Natural cooling snapshot unavailable (%s)", type(err).__name__)
                            tracked.start_trace = self._start_trace.confirmed(tracked.id, start_reason, wall_now)
                            if tracked.start_trace:
                                self._queue_operation("on_prediction", wall_now, tracked.start_trace)
                        self._start_trace = StartTrace()
                        self._start_request = None
                    self._sunrise_diagnostic = (
                        (tracked.id, tracked.curve_type, tracked.sunrise_peak_excess)
                        if aggregate is False and tracked and tracked.sunrise_peak_excess else None
                    )
                    # Seed with the remaining validity of the last outdoor report; related: curve_learning.py.
                    if aggregate is False and self.outdoor_sensor is not None:
                        outdoor = self._optional_temperature(self.outdoor_sensor, now)
                        if outdoor is not None:
                            self.curve_tracker.report_cooling_outdoor(
                                wall_now, outdoor,
                                wall_now + max(0.0, self._next_sensor_check - now) + BUCKET_SECONDS,
                            )
                    if external:
                        self.curve_tracker.invalidate("EXTERNAL_OVERRIDE")
                    self._queue_curve_results()
                    self.natural_cooling.transition(aggregate, wall_now)
                    # Mark an overlap at its OFF edge even if it ends before the next five-minute sample.
                    # Related: natural_cooling.py; do not reuse pre-ON samples across a short heating pulse.
                    if aggregate is False and self._natural_cooling_overlap():
                        self.natural_cooling.observe(wall_now, None, None, None, None, False, post_heat=True)
                if external and (self.controller.mode != "off" or self.climate_targets is not None):
                    self.observation.invalidate_cycle(aggregate)
                else:
                    # Apply the frozen OFF policy to both observers; related: history.py, curve_learning.py.
                    if aggregate is False:
                        tracked = self.curve_tracker.cycle
                        sunrise_end = bool(tracked and (tracked.sunrise_peak_excess or {}).get("ends_observation"))
                        self.observation.max_peak_wait_seconds = (
                            float("inf") if sunrise_end else self.peak_observation_seconds
                        )
                    self.observation.observe_heater(aggregate, learning_now, temperature)
            elif aggregate is None:
                self.natural_cooling.transition(None, time.time())
                if self._learning_outage_deadline is None and self.curve_tracker.heater is not None:
                    self._learning_outage_deadline = now + self.controller.settings.heater_unavailable_grace
                if self._heater_unavailable_started is None:
                    self._mark_heater_unavailable(now)
                if len(self.heaters) > 1:
                    self.actuator.request(False, retry=True, force=True)
            if aggregate is False:
                self.controller.startup_off_seen = True
                # A repeated OFF cannot confirm cancellation of an in-flight ON.
                # Related: actuator.py tracks actual observed transitions.
                if previous is True:
                    self._off_transition_pending = False
            if external and (self.controller.mode != "off" or self.climate_targets is not None):
                if (observed is not None and recovery_deadline is not None and now < recovery_deadline
                        and not self._off_transition_pending):
                    self._recovery_overrides[entity_id] = (observed, explicit_climate_off)
                    if observed:
                        self.actuator.request(False, retry=True, force=True)
                else:
                    self._latch_external_override()
            elif aggregate is True and self._off_transition_pending:
                self._fault("external_override")
                self.actuator.request(False, retry=True, force=True)
            if (previous is None and aggregate is not None and not was_pending
                    and self.controller.mode != "off" and not self.controller.startup_off_seen):
                self.actuator.request(False, retry=True)
        if not data.get("climate_confirmed") and not data.get("startup_poll"):
            self.evaluate()

    # Queue real observations in order; related: curve_learning.py, history.py.
    def _defer_learning_report(self, callback, *args) -> None:
        # Preserve the physical edge timestamp when applying a confirmed Climate transition.
        if self.climate_targets is not None and self.actuator.pending is not None:
            return
        if self._learning_outage_deadline is None:
            callback(*args)
        else:
            self._learning_outage_reports.append(partial(callback, *args))

    def _resolve_learning_outage(self, now: float, heater: bool | None) -> bool:
        deadline = self._learning_outage_deadline
        if deadline is None or (heater is None and now < deadline):
            return False
        self._learning_outage_deadline = None
        reports, self._learning_outage_reports = self._learning_outage_reports, []
        if now < deadline and heater is self.curve_tracker.heater:
            for report in reports:
                report()
            return True
        self.curve_tracker.switch(None, time.time())
        self.observation.invalidate_cycle(None)
        return False

    # Keep observation independent of actuator decisions. Related: departure_cooling.py, time.py.
    def set_departure_time(self, value):
        self.departure_time = value.replace(microsecond=0, tzinfo=None)
        self.departure.cancel("DEPARTURE_TIME_CHANGED")
        if self.workday_sensor and self.started:
            self.evaluate()
            return
        self.store.schedule(self.snapshot())
        self._notify()

    # Select the morning policy independently of daylight. Related: departure_cooling.py.
    # Related: departure_cooling.py, predictive_off_control.py, frontend/panel.js.
    def _morning_supported(self, now, wall_now):
        room = self.controller.temperature
        outdoor = self._optional_temperature(self.outdoor_sensor, now)
        if (room is None or self.controller.faults or self.controller.sensor_fault
                or self._sensor_misses.get(self.sensor) or self._learning_outage_deadline is not None
                or self.actuator.observed is None or self._recovery_overrides
                or (self.outdoor_sensor and (outdoor is None or self._sensor_misses.get(self.outdoor_sensor)))):
            return False
        remaining = (self.morning_plan["deadline"] - wall_now) / 60
        cycle = self.curve_tracker.cycle
        if self.actuator.observed:
            if (not cycle or cycle.off_at is not None or cycle.baseline is None or cycle.invalid_reason
                    or cycle.preset != "home" or cycle.hold_exclusion):
                return False
            start = cycle.baseline
            elapsed = (now - self.actuator.changed_at) / 60
        else:
            start, elapsed = room, 0
            below = self.curve_tracker._below_target_cooling
            threshold = self.controller.target - self.controller.start_tolerance()
            if (below and cycle is None and threshold < room < self.controller.target
                    and abs(below.lower_temperature - threshold) < 1e-5):
                delay, _ = start_delay(self.curve_store, wall_now)
                # A supported forecast may call for ON as well as deferral. Related: start_learning.py.
                if (delay and 0 < remaining < delay and below.samples
                        and 0 <= wall_now - below.started_at - below.samples[-1]["seconds"] <= 330
                        and below_prediction(getattr(self.curve_store, "below_bins", {}),
                                             (wall_now - below.started_at) / 60, remaining, outdoor)):
                    return True
        if self.morning_plan.get("kind") == "workday":
            return True
        # Reserve a live review, never a blind OFF. Related: predictive_off_control.py, panel.js.
        holds = getattr(self.curve_store, "morning_holds", ())
        if not holds:
            return False
        model = self.curve_store.model
        target = self.controller.stop_target("auto")
        limits = model.runtime_shutdown_limits(outdoor, start, target)
        if limits["minimum"] is not None:
            minimum = max(limits["minimum"], self.controller.settings.minimum_on_time / 60)
            if self.actuator.observed:
                failure = model.shortfall_minimum(start, target, self.curve_tracker.heating_weather(wall_now),
                                                  wall_now, started_at=cycle.started_at)
                minimum = max(minimum, failure or 0)
            # Size each candidate against the active comfort band. Related: departure_cooling.py.
            floor = self.controller.target - self.controller.start_tolerance()
            review = morning_runtime(holds, model, start, target, outdoor, remaining, elapsed, floor, minimum,
                                     setpoint=self.controller.target)
            if review:
                if self.actuator.observed:
                    # Keep the candidate advisory until live OFF validation succeeds.
                    # Related: predictive_off_control.py _morning_cutoff and frontend/panel.js.
                    self.morning_plan.update(review=review, floor=floor, minimum=review["minimum"])
                return True
        return regular_coverage(holds, model, start, target, outdoor, remaining, elapsed)

    # Resolve the local date before choosing a workday clock or a learned sunny rise.
    # Related: departure_cooling.py, solar_observation.py, climate.py.
    def _morning_plan(self, wall_now):
        if not self.automatic_saving:
            return {"status": "disabled"}
        if not self.workday_sensor or self.departure_time == ClockTime():
            return {}
        zone = getattr(getattr(self.hass, "config", None), "time_zone", None)
        zone = ZoneInfo(zone) if zone else UTC
        local = datetime.fromtimestamp(wall_now, zone)
        # Never borrow tomorrow's schedule before local midnight. Related: time.py, switch.py.
        day = local.date()
        sensor = self.workday_sensor
        state = getattr(self.hass.states.get(sensor), "state", None)
        if state not in ("on", "off"):
            return {"status": "unknown_day"}
        if state == "on":
            deadline = datetime.combine(day, self.departure_time, zone).timestamp()
            kind = "workday"
        else:
            kind = "holiday"
            sunrise = self._solar_sunrise
            weather = self.hass.states.get(self.sunrise_weather_entity) if self.sunrise_weather_entity else None
            # Clear nights may prepare for the learned morning rise. Related: departure_cooling.py.
            if (not sunrise or datetime.fromtimestamp(sunrise, zone).date() != day
                    or self._sensor_misses.get(self.outdoor_sensor, 0)
                    or getattr(weather, "state", None) not in ("sunny", "clear-night")
                    or self._solar_finished == sunrise
                    or getattr(self._solar_observation, "rise_started_at", None) is not None):
                return {"kind": kind, "status": "solar_unavailable"}
            deadline = solar_deadline(getattr(self.curve_store, "solar_history", ()), sunrise,
                                      self._optional_temperature(self.outdoor_sensor, self.hass.loop.time()))
            if deadline is None or datetime.fromtimestamp(deadline, zone).date() != day:
                return {"kind": kind, "status": "solar_unavailable"}
        if deadline > wall_now:
            return {"kind": kind, "status": "ready", "deadline": deadline,
                    "local_time": datetime.fromtimestamp(deadline, zone).strftime("%H:%M")}
        return {"status": "ended"}

    # Diagnostic only: measure a continuous deferred request, excluding actuator latency.
    # Related: predictive_off_control.py, storage.py, curve_storage.py, frontend/panel.js.
    def _track_saving_wait(self, wall_now, heating):
        if self.actuator.observed is not False:
            return
        plan = self.morning_plan
        if plan.get("status") == "deferred" and not heating:
            if not self._saving_wait or self._saving_wait["deadline"] != plan["deadline"]:
                self._saving_wait = {"since": wall_now, "deadline": plan["deadline"], "kind": plan.get("kind")}
        elif not heating:
            self._saving_wait = None
        elif self._saving_wait:
            wait = self._saving_wait
            wait.setdefault("minutes", max(0, min(wall_now, wait["deadline"]) - wait["since"]) / 60)

    def _saving_evidence(self, predictive):
        plan = self.morning_plan
        configured = bool(self.workday_sensor and self.departure_time != ClockTime())
        enabled = getattr(self, "automatic_saving", configured)
        status = plan.get("status") or ("not_configured" if not configured else "unavailable")
        stop = predictive and status == "saving_off"
        start = self._saving_start or {}
        delayed = "minutes" in start
        reason = status
        if status == "ready":
            reason = self._saving_review_reason or ("normal_stop" if predictive else "base_control")
        if not enabled and status != "not_configured":
            reason = "disabled"
        if delayed or stop:
            reason = "saving_off" if stop else "deferred_start"
        return {
            "enabled": enabled, "applied": delayed or stop, "reason": reason,
            "status": status, "kind": plan.get("kind"), "deadline": plan.get("deadline"),
            "start_deferred": delayed, "start_delay_minutes": start.get("minutes"),
            "start_kind": start.get("kind"), "start_deadline": start.get("deadline"),
            "normal_target": self.controller.stop_target("auto"),
            "saving_target": plan.get("decision_target") if stop else None,
            "saving_off": stop, "advance_minutes": None,
        }

    def _departure_allowed(self):
        return (self.departure_time != ClockTime() and self.controller.mode == "auto"
                and self.preset == "home" and self.actuator.observed is False
                and not self.actuator.busy and not self._learning_reset_pending
                and not self._curve_storage_failed
                and getattr(self._solar_observation, "rise_started_at", None) is None
                and not self.controller.faults and not self.controller.sensor_fault)

    def _report_learning_temperature(self, temperature: float | None, now: float,
                                     wall_now: float, outdoor: float | None) -> None:
        curve_cycle = self.curve_tracker.cycle
        before = self.curve_tracker._below_target_cooling
        # Share the same pre-OFF evidence across both clocks. Related: history.py, curve_tracker.py.
        profile = None
        if curve_cycle is not None and curve_cycle.off_at is not None and curve_cycle.peak_at is None:
            samples = getattr(getattr(self.curve_store, "model", None), "peak_samples", ())
            profile = peak_profile(samples, (curve_cycle.off_at - curve_cycle.started_at) / 60,
                                   curve_cycle.off_at)
        self.curve_tracker.report_temperature(
            temperature, wall_now, outdoor_temperature=outdoor, peak_profile=profile
        )
        # Keep the sunrise excess exclusion in both observers; related: curve_learning.py, history.py.
        if curve_cycle is not None and (curve_cycle.sunrise_peak_excess or {}).get("first_at") == wall_now:
            self.observation.invalidate_cycle(self.curve_tracker.heater)
        self._queue_curve_results()
        self._update_sunrise_diagnostic(temperature, wall_now)
        # Include the real report ending a hold, but never open a plan on that edge.
        # Related: curve_tracker.py, departure_cooling.py.
        # Never score a rebound as a valid deadline sample. Related: curve_tracker.py.
        if (before is not None and temperature is not None
                and (before.sunrise_saving or self.sunrise_saving_active)
                and temperature > before.minimum_temperature + 1e-6):
            self.departure.cancel("SOLAR_RISE", at=wall_now)
        elif self._departure_allowed():
            try:
                zone = getattr(getattr(self.hass, "config", None), "time_zone", None)
                # Track the same deadline as the plan, including the last sample after expiry.
                # Related: departure_cooling.py, climate.py.
                plan = self._morning_plan(wall_now)
                pending = self.departure.pending
                due = pending and 0 <= wall_now - pending["deadline"] <= 150
                if self.workday_sensor and not due and (
                        not plan.get("deadline") or (pending and pending["deadline"] != plan["deadline"])):
                    self.departure.cancel("DEADLINE_CHANGED", at=wall_now)
                else:
                    self.departure.report(
                        wall_now, temperature, before if pending else self.curve_tracker._below_target_cooling,
                        getattr(self.curve_store, "below_bins", {}), self.departure_time,
                        ZoneInfo(zone) if zone else UTC, self.controller.target, planned_at=plan.get("deadline"),
                    )
            except Exception:
                self.departure.cancel("OBSERVATION_ERROR", at=wall_now)
                _LOGGER.exception("Cooling observation failed")
        if temperature is None:
            self._off_predictions = {}
            self._off_peak_deadlines = {}
            self._off_diagnostic_at = None
        completed_cycles = self.observation.completed_cycles
        observed_off_at = self.observation.off_at
        if profile is None:
            self.observation.report_temperature(temperature, now)
        else:
            self.observation.report_temperature(temperature, now, peak_profile=profile)
        if (self.observation.completed_cycles > completed_cycles
                and not self._learning_reset_pending and not self._sunrise_coast
                and (curve_cycle is None or all(check["passed"] for check in curve_cycle.heating_learning_checks()))):
            actual_peak = self.observation.last_cycle.peak_temperature
            if actual_peak is not None:
                off_at = self._off_diagnostic_at
                if off_at is None and observed_off_at is not None:
                    off_at = wall_now - (now - observed_off_at)
                peak_at = (off_at + self.observation.last_cycle.peak_delay_minutes * 60
                           if off_at is not None else None)
                self._record_peak_comparison(actual_peak, off_at, peak_at)
            self.thermal_model.add_cycle(self.observation.last_cycle)
            self.learning_store.schedule(self.thermal_model.snapshot())

    # Start the cap at confirmed ON and keep its clock through unknown reports; related: actuator.py.
    # Keep evidence writes independent from actuation. Related: curve_storage.py, operation_history_storage.py.
    def _track_operation(self, operation):
        async def persist():
            try:
                await operation
            except Exception as err:
                _LOGGER.warning("Operation history unavailable (%s)", type(err).__name__)

        task = asyncio.create_task(persist())
        self._curve_tasks.add(task)
        task.add_done_callback(self._curve_tasks.discard)

    def _queue_operation(self, kind, stamp, payload):
        if isinstance(self.curve_store, CurveStore) and not self._learning_reset_pending:
            self._track_operation(self.curve_store.save_operation_history([(kind, stamp, deepcopy(payload))]))
            return True
        return False

    # Keep post-heat exclusion independent of the control and curve learners. Related: natural_cooling.py.
    def _natural_cooling_overlap(self):
        """Exclude existing post-OFF observation windows; related: curve_tracker.py, natural_cooling.py."""
        tracker = self.curve_tracker
        tail = getattr(tracker, "_cooling_tail", None)
        return (any(cycle is not None and cycle.off_at is not None
                    for cycle in (tracker.cycle, getattr(tail, "cycle", None)))
                or getattr(tracker, "_below_target_cooling", None) is not None
                or getattr(tail, "_below_target_cooling", None) is not None)

    # Capture actual report provenance without modifying shared control samples. Related: natural_cooling.py.
    def _observe_natural_cooling(self, at, heater, *, post_heat=None):
        def reading(entity):
            state = self.hass.states.get(entity) if entity else None
            value = self._temperature(state)
            reported = getattr(state, "last_reported", None)
            stamp = reported.timestamp() if isinstance(reported, datetime) else None
            return value, stamp
        indoor, report = reading(self.sensor)
        outdoor, outdoor_report = reading(self.outdoor_sensor)
        self.natural_cooling.observe(at, indoor, outdoor, report, outdoor_report, heater,
            post_heat=self._natural_cooling_overlap() if post_heat is None else post_heat)

    # Retry bounded frozen snapshots after transient storage failures; related: curve_storage.py, storage.py.
    def _flush_natural_cooling(self):
        if (self.curve_store is None or self._curve_storage_failed or self._learning_reset_in_progress
                or self._learning_reset_pending):
            return
        for row in tuple(self.natural_cooling.pending):
            key = row["cycle_id"]
            if key in self._natural_cooling_writes:
                continue
            self._natural_cooling_writes.add(key)
            async def write(record=deepcopy(row), cycle_id=key):
                try:
                    await self.curve_store.save_natural_cooling(record)
                    self.natural_cooling.pending = [r for r in self.natural_cooling.pending if r["cycle_id"] != cycle_id]
                finally:
                    self._natural_cooling_writes.discard(cycle_id)
                    if not self._closed:
                        self.store.schedule(self.snapshot())
            self._track_operation(write())

    # Keep plan transitions outside predictor arithmetic, including rejected trials. Related: predictive_off_control.py, storage.py.
    def _note_plan_change(self, before, after, reason, *, force=False):
        try:
            before, after = plan_evidence(before), plan_evidence(after)
            if before == after and not force:
                return
            cycle = self.curve_tracker.cycle
            row = dict(at=time.time(), reason=reason, cycle_id=cycle.id if cycle else None,
                       before=before, after=after)
            self._pending_plan_changes.append(row)
            if len(self._pending_plan_changes) > 32:
                self._pending_plan_changes.pop(0)
                self._plan_change_dropped += 1
        except Exception as err:
            _LOGGER.warning("Plan change evidence unavailable (%s)", type(err).__name__)

    def _flush_decision_evidence(self, wall_now):
        try:
            if self._pending_plan_changes:
                changes = self._pending_plan_changes
                if self._queue_operation("off_plan_change", wall_now,
                                         {"changes": changes, "dropped": self._plan_change_dropped}) is not False:
                    self._pending_plan_changes = []
                    self._plan_change_dropped = 0
            rows = self.departure.events_since(getattr(self, "_departure_event_sequence", 0))
            if rows:
                if self._queue_operation("departure_observation", wall_now, {"events": rows}) is not False:
                    self._departure_event_sequence = self.departure.sequence
        except Exception as err:
            _LOGGER.warning("Decision evidence unavailable (%s)", type(err).__name__)

    # Record waiting inputs without extending or restoring the control deadline. Related: predictive_off_control.py, start_learning.py.
    def _note_residual_wait(self, model, reason, now, peak=None, deadline=None, baseline=None):
        try:
            row = dict(model=model, reason=reason, predicted_peak=peak, baseline=baseline,
                       target=self.controller.stop_target("auto"),
                       deadline=round(self._mono_to_wall(deadline), 2) if deadline is not None else None)
            if self._residual_wait_context is None:
                self._residual_wait_context = {"attempts": []}
            self._residual_wait_context["attempts"].append(row)
            if reason == "WAITING":
                self._residual_wait_context["selected"] = model
        except Exception as err:
            _LOGGER.warning("Residual wait evidence unavailable (%s)", type(err).__name__)

    # Share pre-dispatch inputs between control and history. Related: morning_optimizer.py, curve_storage.py.
    def _v19_review(self, decision, now, wall_now, cycle):
        store = self.curve_store
        morning = self.morning_plan
        if (not self.automatic_saving or not isinstance(store, CurveStore)
                or morning.get("kind") != "workday" or morning.get("status") not in ("ready", "saving_off")
                or self.controller.mode != "auto" or self.preset != "home" or self.sunrise_control_active
                or self._learning_reset_pending or self._curve_storage_failed or self._recovery_overrides
                or self.controller.faults or self.controller.sensor_fault or self._sensor_misses.get(self.sensor)
                or self._learning_outage_deadline is not None or self.actuator.observed is not True
                or not cycle or cycle.off_at is not None or cycle.invalid_reason or cycle.hold_exclusion
                or cycle.preset != "home" or cycle.sunrise_saving or wall_now >= morning["deadline"]):
            return
        stopping = not decision.heating
        if stopping and decision.state not in ("PREDICTIVE_OFF", "IDLE"):
            return
        elapsed = (now-self.actuator.changed_at)/60
        if elapsed < self.controller.settings.minimum_on_time/60 or (elapsed < 5 and not stopping):
            return
        sim = morning.get("simulation") or {}
        key = (cycle.id, int(elapsed//5), stopping, self.controller.target, morning["deadline"],
               sim.get("base"), sim.get("reason"))
        plan = self.runtime_off_plan or {}
        limits = plan.get("runtime_shutdown_limits") or {}
        control = self.hybrid_control_support or {}
        minimum = self.controller.settings.minimum_on_time/60
        gate = control.get("early_minimum_minutes")
        if gate is not None:
            gate = max(gate, minimum, limits.get("applied_minimum") or 0.)
        maximum = (elapsed+(self._maximum_on_deadline-now)/60
                   if self._maximum_on_deadline is not None else 120.)
        outdoor = cycle.outdoor_temperature
        if outdoor is None:
            outdoor = plan.get("outdoor_temperature")
        readings = {0.: cycle.baseline}
        for i in range(len(cycle.heating_buckets)):
            if i not in cycle.heating_buckets or (i+1)*5 > elapsed:
                break
            readings[(i+1)*5] = readings[i*5]+cycle.heating_buckets[i]
        readings[elapsed] = self.controller.temperature
        target = self.controller.target
        trend = morning_optimizer.slope({"analysis": {"start_trace": cycle.start_trace}}, cycle.started_at)
        review = morning_optimizer.Review(
            cycle.started_at, cycle.baseline, target, target-self.controller.start_tolerance(),
            outdoor, elapsed, elapsed+(morning["deadline"]-wall_now)/60, minimum,
            (self.off_prediction or {}).get("predicted_peak"), readings, trend, gate, maximum)
        record = dict(cycle_id=cycle.id, started_at=cycle.started_at, decision=decision.state,
                      heating=decision.heating, elapsed=elapsed, deadline=morning["deadline"],
                      planned=plan.get("planned_minutes"), actual_action=control.get("action"),
                      target=target, floor=review.floor, temperature=self.controller.temperature,
                      outdoor=outdoor, original_peak=review.original, gate=gate, maximum=maximum,
                      minimum=minimum, trend=trend, version="V19", applied=False)
        identity = (cycle.id, cycle.started_at, target, review.floor, outdoor)
        return review, record, key, identity

    def _live_morning_off(self, thermostat, decision, now, wall_now, cycle):
        """Review the final ordinary decision, never a safety stop or a pending command."""
        from .curve_api import cooling_prediction
        from .morning_live import simulate

        morning = self.morning_plan
        plan = self.runtime_off_plan or {}
        limits = plan.get("runtime_shutdown_limits") or {}
        control = self.hybrid_control_support or {}
        if (morning.get("kind") != "workday" or morning.get("priority") != "automatic"
                or morning.get("status") != "ready" or not self.automatic_saving
                or self.sunrise_control_active or self._sunrise_anticipated
                or thermostat.state != "HEATING" or decision.state not in ("HEATING", "PREDICTIVE_OFF")
                or not cycle or cycle.sunrise_saving or self.actuator.observed is not True
                or (self._maximum_on_deadline is not None and now >= self._maximum_on_deadline)
                or self._runtime_limit_stop_pending or self._predictive_stop or self.actuator.busy
                or self.actuator.pending is not None or self._restored_runtime_off_plan
                or self._learning_reset_in_progress or self._climate_target_timer is not None
                or self._sensor_misses.get(self.sensor) or self._recovery_overrides
                or self._learning_outage_deadline is not None or cycle.invalid_reason
                or (self.observation.temperature_slope or 0) < 0
                or (plan and (self._runtime_off_started_at != self.actuator.changed_at
                              or plan.get("off_learning_source") != "global"
                              or limits.get("prediction_source") != "regular_runtime"))):
            return decision

        start = self.actuator.changed_at
        gate = max(self.controller.settings.minimum_on_time,
                   60 * (limits.get("applied_minimum") or 0),
                   60 * (control.get("early_minimum_minutes") or 0))
        model = self.curve_store.model
        outdoor = self._optional_temperature(self.outdoor_sensor, now)
        if not plan:
            learned = model.runtime_shutdown_limits(outdoor, cycle.baseline, self.controller.stop_target("auto"))
            if learned["minimum"] is None:
                return decision
            gate = max(gate, 60 * learned["minimum"], 60 * ((self.off_prediction or {}).get("shortfall_minimum") or 0))
        first = start + gate
        if now < first:
            self._morning_tick = first
            return decision
        self._morning_tick = first + (int((now-first)//300)+1)*300
        live = self.off_prediction or {}
        peak = morning.get("live_peak")
        delay = model.peak_delay_minutes(cycle.curve_type)
        if peak is None or delay is None or not isfinite(peak) or not isfinite(delay):
            self._saving_review_reason = "missing_live_peak"
            return decision
        peak = max(peak, self.controller.temperature)
        target = self.controller.target
        upper = self.controller.stop_target("auto") + .2
        lower = target - self.controller.start_tolerance()
        elapsed = (now-start)/60
        key = (cycle.id, start, target, lower, upper, morning["deadline"])
        previous = self._morning_limit
        maximum = self._maximum_on_deadline or (now + morning["deadline"] - wall_now)
        if previous and previous[0][1] == start and previous[0][2] == target:
            maximum = min(maximum, previous[1])
        available = max(0, (maximum-now)/60)
        trajectory = cooling_prediction(self, wall_now+60*delay, peak, wall_now)["trajectory"]
        result = simulate(peak=peak, delay=delay, remaining=(morning["deadline"]-wall_now)/60,
                          elapsed=elapsed, target=target, lower=lower, upper=upper,
                          maximum=available, cooling=trajectory,
                          rise=model._runtime_curve(outdoor))
        if not result:
            self._saving_review_reason = "insufficient_live_data"
            return decision
        # Save the exact cooling prefix only in history, outside the HA state.
        peak_at = wall_now + 60*delay
        self._morning_trace = [[peak_at+60*m, round(peak+delta, 4)] for m, delta in trajectory
                               if m < result["cooling_minutes"]]
        self._morning_trace.append([morning["deadline"], result["departure"]])
        result.update(peak_at=peak_at, elapsed=elapsed, base=decision.state,
                      target=target, departure_at=morning["deadline"], evaluated_at=wall_now)
        morning.update(simulation=result, minimum=result["minimum"], floor=lower)
        self._saving_review_reason = result["reason"]
        # Recheck at the grant deadline, without rolling a stale forecast forward.
        if maximum <= now and result["action"] != "stop":
            result.update(action="stop", reason="extension_elapsed", seconds=0)
            self._saving_review_reason = result["reason"]
        if result["action"] == "stop":
            goal = min(upper, max(target, lower + peak - result["minimum"]))
            morning.update(status="saving_off", decision_target=goal)
            live.update(decision_target=goal, predicted_peak=peak)
            self.off_prediction = live
            return Decision(False, "PREDICTIVE_OFF")
        until = min(maximum, now + result["seconds"])
        if not decision.heating:
            if not plan or self._maximum_on_deadline is None:
                return decision
            self._morning_limit = key, until
        elif decision.deadline is not None:
            until = min(until, decision.deadline)
        result["review_seconds"] = min(until, self._morning_tick) - now
        if not decision.heating:
            result["granted_seconds"] = until-now
        return Decision(True, "HEATING", until)

    # Prepare immutable training off-loop and record the dispatched decision. Related: frontend/panel.js.
    def _record_v19(self, decision, now, wall_now, cycle):
        inputs = self._v19_review(decision, now, wall_now, cycle)
        if not inputs:
            return
        review, record, key, _ = inputs
        if key == getattr(self, "_v19_key", None):
            return
        store = self.curve_store
        record["live_review"] = self._saving_review_reason or "base_control"
        if "simulation" in self.morning_plan:
            record["simulation"] = dict(self.morning_plan["simulation"], trace=self._morning_trace)
        record.update(actual_decision=decision.state, actual_heating=decision.heating)

        async def persist():
            try:
                if (review.outdoor is None or review.start is None or review.temperatures[review.run] is None):
                    record.update(action="abstain", reason="missing_measurement")
                else:
                    data = await store.v19_snapshot(review.cutoff)
                    prepared = await asyncio.to_thread(morning_optimizer.prepare, review, data)
                    result = await asyncio.to_thread(morning_optimizer.compare, review, data,
                                                     stopping=not decision.heating, prepared=prepared)
                    record.update(result)
            except Exception as err:
                _LOGGER.warning("V19 comparison unavailable (%s)", type(err).__name__)
                record.update(action="abstain", reason="comparison_error")
            if self.curve_store is store and not self._learning_reset_pending:
                await store.save_operation_history([("morning_v19", wall_now, record)])

        self._track_operation(persist())
        self._v19_key = key

    def _record_extension_review(self, decision, now, wall_now, buffered=False):
        cycle = self.curve_tracker.cycle
        if (self.controller.mode != "auto" or self.actuator.observed is not True
                or cycle is None or cycle.off_at is not None or self._predictive_stop is not None):
            return
        try:
            self._extension_history.ensure(cycle.id, cycle.started_at)
            elapsed = max(0.0, (now - self.actuator.changed_at) / 60)
            plan = self.runtime_off_plan or {}
            row = dict(self._extension_review_context or {
                "status": "not_evaluated", "reason": "PREDICTION_NOT_REVIEWED", "path": "none",
                "target": self._predictive_off_target(), "previous_plan": plan.get("planned_minutes"),
                "candidate_minutes": 0.0, "granted_minutes": 0.0,
            })
            row.update(at=wall_now, elapsed_minutes=elapsed, interval=int(elapsed // 5),
                       temperature_report_at=(self.temperature_last_reported.timestamp()
                                              if isinstance(self.temperature_last_reported, datetime) else None),
                       temperature=self.controller.temperature, decision=decision.state,
                       outdoor_temperature=plan.get("outdoor_temperature"),
                       command="buffered" if buffered else ("on" if decision.heating else "off"),
                       planned_minutes=plan.get("planned_minutes"),
                       extension_minutes=plan.get("extension_minutes", 0.0),
                       dynamic_extension_minutes=plan.get("dynamic_extension", 0.0),
                       common_extension_minutes=plan.get("common_extension", 0.0),
                       original_planned_minutes=plan.get("original_planned_minutes", plan.get("planned_minutes")),
                       deadline_after=plan.get("planned_off_at"),
                       maximum_remaining_minutes=(max(0.0, (self._maximum_on_deadline - now) / 60)
                                                  if self._maximum_on_deadline is not None else None))
            # Protective OFF bypasses both target and response buffering. Related: evaluate() final actuator gate.
            response_buffered = self.climate_targets is not None and self.actuator.busy
            fault_stop = decision.state == "FAULT" and (not response_buffered or self.controller.sensor_fault
                or bool(self.controller.faults - {"overheat"}) or self.actuator.observed is None)
            startup_stop = (not self._startup_sensor_ready and not self.controller.faults and
                            (decision.state == "STARTUP" or (decision.state == "FAULT" and self.controller.sensor_fault)))
            if not decision.heating and (fault_stop or decision.state == "MAXIMUM_RUNTIME_LIMIT"
                                        or self._runtime_limit_stop_pending or startup_stop):
                row["command"] = "off"
            row["saving"] = saving_evidence(self.morning_plan, self._saving_review_reason)
            if self._pending_plan_changes:
                row["plan_changes"] = copy_evidence(self._pending_plan_changes[-32:])
                row["plan_change_dropped"] = self._plan_change_dropped
            appended = self._extension_history.append(row)
            history = self._extension_history.snapshot(cycle.id)
            for control in (self.hybrid_control_support, (self.off_prediction or {}).get("off_control")):
                if isinstance(control, dict):
                    control["extension_history"] = deepcopy(history)
            if appended:
                self._queue_operation("off_extension_review", wall_now, {
                    "cycle_id": cycle.id, "started_at": cycle.started_at, "review": row,
                })
        except Exception as err:
            _LOGGER.warning("Extension review evidence unavailable (%s)", type(err).__name__)

    # Backfill historical observations without blocking actuation; related: operation_history_backfill.py.
    async def _backfill_forecast_history(self, store, last_off, last_cooling):
        await operation_history_backfill.backfill_forecast_history(store, last_off, last_cooling)

    async def _backfill_heater_history(self, store, until):
        await operation_history_backfill.backfill_heater_history(
            self.hass, self.heaters, self._heater_state, store, until,
        )

    def _record_confirmed_run(self, heater: bool | None, now: float) -> None:
        if heater is False:
            self._confirmed_on_since = self._maximum_on_deadline = None
            self._runtime_limit_stop_pending = False
        elif heater is True and self._confirmed_on_since is None:
            self._confirmed_on_since = now
            self._maximum_on_deadline = now + 60 * self.controller.settings.initial_maximum_on_minutes

    def _optional_temperature(self, entity_id: str | None, _now: float) -> float | None:
        """Return the sampled value of a configured temperature sensor."""
        return self._temperature(self._sensor_samples.get(entity_id))

    # Centralize explicit OFF waits without changing startup or reload exceptions.
    # Related: controller.py, actuator.py, storage.py, test_restart_resume.py.
    def _set_off_changed_at(self, changed_at: float, *, retain_climate: bool = False) -> None:
        self.actuator.changed_at = changed_at
        if retain_climate:
            self._restored_climate_off_at = changed_at

    def _extended_off_deadline(self) -> float:
        return max(self._minimum_off_until or 0.0, self._reload_off_until)

    def _set_minimum_off_deadline(self, deadline: float, *, extend: bool = False) -> None:
        self._minimum_off_until = max(self._minimum_off_until or 0.0, deadline) if extend else deadline

    def _minimum_off_duration(self, run_seconds: float) -> float:
        # Apply the factor at confirmed OFF. Related: controller.py, config_flow.py.
        settings = self.controller.settings
        return max(settings.minimum_off_time, settings.minimum_off_multiplier * run_seconds)

    def _minimum_off_deadline(self) -> float:
        """Return the configured OFF deadline extended by the last ON runtime."""
        configured = self.actuator.changed_at + self.controller.settings.minimum_off_time
        return max(configured, self._extended_off_deadline())

    # Resolve daily schedule boundaries on the HA local clock; related: time.py, storage.py.
    # Freeze the OFF forecast and astronomical sunrise; related: curve_learning.py.
    def _sunrise_peak_baseline(self, off_at: float) -> dict | None:
        # Use the dashboard's committed recent MAE, frozen at OFF; related: curve_storage.py.
        metrics = self.curve_store.heating_metrics if isinstance(self.curve_store, CurveStore) else {}
        mae = metrics.get("mean_absolute_peak_error")
        if type(mae) not in (int, float) or not isfinite(mae) or not 0 <= mae <= 0.5:
            return None
        peak = self._off_predictions.get("curve")
        sun = self.hass.states.get("sun.sun")
        rising = sun.attributes.get("next_rising") if sun is not None else None
        if peak is None or not isfinite(peak) or not isinstance(rising, str):
            return None
        try:
            sunrise = datetime.fromisoformat(rising)
        except ValueError:
            return None
        if sunrise.tzinfo is None or sunrise.timestamp() < off_at:
            return None
        if sun.state == "above_horizon":
            from homeassistant.helpers.sun import get_astral_event_date

            today = get_astral_event_date(self.hass, "sunrise", datetime.fromtimestamp(off_at, UTC))
            cycle = self.curve_tracker.cycle
            # Include heating started during the first two hours of daylight.
            # Related: solar_observation.py, curve_tracker.py. Keep the existing excess threshold.
            if (today is not None and cycle is not None and today.timestamp() <= off_at
                    and cycle.started_at <= today.timestamp() + 2 * 3600):
                sunrise = today
        return {"predicted_peak": peak, "sunrise_at": sunrise.timestamp(), "threshold": 0.5,
                "ends_observation": True, "mean_absolute_error": mae}

    # Extend the diagnostic past peak completion; related: curve_storage.py, frontend/panel.js.
    def _update_sunrise_diagnostic(self, temperature: float | None, now: float) -> None:
        if (self._sunrise_diagnostic is None or temperature is None or self._learning_reset_pending
                or not isinstance(self.curve_store, CurveStore)):
            return
        cycle_id, curve_type, excess = self._sunrise_diagnostic
        if now < excess["sunrise_at"]:
            return
        difference = temperature - excess["predicted_peak"]
        maximum = excess.get("maximum_excess")
        if maximum is not None and difference <= maximum:
            return
        excess["maximum_excess"] = difference
        if difference > excess["threshold"] + 1e-9 and "first_at" not in excess:
            excess.update(first_at=now, first_temperature=temperature)
        task = asyncio.create_task(self._save_sunrise_diagnostic(self.curve_store, cycle_id, curve_type, dict(excess)))
        self._curve_tasks.add(task)
        task.add_done_callback(self._curve_tasks.discard)

    async def _save_sunrise_diagnostic(self, store: CurveStore, cycle_id: str,
                                       curve_type: str, excess: dict) -> None:
        try:
            await store.update_sunrise_excess(cycle_id, curve_type, excess)
            self._notify()
        except Exception as err:
            _LOGGER.warning("Sunrise diagnostic could not be saved (%s)", type(err).__name__)

    # Schedule passive samples one hour after sunrise; related: curve_learning.py, curve_storage.py.
    def _observe_solar_gain(self, now: float, wall_now: float) -> float | None:
        if self.curve_store is None or self._learning_reset_pending:
            self._solar_observation = None
            return None
        sun = self.hass.states.get("sun.sun")
        if sun is None or sun.state not in ("above_horizon", "below_horizon"):
            if self._solar_observation is not None:
                self._solar_finished = self._solar_observation.sunrise_at
                self._solar_observation = None
            return None
        rising = sun.attributes.get("next_rising")
        try:
            event = datetime.fromisoformat(rising) if isinstance(rising, str) else None
        except ValueError:
            event = None
        upcoming = event.timestamp() if event is not None and event.tzinfo is not None else None
        if self._solar_sunrise is None or (
            self._solar_finished == self._solar_sunrise and upcoming is not None and upcoming > wall_now
        ):
            self._solar_sunrise = upcoming
        sunrise = self._solar_sunrise
        if sunrise is None or sunrise == self._solar_finished:
            return None
        starts_at = sunrise + SOLAR_START_DELAY_SECONDS
        if wall_now < starts_at:
            return now + starts_at - wall_now

        observation = self._solar_observation
        pending_peak = self.curve_tracker.cycle
        no_rise_limit_expired = (
            (observation is None or observation.rise_started_at is None)
            and wall_now - starts_at >= self.peak_observation_seconds
        )
        if (self.actuator.observed is not False or self._aggregate_heater_state() is not False
                or self.actuator.pending is not None or self._learning_outage_deadline is not None
                or self.preset == "away"
                or (pending_peak is not None and pending_peak.peak_at is None)
                or no_rise_limit_expired):
            self._solar_finished = sunrise
            self._solar_observation = None
            return None
        if observation is None:
            observation = self._solar_observation = SolarGainObservation(sunrise)
        expected = starts_at + len(observation.samples) * BUCKET_SECONDS
        if wall_now < expected:
            return now + expected - wall_now
        temperature = self.controller.temperature
        elevation = sun.attributes.get("elevation")
        if (wall_now - expected > 30 or temperature is None
                or type(elevation) not in (float, int) or not isfinite(elevation)):
            self._solar_finished = sunrise
            self._solar_observation = None
            return None

        weather = self._sensor_samples.get(self.sunrise_weather_entity)
        sunny = (int(weather.state == "sunny") if weather is not None
                 and weather.state not in ("unknown", "unavailable") else None)
        outdoor_temperature = self._optional_temperature(self.outdoor_sensor, now)
        # Pair each solar sample with weather and recent heater evidence for Issue #31 analysis.
        # Related: curve_learning.py SolarGainObservation, curve_storage.py, frontend/panel.js.
        heat_cycle = self.curve_tracker.cycle
        if heat_cycle is None and self.curve_tracker._cooling_tail is not None:
            heat_cycle = self.curve_tracker._cooling_tail.cycle
        heater_off_at = (heat_cycle.off_at if heat_cycle is not None and heat_cycle.off_at is not None
                         else self.curve_tracker.last_off_at)
        heater_peak_at = heat_cycle.peak_at if heat_cycle is not None else None
        heater_peak_temperature = heat_cycle.peak_temperature if heat_cycle is not None else None
        # Preserve each sampled weather state for collection-only patterns; related: solar_observation.py.
        finished = observation.sample(
            wall_now, temperature, elevation, sunny, outdoor_temperature=outdoor_temperature,
            weather_state=weather.state if weather is not None else None,
            heater_off_at=heater_off_at, heater_peak_at=heater_peak_at,
            heater_peak_temperature=heater_peak_temperature,
        )
        # Cut cooling at the first rising sample, not the end of solar observation.
        # Related: curve_tracker.py, solar_observation.py.
        if observation.rise_started_at is not None:
            self.curve_tracker.stop_saving_cooling_at_rise(observation.rise_started_at)
            self.departure.cancel("SOLAR_RISE", at=wall_now)
            self._queue_curve_results()
        if finished:
            self._solar_finished = sunrise
            self._solar_observation = None
            result = observation.result(wall_now, self.controller.mode, self.preset)
            task = asyncio.create_task(self._save_curve_result(result))
            self._curve_tasks.add(task)
            task.add_done_callback(self._curve_tasks.discard)
            return None
        return now + expected + BUCKET_SECONDS - wall_now


    # Use the same learning gate for control and diagnostics. Related: curve_learning.py, binary_sensor.py.
    @property
    def predictive_activation_sample_count(self) -> int:
        """Count usable runtime samples for both feature switches; related: switch.py."""
        if self._learning_reset_pending or self._curve_storage_failed:
            return 0
        model = getattr(self.curve_store, "model", None)
        return len(model.runtime_samples) if model is not None else 0

    # Accept standard clear-night conditions for control, without relabeling solar learning.
    # Related: predictive_off_control.py, solar_observation.py, test_runtime.py.
    def _sunrise_weather_allows(self) -> bool:
        if not self.sunrise_weather_entity:
            return True
        weather = self.hass.states.get(self.sunrise_weather_entity)
        return getattr(weather, "state", None) in ("sunny", "clear-night")

    # Offset only the daylight cap, never solar learning or departure forecasts. Related: controller.py.
    # Find a future saving window without changing actual daylight state; related: predictive_off_control.py.
    def _saving_window_overlaps(self, start: float, end: float) -> bool:
        if (not self.sunrise_enabled or not self._sunrise_weather_allows()
                or not isfinite(start) or not isfinite(end) or end < start):
            return False
        from homeassistant.helpers.sun import get_astral_event_date

        zone = getattr(getattr(self.hass, "config", None), "time_zone", None)
        first_day = datetime.fromtimestamp(start, ZoneInfo(zone) if zone else UTC).date()
        last_day = datetime.fromtimestamp(end, ZoneInfo(zone) if zone else UTC).date()
        settings = self.controller.settings
        for offset in range((last_day - first_day).days + 1):
            day = first_day + timedelta(days=offset)
            rise = get_astral_event_date(self.hass, "sunrise", day)
            sunset = get_astral_event_date(self.hass, "sunset", day)
            if rise is None or sunset is None:
                continue
            window_start = rise.timestamp() + 60 * settings.sunrise_delay_minutes
            window_end = sunset.timestamp() - 60 * settings.sunset_advance_minutes
            if window_start < window_end and start < window_end and end >= window_start:
                return True
        return False

    def _saving_daylight(self, now: float) -> bool:
        sun = self.hass.states.get("sun.sun")
        if (not self.sunrise_enabled or not self._sunrise_weather_allows()
                or getattr(sun, "state", None) != "above_horizon"):
            return False
        settings = self.controller.settings
        if not (settings.sunrise_delay_minutes or settings.sunset_advance_minutes):
            return True
        from homeassistant.helpers.sun import get_astral_event_date

        zone = getattr(getattr(self.hass, "config", None), "time_zone", None)
        today = datetime.fromtimestamp(now, ZoneInfo(zone) if zone else UTC).date()
        rise = get_astral_event_date(self.hass, "sunrise", today)
        sunset = get_astral_event_date(self.hass, "sunset", today)
        return (rise is not None and sunset is not None
                and rise.timestamp() + 60 * settings.sunrise_delay_minutes <= now
                < sunset.timestamp() - 60 * settings.sunset_advance_minutes)

    def _sunrise_ready(self, now: float) -> bool:
        if self._learning_reset_pending or self._curve_storage_failed or self.curve_store is None:
            return False
        model = getattr(self.curve_store, "model", None)
        if model is None or self.predictive_activation_sample_count < MIN_PREDICTIVE_ACTIVATION_SAMPLES:
            return False
        sunrise = getattr(self.curve_store, "sunrise_runtime_model", None)
        return bool(model.off_ready_models(now) or (sunrise and "runtime" in sunrise.off_ready_models(now)))

    def _sunrise_response_minutes(self) -> float | None:
        """Use the nearest-rank P75 of the last ten usable regular response delays."""
        # Missing response evidence retains the existing OFF-time overlap check.
        # Related: predictive_off_control.py, test_runtime.py.
        model = getattr(self.curve_store, "model", None)
        delays = [row[2] for row in getattr(model, "runtime_samples", ())
                  if row[2] is not None and isfinite(row[2]) and row[2] > 0]
        return sorted(delays[-10:])[7] if len(delays) >= 10 else None

    # Keep advisory morning goals out of thermostat and runtime fallback targets.
    # Related: predictive_off_control.py, departure_cooling.py; daylight keeps its own cap.
    def _predictive_off_target(self) -> float:
        if self.sunrise_control_active:
            return self.controller.target
        return self.controller.stop_target("auto")

    @property
    def sunrise_saving_active(self) -> bool:
        """Expose the active AUTO saving target; related: climate.py, frontend/panel.js."""
        return self.controller.mode == "auto" and self._sunrise_daylight

    # Keep planned saving distinct from the actual daylight sensor; related: predictive_off_control.py, storage.py.
    @property
    def sunrise_control_active(self) -> bool:
        return self.sunrise_saving_active or (self.controller.mode == "auto" and self.sunrise_enabled
                                              and self._sunrise_anticipated)

    # Keep independent saving preferences. Related: switch.py, storage.py.
    def set_sunrise_schedule(self, *, enabled: bool) -> None:
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        self.sunrise_enabled = enabled
        self.evaluate()

    def set_automatic_saving(self, enabled: bool) -> None:
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        self.automatic_saving = enabled
        self.evaluate()

    def _aggregate_heater_state(self) -> bool | None:
        """Return a state only when every room switch confirms the same value."""
        values = tuple(self._heater_states.values())
        if not values or any(value is None for value in values):
            return None
        return values[0] if all(value == values[0] for value in values) else None

    def _mark_heater_unavailable(self, now: float) -> None:
        """Latch unavailable only when the aggregate switch state stays unknown for 10s."""
        if self._heater_unavailable_started is None:
            self._heater_unavailable_started = now

    async def _send(self, heating: bool) -> None:
        """Dispatch the heater command; related: actuator.py and config_flow.py."""
        if self.climate_targets is not None:
            data = {"entity_id": self.heater, "temperature": self._climate_target(heating)}
            if heating:
                data["hvac_mode"] = "heat"
            await self.hass.services.async_call("climate", "set_temperature", data, blocking=True)
            return
        await self.hass.services.async_call(
            "switch", "turn_on" if heating else "turn_off",
            {"entity_id": self.heaters[0] if len(self.heaters) == 1 else list(self.heaters)},
            blocking=True,
        )

    def _fault(self, fault: str) -> None:
        if fault not in self.controller.faults:
            _LOGGER.warning("%s entered fault: %s", self.heater, fault)
        self.controller.faults.add(fault)
        self._queue_evaluate()

    # Keep reconnect and immediate overrides on the same fault path; related: controller.py, storage.py.
    def _latch_external_override(self) -> None:
        already_latched = "external_override" in self.controller.faults
        previous_mode = self.controller.mode if self.controller.mode in ("heat", "auto") else None
        if self.controller.mode == "auto":
            self.controller.auto_external_override = True
        self.controller.mode = "off"
        self._recovery_overrides.clear()
        self._fault("external_override")
        if len(self.heaters) > 1 or self.climate_targets is not None:
            self.actuator.request(False, retry=True, force=True)
        if already_latched and previous_mode is None:
            return
        self._external_override_resume_mode = previous_mode
        minutes = self.controller.settings.external_override_auto_recovery_minutes
        self._override_recovery_deadline = (
            self.hass.loop.time() + minutes * 60 if minutes > 0 and previous_mode is not None else None
        )
        if not already_latched:
            self._notify_external_override()

    # Reconnect resync replaces a permanent override lock; related: controller.py, const.py.
    def _resync_after_heater_recovery(self, heater: str) -> None:
        """Return to the configured target after a reconnect mismatch within safety guards."""
        self._recovery_overrides.pop(heater, None)
        # Preserve faults raised after reconnect. Related: actuator.py, _state_event.
        if self.actuator.busy and self.actuator.desired:
            # Drop the stale ON confirmation without sending OFF to a confirmed-OFF heater.
            self.actuator.request(False)
        _LOGGER.info("%s re-syncing to the configured target after heater recovery", self.heater)

    def _clear_external_override_recovery(self, *, dismiss: bool = False) -> None:
        """Forget a pending manual-override recovery; related: set_mode, _recover_external_override_if_due."""
        self._external_override_resume_mode = None
        self._override_recovery_deadline = None
        if not dismiss:
            return
        try:
            from homeassistant.components import persistent_notification

            dismiss_notification = getattr(persistent_notification, "async_dismiss", None)
            if dismiss_notification is not None:
                dismiss_notification(self.hass, f"{DOMAIN}_external_override_{self.entry.entry_id}")
        except Exception:
            _LOGGER.debug("Could not dismiss external override notification")

    def _recover_external_override_if_due(self, now: float) -> None:
        """Restore the previous mode once a genuine override recovery is due."""
        deadline = self._override_recovery_deadline
        if deadline is None or now < deadline:
            return
        if "external_override" not in self.controller.faults:
            self._clear_external_override_recovery()
            return
        resume = self._external_override_resume_mode
        if (self.controller.faults != {"external_override"} or resume not in ("heat", "auto")
                or not self._ha_started or self.in_startup_settle or not self.controller.sensor_ready(now)
                or self.actuator.observed is not False or self.actuator.busy):
            # Recheck after startup settle or while another fault or the sensor still blocks control.
            self._override_recovery_deadline = now + RECOVERY_INTERVAL
            return
        # Apply manual recovery checks. Related: controller.py, actuator.py.
        self.controller.set_mode(resume, now, self.actuator.observed, self.actuator.changed_at)
        self._clear_external_override_recovery(dismiss=True)
        _LOGGER.info("%s returned to %s after external override recovery", self.heater, resume)

    # Tell the user when control stops for an external operation; related: persistent_notification.
    def _notify_external_override(self) -> None:
        try:
            from homeassistant.components import persistent_notification

            language = str(getattr(getattr(self.hass, "config", None), "language", "en")).lower()
            room = self.entry.title
            entities = ", ".join(self.heaters)
            minutes = self.controller.settings.external_override_auto_recovery_minutes
            resume = self._external_override_resume_mode
            if language.startswith("ko"):
                title = "바닥난방 외부 조작 감지"
                if minutes > 0 and resume is not None:
                    next_step = f"{minutes}분 뒤 {resume.upper()} 모드로 자동 복귀합니다."
                else:
                    next_step = "자동 복귀가 꺼져 있어 센서·히터 OFF 확인 뒤 직접 모드를 다시 선택해야 합니다."
                message = (f"{room} 난방기에 외부 조작이 감지되어 제어를 멈추고 OFF로 전환했습니다. "
                           f"이번 사이클은 학습에서 제외됩니다. {next_step} 대상 엔티티: {entities}")
            else:
                title = "External heater override detected"
                if minutes > 0 and resume is not None:
                    next_step = f"It will return to {resume.upper()} mode automatically in {minutes} minutes."
                else:
                    next_step = ("Automatic recovery is off; select the mode again after confirming a valid "
                                 "sensor and heater OFF.")
                message = (f"Control for {room} stopped and switched to OFF because the heater was operated "
                           f"externally. This cycle was excluded from learning. {next_step} Entities: {entities}")
            persistent_notification.async_create(
                self.hass, message, title=title,
                notification_id=f"{DOMAIN}_external_override_{self.entry.entry_id}",
            )
        except Exception:
            _LOGGER.exception("Could not create external override notification for %s", self.entry.entry_id)

    def _queue_evaluate(self) -> None:
        """Coalesce actuator completions without recursively starting commands."""
        if self.started and not self._closed and self._queued is None:
            self._queued = self.hass.loop.call_soon(self._evaluate_queued)

    # Report startup recovery failures once per entry without affecting heater control.
    # Related: test_restart_resume.py, Home Assistant persistent_notification.
    def _notify_startup_connection_problem(self, missing: list[str]) -> None:
        try:
            from homeassistant.components import persistent_notification

            language = str(getattr(self.hass.config, "language", "en")).lower()
            room = self.entry.title
            entities = ", ".join(missing)
            if language.startswith("ko"):
                title = "바닥난방 연결 확인 필요"
                message = (f"{room}의 연결된 기기 상태를 확인할 수 없어 난방 정지를 요청했습니다. "
                           f"다음 엔티티와 관련 구성요소를 확인해 주세요: {entities}")
            else:
                title = "Floor heating connection needs attention"
                message = (f"A heating stop was requested for {room} because connected entities "
                           f"could not be verified. Check these entities and their integrations: {entities}")
            persistent_notification.async_create(
                self.hass, message, title=title,
                notification_id=f"{DOMAIN}_startup_{self.entry.entry_id}",
            )
        except Exception:
            _LOGGER.exception("Could not create startup recovery notification for %s", self.entry.entry_id)

    def _evaluate_queued(self) -> None:
        self._queued = None
        self.evaluate()

    def evaluate(self) -> None:
        """Perform an atomic decision and schedule the next relevant deadline."""
        if not self.started or self._closed:
            return
        self._extension_review_context = None
        self._residual_wait_context = None
        now = self.hass.loop.time()
        self._refresh_startup_heaters(now)
        # Honor the earliest persisted safety cutoff while the heater reconnects; related: storage.py.
        pending_state = self._pending_operating_state or {}
        pending_cutoffs = [pending_state.get("runtime_off_planned_at"), pending_state.get("maximum_on_deadline")]
        if pending_state.get("morning_limit"):
            pending_cutoffs.append(pending_state["morning_limit"]["until"])
        pending_on = pending_state.get("confirmed_on_since")
        if isinstance(pending_on, (int, float)) and not isinstance(pending_on, bool):
            pending_cutoffs.append(pending_on + 60 * self.controller.settings.initial_maximum_on_minutes)
        valid_pending_cutoffs = [cutoff for cutoff in pending_cutoffs
                                 if isinstance(cutoff, (int, float)) and not isinstance(cutoff, bool)
                                 and isfinite(cutoff)] if pending_state.get("held_on") is True else []
        pending_wait = max(0.0, min(valid_pending_cutoffs) - time.time()) if valid_pending_cutoffs else None
        pending_due = pending_wait == 0.0
        # Wait for HA startup without changing the heater or fabricating observations.
        # Related: homeassistant.helpers.start, storage.py, test_restart_resume.py.
        if (not self._ha_started and self.controller.mode != "off"
                and not self.controller.faults and not self.controller.sensor_fault and not pending_due
                and not (self.actuator.observed is True and (
                    (self._runtime_off_planned_at is not None and self._plan_seconds_left(self._runtime_off_planned_at, now) <= 0)
                    or (self._morning_limit is not None and now >= self._morning_limit[1])
                    or (self._maximum_on_deadline is not None and now >= self._maximum_on_deadline)))):
            self._read_current_temperature(now)
            if not self.controller.faults and not self.controller.sensor_fault:
                if self._timer is not None:
                    self._timer.cancel()
                delay = min(STARTUP_RETRY_INTERVAL, pending_wait) if pending_wait is not None else STARTUP_RETRY_INTERVAL
                if self._morning_limit is not None:
                    delay = min(delay, max(.001, self._morning_limit[1]-now))
                self._timer = self.hass.loop.call_later(max(0.001, delay), self.evaluate)
                self._notify()
                return
        # A known inherited ON may continue while the sensor reconnects, until the
        # saved cutoff, maximum runtime, or startup deadline. Related: controller.py, storage.py.
        if (self._ha_started and self.in_startup_settle and self._startup_resumed_on
                and self.actuator.observed is True and not self._startup_sensor_ready
                and self.controller.mode in ("heat", "auto")
                and not self.controller.faults and not self.controller.sensor_fault):
            self._read_current_temperature(now)
            deadlines = [self._startup_settle_until, now + STARTUP_RETRY_INTERVAL]
            deadlines.extend(deadline for deadline in (self._runtime_off_planned_at, self._maximum_on_deadline)
                             if deadline is not None)
            if self._morning_limit is not None:
                deadlines.append(self._morning_limit[1])
            if (not self._startup_sensor_ready and self.controller.temperature is None and not self.controller.faults
                    and not self.controller.sensor_fault and min(deadlines) > now):
                if self._timer is not None:
                    self._timer.cancel()
                self.decision = Decision(True, "STARTUP_HOLD", min(deadlines))
                self._timer = self.hass.loop.call_later(min(deadlines) - now, self.evaluate)
                self._notify()
                return
        # Preserve the saved ON plan and learning cycle while a held heater restores.
        # Related: storage.py, curve_learning.py, test_restart_resume.py.
        if (self.in_startup_settle and not pending_due and self._pending_operating_state is not None
                and self._pending_operating_state.get("held_on") is True
                and self.actuator.observed is not True
                and self.controller.mode in ("heat", "auto")
                and not self.controller.faults and not self.controller.sensor_fault):
            self._read_current_temperature(now)
            if not self.controller.faults and not self.controller.sensor_fault:
                if self._timer is not None:
                    self._timer.cancel()
                self._timer = self.hass.loop.call_later(
                    max(0.001, min(STARTUP_RETRY_INTERVAL, self._startup_settle_until - now,
                                   pending_wait if pending_wait is not None else STARTUP_RETRY_INTERVAL)),
                    self.evaluate,
                )
                self._notify()
                return
        if self._startup_settle_until is not None and (now >= self._startup_settle_until or pending_due):
            unresolved_held = (self._pending_operating_state is not None
                               and self._pending_operating_state.get("held_on") is True
                               and self.actuator.observed is not True)
            # The first timeout produces one persistent notice per room; related: climate.py.
            if (now >= self._startup_settle_until and self.controller.mode in ("heat", "auto")):
                missing = [] if self._startup_sensor_ready else [self.sensor]
                missing.extend(heater for heater in self.heaters
                               if self._heater_states.get(heater) is None or unresolved_held)
                if missing:
                    self._notify_startup_connection_problem(missing)
            self._startup_settle_until = None
            self._startup_persisted_temperature = None
            self._startup_persisted_temperature_at = None
            self._startup_resumed_on = False
            if not self._startup_sensor_ready:
                self._next_sensor_check = min(self._next_sensor_check, now)
            if self._pending_tracker_restore is not None:
                self._resolve_pending_tracker_restore(
                    time.time(), self.actuator.observed,
                    self.controller.temperature if self._startup_sensor_ready else None,
                    force_close_reason="RESTART_GAP",
                )
            self._pending_operating_state = None
            if unresolved_held:
                self.controller.faults.add("heater_unavailable")
                self._set_minimum_off_deadline(now + self.controller.settings.minimum_off_time, extend=True)
                self.actuator.request(False, retry=True, force=True)
        # Confirm a lasting mismatch even if no new reports arrive; related: _state_event, const.py.
        for heater, deadline in tuple(self._heater_recovery_deadlines.items()):
            if deadline is not None and now >= deadline:
                del self._heater_recovery_deadlines[heater]
                if heater in self._recovery_overrides:
                    observed_state, explicit_climate_off = self._recovery_overrides[heater]
                    if observed_state is False and not explicit_climate_off:
                        # A heater that returned OFF while heat was expected is re-synced to the
                        # configured target instead of latching a permanent override fault.
                        self._resync_after_heater_recovery(heater)
                    else:
                        self._latch_external_override()
        self._recover_external_override_if_due(now)
        # Check both boundaries at the same instant. Related: controller.py.
        wall_now = time.time()
        self._sunrise_daylight = self._saving_daylight(wall_now) and self._sunrise_ready(wall_now)
        waiting_for_climate_off = (
            self.climate_targets is not None and not self.actuator.desired
            and self.actuator.observed is True
        )
        if self.actuator.pending is not False and not waiting_for_climate_off:
            self._predictive_stop = None
        if self._heater_unavailable_started is not None:
            if self._aggregate_heater_state() is not None:
                self._heater_unavailable_started = None
                self.controller.faults.discard("heater_unavailable")
            elif (not self._startup_heater_waiting(now)
                  and now - self._heater_unavailable_started >= HEATER_UNAVAILABLE_DELAY):
                self._heater_unavailable_started = None
                self.controller.faults.add("heater_unavailable")
        if self.curve_store is not None and now >= self._curve_cleanup_at:
            self._curve_cleanup_at = now + 24 * 3600
            task = asyncio.create_task(self._cleanup_curves())
            self._curve_tasks.add(task)
            task.add_done_callback(self._curve_tasks.discard)
        self._resolve_learning_outage(now, None)
        self._read_current_temperature(now)
        if self._tracker_restore_ready():
            self._resolve_pending_tracker_restore(
                time.time(), self.actuator.observed, self.controller.temperature,
            )
        if (self._learning_outage_deadline is None
                and (self.climate_targets is None or self.actuator.pending is None)):
            self.curve_tracker.advance(time.time())
        self._queue_curve_results()
        # Restore the anticipated policy only for its still-active reservation; related: storage.py.
        # Recheck live weather after restart and during a retained reservation.
        # Related: storage.py, predictive_off_control.py, test_runtime.py.
        self._sunrise_anticipated = bool(self._sunrise_weather_allows()
                                         and self.actuator.observed is True and self.runtime_off_plan
                                         and self.runtime_off_plan.get("sunrise_anticipated"))
        wall_now = time.time()
        solar_deadline = self._observe_solar_gain(now, wall_now)
        try:
            self._saving_review_reason = None
            self.morning_plan = self._morning_plan(wall_now)
            if (self.morning_plan.get("status") == "ready" and self.curve_store is not None
                    and not self._curve_storage_failed and not self._learning_reset_pending
                    and self.controller.mode == "auto" and self.preset == "home"):
                if self.sunrise_control_active:
                    self.morning_plan.update(status="daylight", priority="sunrise")
                elif self._morning_supported(now, wall_now):
                    self.morning_plan["priority"] = "automatic"
        except (ValueError, KeyError, TypeError, OverflowError, OSError, AttributeError):
            self.morning_plan = {"status": "unknown_day"}
        startup_hold = self._can_startup_hold(now, wall_now)
        # Morning candidates require live predictive approval, not a thermostat override.
        # Related: predictive_off_control.py _morning_cutoff and controller.py decide.
        decision = self.controller.decide(
            now, self.actuator.observed, self.actuator.changed_at,
            minimum_off_deadline=self._minimum_off_deadline(),
            heating_stop_target=self._predictive_off_target() if self.controller.mode == "auto"
            and self.sunrise_control_active else None,
            startup_settle=self._startup_heater_waiting(now),
            startup_hold=startup_hold,
        )
        thermostat = decision
        self.off_prediction = None
        self.hybrid_control_support = None
        # Clear stale start diagnostics when safety, heating or residual waiting takes priority.
        # Related: climate.py, frontend/panel.js.
        self.start_prediction = {"predicted_minimum": None, "status":
            "disabled" if not self.prediction_on else
            "inactive" if self.controller.mode != "auto" else
            "heating" if self.actuator.observed is True else "blocked"}
        # The thermostat and safety decisions take priority over the runtime schedule.
        # Related: controller.py, _runtime_cutoff_decision.
        # Preserve the deadline through temporary sensor loss; related: predictive_off_control.py.
        if ((self.actuator.observed is False and not self._startup_held_on)
                or self.controller.mode != "auto"):
            self._reprice_extension_spent = 0.0
            self._clear_runtime_off_schedule(reason="HEATER_OFF" if self.actuator.observed is False else "AUTO_DISABLED")
        # Resume ordinary and extended plans after live evidence returns.
        # Related: predictive_off_control.py, storage.py, test_restart_resume.py.
        restored_cycle = self.curve_tracker.cycle
        if (self._restored_runtime_off_plan and self.runtime_off_plan
                and self.curve_store is not None and not self._curve_storage_failed
                and self._runtime_off_started_at == self.actuator.changed_at
                and self.actuator.observed is True and restored_cycle is not None
                and restored_cycle.off_at is None and self.curve_store.model.peak_samples
                and not self._learning_reset_pending
                and self._ha_started and self._startup_sensor_ready and self._startup_heater_ready
                and self.controller.mode == "auto" and decision.state == "HEATING"
                and restored_cycle.baseline is not None
                and restored_cycle.invalid_reason in (None, "AWAY_CYCLE")):
            self._restored_runtime_off_plan = False
        # Reprice only unissued reservations affected by morning policy changes.
        # Related: predictive_off_control.py, storage.py, actuator.py.
        limits = (self.runtime_off_plan or {}).get("runtime_shutdown_limits") or {}
        if (decision.state == "HEATING"
                and (not self._restored_runtime_off_plan or (limits.get("mode") == "sunrise_saving" and not self.sunrise_control_active))
                and not self._predictive_stop and self.actuator.pending is None and not waiting_for_climate_off
                and self.runtime_off_plan
                and limits.get("mode") and (limits["mode"] == "sunrise_saving") != self.sunrise_control_active):
            # Preserve consumed allowance while replacing an unissued policy-dependent reservation.
            # Related: storage.py, predictive_off_control.py.
            self._reprice_extension_spent = (self.runtime_off_plan.get("sunrise_prior_extension", 0)
                                              + self.runtime_off_plan.get("extension_minutes", 0))
            self._clear_runtime_off_schedule(reason="SUNRISE_POLICY_CHANGED")
            self._sunrise_anticipated = False
        if (self._restored_runtime_off_plan and self._runtime_off_planned_at is not None
                and self.actuator.observed is True and decision.state in ("HEATING", "STARTUP_HOLD")):
            # Preserve the committed cutoff after restart without rerunning forecast aggregation.
            # Related: storage.py, controller.py, test_restart_resume.py.
            cutoff = self._runtime_off_planned_at
            if (self._morning_limit is not None and self._morning_limit[0][1] == self.actuator.changed_at):
                cutoff = max(cutoff, self._morning_limit[1])
            if self._plan_seconds_left(cutoff, now) <= 0:
                decision = Decision(False, "PREDICTIVE_OFF")
            else:
                decision = Decision(True, decision.state, cutoff)
        elif self.controller.mode == "auto" and not self._learning_reset_pending and decision.state != "STARTUP_HOLD":
            base_decision = decision
            curve_decision = self._safe_model_prediction("curve", decision, now)
            if curve_decision is None:
                # Retain the committed stop when model evidence disappears; related: storage.py.
                if (self.runtime_off_plan and self._runtime_off_started_at == self.actuator.changed_at
                        and self.actuator.observed is True and decision.state == "HEATING"):
                    deadline = self._runtime_off_planned_at
                    decision = (Decision(True, "HEATING", deadline) if self._plan_seconds_left(deadline, now) > 0
                                else Decision(False, "PREDICTIVE_OFF"))
                if self._curve_storage_failed:
                    self.curve_fallback_reason = "CURVE_STORAGE_ERROR"
                elif (self.actuator.observed is True and decision.state == "HEATING"
                      and self.curve_store is not None
                      and len(self.curve_store.model.runtime_samples) < MIN_RUNTIME_SAMPLES):
                    self.curve_fallback_reason = "INSUFFICIENT_RUNTIME_SAMPLES"
                elif self.actuator.observed is True and decision.state == "HEATING":
                    self.curve_fallback_reason = "INSUFFICIENT_OFF_MODEL_DATA"
                else:
                    self.curve_fallback_reason = "INSUFFICIENT_CURVE_DATA"
                # ON prediction remains independent. An unsupported OFF model uses the thermostat decision.
                if self.actuator.observed is False:
                    decision = self._safe_model_prediction("existing", decision, now) or decision
            else:
                self.curve_fallback_reason = None
                decision = curve_decision
                # Reprice the initial reservation once when its ordinary horizon reaches daylight.
                # Related: storage.py, predictive_off_control.py, tests/test_runtime.py.
                plan = self.runtime_off_plan
                actual_reprice = bool(plan and self.sunrise_saving_active
                                      and (plan.get("runtime_shutdown_limits") or {}).get("mode") == "regular")
                if (plan and (not self.sunrise_control_active or actual_reprice) and self.sunrise_enabled
                        and self._sunrise_weather_allows()
                        and self.actuator.observed is True and self.actuator.pending is None
                        and not self._restored_runtime_off_plan
                        and self._sunrise_ready(wall_now)):
                    try:
                        # Include the learned ON-to-rise delay even when OFF precedes daylight.
                        # Related: curve_learning.py runtime_lag_from_buckets, predictive_off_control.py.
                        response = self._sunrise_response_minutes()
                        rise_at = wall_now + self.actuator.changed_at - now + (response or 0) * 60
                        overlaps = actual_reprice or self._saving_window_overlaps(
                            wall_now, max(plan["planned_off_at"], rise_at))
                    except (ImportError, ValueError, KeyError, TypeError, OverflowError, OSError, AttributeError):
                        overlaps = False
                    if overlaps:
                        prior_plan = deepcopy(plan)
                        prior_start, prior_end = self._runtime_off_started_at, self._runtime_off_planned_at
                        prior_forecast = deepcopy(self.off_prediction)
                        prior_info = deepcopy(self.heating_prediction_info)
                        prior_support = deepcopy(self.hybrid_control_support)
                        prior_morning = deepcopy(self.morning_plan)
                        prior_review = self._saving_review_reason
                        prior_extension_review = deepcopy(self._extension_review_context)
                        prior_changes = deepcopy(self._pending_plan_changes)
                        prior_dropped = self._plan_change_dropped
                        self._clear_runtime_off_schedule(reason="SUNRISE_REPRICE_TRIAL")
                        self._sunrise_anticipated = not self.sunrise_saving_active
                        adjusted = self._safe_model_prediction("curve", base_decision, now)
                        if adjusted is not None and self.runtime_off_plan is not None:
                            if self._sunrise_anticipated:
                                self.runtime_off_plan["sunrise_anticipated"] = True
                            consumed = prior_plan.get("sunrise_prior_extension", 0) + prior_plan.get("extension_minutes", 0)
                            if consumed > 0:
                                # A reprice must never grant the prior extension budget a second time.
                                # Related: predictive_off_control.py, storage.py.
                                self.runtime_off_plan["sunrise_no_extension"] = True
                                self._reprice_extension_spent = consumed
                                self.runtime_off_plan["sunrise_prior_extension"] = consumed
                            decision = adjusted
                            self._pending_plan_changes = prior_changes
                            self._plan_change_dropped = prior_dropped
                            self._note_plan_change(prior_plan, self.runtime_off_plan, "SUNRISE_REPRICED")
                        else:
                            self._sunrise_anticipated = False
                            self.runtime_off_plan = prior_plan
                            self._runtime_off_started_at, self._runtime_off_planned_at = prior_start, prior_end
                            self.off_prediction = prior_forecast
                            self.heating_prediction_info = prior_info
                            self.hybrid_control_support = prior_support
                            self.morning_plan = prior_morning
                            self._saving_review_reason = prior_review
                            self._extension_review_context = prior_extension_review
                            self._pending_plan_changes = prior_changes
                            self._plan_change_dropped = prior_dropped
                            self._note_plan_change(prior_plan, prior_plan, "SUNRISE_REPRICE_REJECTED", force=True)
        # A retained deadline still drives control without an interpolated peak; related: predictive_off_control.py.
        if self.runtime_off_plan and self._reprice_extension_spent:
            self.runtime_off_plan.update(sunrise_no_extension=True,
                                         sunrise_prior_extension=self._reprice_extension_spent)
        if self.runtime_off_plan and self.hybrid_control_support is None and self.actuator.observed is True:
            self.hybrid_control_support = self._reservation_control(
                self.runtime_off_plan, decision.state == "PREDICTIVE_OFF")
        cycle = self.curve_tracker.cycle
        # Keep safety overrides and the existing command path authoritative. Related: controller.py.
        self._morning_tick = None
        self._morning_trace = None
        if not waiting_for_climate_off:
            try:
                decision = self._live_morning_off(thermostat, decision, now, wall_now, cycle)
            except Exception as err:
                _LOGGER.warning("Live morning review unavailable (%s)", type(err).__name__)
        # A missing report or restart must not erase an already committed grant deadline.
        # Related: storage.py morning_limit and _live_morning_off simulation budget.
        decision = self._apply_morning_limit(decision, now, cycle)
        if self._learning_reset_in_progress and decision.heating:
            decision = Decision(False, "IDLE")
        if waiting_for_climate_off and decision.heating:
            decision = Decision(False, "IDLE")
        if self._recovery_overrides and decision.heating:
            decision = Decision(False, "IDLE")
        maximum_on_deadline = self._maximum_on_deadline
        # A confirmed ON at the hard limit always supplies the protective OFF, even after another stop.
        # Related: actuator.py request, final Climate buffer gate and test_runtime.py maximum-priority cases.
        if (self.actuator.observed is True
                and maximum_on_deadline is not None and now >= maximum_on_deadline):
            self._runtime_limit_stop_pending = True
            decision = Decision(False, "MAXIMUM_RUNTIME_LIMIT")
        if decision.state != self.decision.state:
            _LOGGER.info("%s control state: %s", self.heater, decision.state)
        self.decision = decision
        # Preserve restored display snapshots while a resumed reservation awaits fresh evidence.
        # Related: storage.py stop_forecast; keep its original generated_at for stale-data handling.
        if (not self.off_prediction and self._restored_runtime_off_plan and self.runtime_off_plan
                and self.actuator.observed is True and self.controller.mode == "auto"):
            self.off_prediction = deepcopy(self.runtime_off_plan.get("stop_forecast"))
        # Publish display-only selection after every control policy; never feed it back into the decision.
        # Related: peak_prediction.py, frontend/panel.js and delayed OFF request snapshots below.
        if self.off_prediction:
            primary = primary_peak_snapshot(self.off_prediction)
            if primary is not None:
                self.off_prediction["primary_forecast"] = primary
        # Observe the final decision without changing actuation. Related: predictive_off_control.py.
        self._track_saving_wait(wall_now, decision.heating)
        # Discard stale decisions outside AUTO. Related: start_learning.py, actuator.py.
        if self.controller.mode != "auto" and self._start_trace.context is not None:
            self._start_trace = StartTrace()
        target_buffered = self.climate_targets is not None and self._climate_target_timer is not None
        self._record_extension_review(decision, now, wall_now,
                                      target_buffered or (self.climate_targets is not None and self.actuator.busy))
        # Persist the reservation's published forecast for restart-time cutoff diagnostics; related: storage.py.
        if self.runtime_off_plan and self.off_prediction:
            self.runtime_off_plan["stop_forecast"] = deepcopy(self.off_prediction)
        if self.controller.mode != "off" and not (
            self.actuator.observed is None and self._startup_heater_waiting(now)
        ):
            # Freeze the exact forecast sent to the actuator; related: actuator.py, curve_storage.py.
            if (not target_buffered and not (self.climate_targets is not None and self.actuator.busy)
                    and decision.state in ("PREDICTIVE_OFF", "IDLE") and self.actuator.observed is True
                    and cycle is not None and self._predictive_stop is None
                    and self.actuator.pending is not False and not self.actuator.off_exhausted):
                # Classify saving for learning using the cycle's ON edge; related: curve_learning.py, curve_storage.py.
                sunrise_learning_exclusion = self.sunrise_control_active
                stop_target = self._predictive_off_target() if self.controller.mode == "auto" else self.controller.stop_target()
                # Freeze every autonomous stop, including thermostat stops and restored reservations.
                # Related: storage.py, curve_tracker.py, frontend/panel.js.
                frozen = (deepcopy(self.off_prediction or (self.runtime_off_plan or {}).get("stop_forecast") or {})
                          if decision.state == "PREDICTIVE_OFF" else {})
                frozen.setdefault("generated_at", wall_now)
                frozen["stop_state"] = decision.state
                if not frozen.get("off_control"):
                    forecast, comparable = self._hybrid_peak(now)
                    frozen["off_control"] = {"action": "base_control", "reason": "BASE_CONTROL",
                                             "comparable_cycles": comparable, "planned_minutes": None,
                                             "forecast_available": forecast is not None}
                    if forecast is not None:
                        frozen["diagnostic_forecast"] = {"predicted_peak": forecast["predicted_peak"],
                            "generated_at": wall_now, "target": stop_target, "source": "stop_decision"}
                        # A valid request-time residual estimate is a representative, not confirmation-time inference.
                        # Related: peak_prediction.py and storage.py; leave control predictions unchanged.
                        if valid_forecast(forecast):
                            frozen["residual_preview"] = dict(forecast)
                primary = primary_peak_snapshot(frozen)
                if primary is not None:
                    frozen["primary_forecast"] = primary
                # Freeze schedule evidence independently of the Peak model and OFF confirmation delay.
                # Related: storage.py _valid_off_control, frontend/panel.js stopPlans.
                if self.runtime_off_plan:
                    plan = self.runtime_off_plan
                    end, extension = plan.get("planned_off_at"), plan.get("extension_minutes", 0)
                    # Optional display evidence must not block a stop for incomplete legacy plans.
                    if (type(end) in (int, float) and 0 <= end <= 253402300799
                            and type(extension) in (int, float) and 0 <= extension <= 720
                            and end >= extension * 60):
                        frozen["off_control"].update(
                            decision_at=wall_now, planned_off_at=end,
                            initial_off_at=end - extension * 60,
                        )
                history = self._extension_history.snapshot(cycle.id)
                if history is not None:
                    frozen["off_control"]["extension_history"] = history
                self._predictive_stop = PredictiveStop(
                    cycle.id, frozen.get("decision_target", stop_target),
                    frozen, sunrise_learning_exclusion,
                    self._sunrise_response_minutes() if self.sunrise_control_active else None,
                )
                if sunrise_learning_exclusion:
                    self._predictive_stop.forecast["sunrise_anticipated"] = self._sunrise_anticipated
                    self._predictive_stop.forecast["sunrise_daylight_at_decision"] = self.sunrise_saving_active
                # Freeze only the diagnostic copy. Related: storage.py, curve_storage.py.
                saving = self._saving_evidence(True)
                if saving["saving_off"] and self._runtime_off_planned_at is not None:
                    self._predictive_stop.forecast["saving_planned_off_at"] = (
                        wall_now + self._runtime_off_planned_at - now)
                self._predictive_stop.forecast["automatic_saving"] = saving
            startup_forced_off = (
                not decision.heating
                and self.actuator.observed is True
                and not self._startup_sensor_ready
                and not self.controller.faults
                and (
                    decision.state == "STARTUP"
                    or (decision.state == "FAULT" and self.controller.sensor_fault)
                )
            )
            if startup_forced_off:
                self._startup_forced_off = True
            elif not decision.heating and self.actuator.pending is not False:
                self._startup_forced_off = False
            # Delay target-driven Climate commands while preserving protective stops.
            # Related: actuator.py, controller.py, tests/components/adaptive_floor_heating/test_runtime.py.
            response_buffered = self.climate_targets is not None and self.actuator.busy
            fault_stop = decision.state == "FAULT" and (
                not response_buffered or self.controller.sensor_fault
                or bool(self.controller.faults - {"overheat"}) or self.actuator.observed is None
            )
            protective_stop = not decision.heating and (
                fault_stop or decision.state == "MAXIMUM_RUNTIME_LIMIT"
                or self._runtime_limit_stop_pending or startup_forced_off
            )
            # Report the final actuator gate; related: frontend/panel.js.
            if self.hybrid_control_support:
                if protective_stop or (not decision.heating and decision.state != "PREDICTIVE_OFF"):
                    self.hybrid_control_support.update(action="override_off", reason=decision.state)
                elif target_buffered or response_buffered:
                    self.hybrid_control_support.update(action="buffered", reason=None)
            # Report the final ON gate independently of the forecast. Related: actuator.py, panel.js.
            if self.start_prediction.get("status") == "start":
                if decision.state != "PREDICTIVE_ON":
                    self.start_prediction["command"] = "overridden"
                elif target_buffered or response_buffered or (self.actuator.busy and not self.actuator.desired):
                    self.start_prediction["command"] = "buffered"
                else:
                    self.start_prediction["command"] = "pending" if self.actuator.busy else "requested"
            # Observe the final gate before dispatch. Related: start_learning.py, curve_storage.py.
            if self.controller.mode == "auto" and self.actuator.observed is False and not self._learning_reset_pending:
                self._record_start_decision(decision, now, target_buffered, response_buffered)
            if (not target_buffered and not response_buffered) or protective_stop:
                # Freeze before dispatch and preserve through coalesced calls. Related: actuator.py.
                if not decision.heating:
                    self._start_request = None
                elif not self.actuator.busy and self.actuator.observed is False:
                    self._start_request = (dict(deepcopy(self.start_prediction), requested_at=time.time(),
                                                target=self.controller.target, temperature=self.controller.temperature)
                                           if decision.state == "PREDICTIVE_ON" else None)
                self.actuator.request(decision.heating, predictive_start=decision.state == "PREDICTIVE_ON")
                # Only observe commands already dispatched. Related: morning_optimizer.py.
                if not protective_stop:
                    try:
                        self._record_v19(decision, now, wall_now, cycle)
                    except Exception as err:
                        _LOGGER.warning("V19 snapshot unavailable (%s)", type(err).__name__)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        deadlines = [self._next_sensor_check]
        if self._morning_tick is not None and decision.heating:
            deadlines.append(self._morning_tick)
        # Recheck the live residual forecast at the calculated runtime. Related: departure_cooling.py.
        if self.actuator.observed and (review := self.morning_plan.get("review")):
            review_at = self.actuator.changed_at + review["minutes"] * 60
            if review_at > now + .01:
                deadlines.append(review_at)
        if self.morning_plan.get("status") == "deferred" or self.morning_plan.get("priority") == "automatic":
            deadlines.append(now + max(.01, self.morning_plan["deadline"] - time.time()))
        if self._startup_settle_until is not None and now < self._startup_settle_until:
            deadlines.append(self._startup_settle_until)
            if self._startup_heater_waiting(now):
                deadlines.append(min(now + STARTUP_RETRY_INTERVAL, self._startup_settle_until))
            if decision.state == "STARTUP_HOLD" and self._startup_persisted_temperature_at is not None:
                freshness_deadline = now + max(
                    0.0,
                    self._startup_persisted_temperature_at + self.controller.settings.sensor_timeout - wall_now,
                )
                if freshness_deadline < self._startup_settle_until:
                    deadlines.append(freshness_deadline)
        if solar_deadline is not None:
            deadlines.append(solar_deadline)
        if self.automatic_saving and self.workday_sensor:
            zone = getattr(getattr(self.hass, "config", None), "time_zone", None)
            local = datetime.fromtimestamp(wall_now, ZoneInfo(zone) if zone else UTC)
            midnight = datetime.combine(local.date() + timedelta(days=1), ClockTime(), local.tzinfo)
            deadlines.append(now + midnight.timestamp() - wall_now)
        # Refresh held-state predictive slopes at five-minute boundaries without synthetic reports.
        # Related: history.py advance_time and TemperatureHistory.slope.
        if self.controller.mode == "auto" and self.controller.temperature is not None:
            deadlines.append((int(now // 300) + 1) * 300)
        if self._heater_unavailable_started is not None and not self._startup_heater_waiting(now):
            deadlines.append(self._heater_unavailable_started + HEATER_UNAVAILABLE_DELAY)
        deadlines.extend(deadline for deadline in self._heater_recovery_deadlines.values() if deadline is not None)
        if self._override_recovery_deadline is not None:
            deadlines.append(self._override_recovery_deadline)
        if self.curve_store is not None:
            deadlines.append(self._curve_cleanup_at)
        if self._learning_outage_deadline is not None:
            deadlines.append(self._learning_outage_deadline)
        cycle = self.curve_tracker.cycle
        if cycle is not None and self._learning_outage_deadline is None:
            # The curve clock uses UTC seconds; the actuator clock stays monotonic.
            wall_now = time.time()
            curve_deadlines = [
                cycle.cooling_next_tick if cycle.peak_at is not None else cycle.next_tick
            ]
            if (cycle.off_at is not None and cycle.peak_at is None
                    and not (cycle.sunrise_peak_excess or {}).get("ends_observation")):
                curve_deadlines.append(cycle.off_at + self.peak_observation_seconds)
            deadlines.extend(
                now + max(0.001, value - wall_now)
                for value in curve_deadlines if value is not None and value > wall_now
            )
        if decision.deadline is not None:
            deadlines.append(decision.deadline)
        # Schedule the hard limit while heat is confirmed, including a buffered ordinary OFF.
        # Related: final maximum-runtime override above and test_runtime.py exact-deadline regression.
        if (self.actuator.observed is True
                and maximum_on_deadline is not None and now < maximum_on_deadline):
            deadlines.append(maximum_on_deadline)
        if (self.controller.mode != "off" and decision.state == "HEATING"
                and self.actuator.observed is True):
            minimum_on_deadline = self.actuator.changed_at + self.controller.settings.minimum_on_time
            if now < minimum_on_deadline:
                deadlines.append(minimum_on_deadline)
        if (self.controller.mode != "off" and self.actuator.observed is False
                and decision.state in ("IDLE", "WAIT_MIN_OFF", "HEATING")):
            minimum_off_deadline = self._minimum_off_deadline()
            if now < minimum_off_deadline:
                deadlines.append(minimum_off_deadline)
        if deadlines:
            self._timer = self.hass.loop.call_later(max(0.001, min(deadlines) - now), self.evaluate)
        if self.departure.pending and (not self._departure_allowed()
                or self.curve_tracker._below_target_cooling is None
                or self.departure.pending["target"] != self.controller.target):
            self.departure.cancel("POLICY_OR_TARGET_CHANGED" if not self._departure_allowed()
                                  or self.departure.pending["target"] != self.controller.target else "COOLING_HOLD_ENDED",
                                  at=wall_now)
        if not self._learning_reset_in_progress:
            self._flush_natural_cooling()
            self._flush_decision_evidence(wall_now)
            self.store.schedule(self.snapshot())
        self._notify()

    def _queue_curve_results(self) -> None:
        """Persist curve results and retain peak comparisons if basic observation expired."""
        results = self.curve_tracker.take_results()
        below_target = self.curve_tracker.take_below_target_cooling()
        if self._learning_reset_pending:
            return
        comparisons = {}
        for result in results:
            # Freeze OFF evidence before a restart replaces it, even without a confirmed peak.
            # Related: curve_storage.py, frontend/panel.js.
            saved_off = self.last_off_prediction or {}
            if (result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING")
                    and result.off_at is not None and isinstance(saved_off.get("off_at"), (int, float))
                    and abs(saved_off["off_at"] - result.off_at) <= 30):
                comparisons[result.cycle_id, result.curve_type] = {
                    "off_at": saved_off["off_at"], "off_snapshot": deepcopy(saved_off),
                }
            if (result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING") and result.off_at is not None
                    and result.peak_at is not None and result.peak_temperature is not None
                    and all(check["passed"] for check in result.heating_learning_checks)
                    and not result.invalid_reason):
                self._record_peak_comparison(
                    result.peak_temperature, result.off_at, result.peak_at,
                    completed_at=result.ended_at, sunrise_saving=result.sunrise_saving,
                )
                # Capture before async writes or a later round replaces the live comparison; related: curve_storage.py.
                comparison = self.last_peak_comparison
                if (comparison and comparison.get("off_at") is not None
                        and abs(comparison["off_at"] - result.off_at) <= 30):
                    comparisons[result.cycle_id, result.curve_type] = deepcopy(comparison)
        if self.curve_store is None:
            return
        for result in results:
            task = asyncio.create_task(self._save_curve_result(result, comparisons.get((result.cycle_id, result.curve_type))))
            self._curve_tasks.add(task)
            task.add_done_callback(self._curve_tasks.discard)
        # Enqueue after the original hold so its row exists before the update; related: curve_storage.py.
        for cycle_id, observation in below_target:
            task = asyncio.create_task(self._save_below_target_cooling(cycle_id, observation))
            self._curve_tasks.add(task)
            task.add_done_callback(self._curve_tasks.discard)

    async def _save_below_target_cooling(self, cycle_id: str, observation: dict) -> None:
        try:
            await self.curve_store.save_below_target_cooling(cycle_id, observation)
        except Exception as err:
            _LOGGER.error("Below-target cooling observation could not be saved (%s)", type(err).__name__)

    # Compare against matching OFF metadata from live or restored state; related: storage.py, climate.py.
    def _record_peak_comparison(self, actual_peak: float, off_at: float | None,
                                peak_at: float | None, *, completed_at: float | None = None,
                                sunrise_saving: bool = False) -> None:
        """Pair a confirmed peak with its OFF forecast, including after a restart."""
        completed_at = time.time() if completed_at is None else completed_at
        off_prediction = self.last_off_prediction or {}
        prediction_off_at = off_prediction.get("off_at")
        matches_live = (off_at is not None and self._off_diagnostic_at is not None
                        and abs(off_at - self._off_diagnostic_at) <= 30)
        matches_saved = (off_at is not None and isinstance(prediction_off_at, (int, float))
                         and abs(off_at - prediction_off_at) <= 30)
        sunrise_saving = sunrise_saving or (matches_saved and off_prediction.get("sunrise_saving") is True)
        predictions = (dict(self._off_predictions) if matches_live else
                       dict(off_prediction.get("predictions", {})) if matches_saved else {})
        if (self.last_peak_comparison is not None and off_at is not None
                and self.last_peak_comparison.get("off_at") is not None
                and abs(self.last_peak_comparison["off_at"] - off_at) <= 30):
            return
        errors = {model: value - actual_peak for model, value in predictions.items()}
        off_confidences = off_prediction.get("confidences", {}) if matches_saved else {}
        off_counts = off_prediction.get("comparison_counts", {}) if matches_saved else {}
        comparison_confidences = {model: off_confidences.get(model) for model in predictions}
        comparison_counts = {model: off_counts.get(model, 0) for model in predictions}
        # A confirmed Peak closes the feedback loop: actual minus predicted is the correction
        # for the next comparable OFF forecast. Keep it bounded for sensor/model outliers.
        for model, error in (() if sunrise_saving else errors.items()):
            # CurveStore learns only from committed, admitted samples; related: curve_storage.py.
            if model == "curve" and (isinstance(self.curve_store, CurveStore)
                    or self._feedback_model(model, off_prediction.get("peak_forecast")) == "weighted_residual"):
                continue
            if model == "curve" and matches_saved and off_prediction.get("off_learning_source") == "long_term":
                continue
            if model == "curve" and matches_saved and off_prediction.get("peak_forecast") is not None:
                if peak_at is None:
                    continue
                feedback = (self.hybrid_feedback if self._feedback_model(model, off_prediction["peak_forecast"]) == "hybrid"
                            else self.additive_feedback)
                feedback["errors"] = (feedback["errors"]+[error])[-20:]
                if feedback is self.additive_feedback:
                    feedback["bias"] = max(-.5, min(.5, feedback["bias"]-.2*error))
                continue
            if model in self.prediction_bias:
                self.prediction_errors[model].append(error)
                self.prediction_errors[model] = self.prediction_errors[model][-20:]
                correction = actual_peak - predictions[model]
                previous_weight = 1.0 if model == "curve" else 0.8
                self.prediction_bias[model] = max(-0.5, min(
                    0.5, self.prediction_bias[model] * previous_weight + correction * 0.2
                ))
        self.last_peak_comparison = {
            "actual_peak": actual_peak, "predictions": predictions,
            "errors": errors, "confidences": comparison_confidences,
            "comparison_counts": comparison_counts,
            "off_at": off_at, "peak_at": peak_at,
            "completed_at": completed_at,
        }
        # Preserve the matching OFF decision unchanged for historical API/export and restart reads.
        # Related: storage.py _decode_peak_comparison, curve_storage.py and frontend/panel.js.
        if matches_saved:
            for key in ("advance_minutes", "decision_target", "decision_forecast",
                        "peak_forecast", "heating_start_temperature"):
                if key in off_prediction:
                    self.last_peak_comparison[key] = deepcopy(off_prediction[key])
        if sunrise_saving:
            self.last_peak_comparison["sunrise_saving"] = True
        if matches_saved and "off_control" in off_prediction:
            self.last_peak_comparison["off_control"] = dict(off_prediction["off_control"])
        if matches_saved and "diagnostic_forecast" in off_prediction:
            self.last_peak_comparison["diagnostic_forecast"] = dict(off_prediction["diagnostic_forecast"])
        if matches_saved and off_prediction.get("peak_forecast", {}).get("kind") in (WEIGHTED_VERSION, HYBRID_VERSION):
            self.last_peak_comparison["forecast_kind"] = off_prediction["peak_forecast"]["kind"]
        if matches_saved and off_prediction.get("off_model") in OFF_MODELS and "curve" in predictions:
            self.last_peak_comparison["off_model"] = off_prediction["off_model"]
            if off_prediction.get("off_learning_source") == "long_term":
                self.last_peak_comparison["off_learning_source"] = "long_term"
            if off_prediction["off_model"] == "hybrid" and "hybrid_summary_peak" in off_prediction:
                self.last_peak_comparison["hybrid_summary_peak"] = off_prediction["hybrid_summary_peak"]
        # Capture the model as it exists at confirmation, never recalculate on UI reads.
        # Keep both original estimates and their signed errors separate from control-model feedback.
        # Related: storage.py optional evidence, curve_storage.py accuracy and frontend/panel.js.
        if matches_saved:
            for key in ("primary_forecast", "runtime_forecast"):
                if valid_peak_snapshot(off_prediction.get(key)):
                    self.last_peak_comparison[key] = dict(off_prediction[key])
        # Related: curve_api.py, storage.py, climate.py and frontend/panel.js.
        if peak_at is not None and not sunrise_saving:
            from .curve_api import cooling_prediction
            self.last_cooling_prediction = cooling_prediction(self, peak_at, actual_peak, completed_at)
            if self.last_cooling_prediction:
                self._queue_operation("cooling_prediction", completed_at, self.last_cooling_prediction)
        if matches_live or matches_saved:
            self._off_predictions = {}
            self._off_peak_deadlines = {}
            self._off_diagnostic_at = None
        self.store.schedule(self.snapshot())
        self._notify()

    # Persist frozen prediction evidence alongside its measured cycle; related: curve_storage.py.
    async def _save_curve_result(self, result, comparison=None) -> None:
        try:
            if comparison is None:
                await self.curve_store.save(result)
            else:
                await self.curve_store.save(result, comparison)
            if isinstance(self.curve_store, CurveStore) and getattr(result, "curve_type", None) in (
                "WARM_HEATING", "PREDICTIVE_WARM_HEATING",
            ):
                self._restore_control_feedback()
                self.store.schedule(self.snapshot())
            self._notify()
        except Exception as err:
            self._curve_storage_failed = True
            _LOGGER.error("Curve segment could not be saved (%s)", type(err).__name__)
            self._queue_evaluate()

    # Replay admitted errors so a newly quarantined cycle cannot retain a bias contribution.
    # Related: curve_storage.py and storage.py.
    def _restore_control_feedback(self) -> None:
        self.prediction_bias["curve"] = 0.0
        self.prediction_errors["curve"] = []
        self.hybrid_feedback = {"bias": 0.0, "errors": []}
        for comparison in self.curve_store.control_feedback:
            error = comparison.get("errors", {}).get("curve")
            if type(error) not in (int, float) or not isfinite(error) or comparison.get("off_learning_source") == "long_term":
                continue
            if comparison.get("forecast_kind") == WEIGHTED_VERSION:
                continue
            if comparison.get("off_model") == "hybrid" and comparison.get("forecast_kind") == HYBRID_VERSION:
                self.hybrid_feedback["errors"] = (self.hybrid_feedback["errors"] + [error])[-20:]
            elif comparison.get("off_model") == "runtime":
                # Historical hybrid errors remain diagnostic. Related: storage.py, peak_prediction.py.
                self.prediction_errors["curve"] = (self.prediction_errors["curve"] + [error])[-20:]
                self.prediction_bias["curve"] = max(-.5, min(.5, self.prediction_bias["curve"] - .2 * error))

    async def _cleanup_curves(self) -> None:
        try:
            await self.curve_store.cleanup()
            if isinstance(self.curve_store, CurveStore):
                self._restore_control_feedback()
            self._notify()
        except Exception as err:
            self._curve_storage_failed = True
            _LOGGER.error("Curve raw cleanup failed (%s)", type(err).__name__)
            self._queue_evaluate()

    def _safe_model_prediction(self, model: str, decision: Decision, now: float) -> Decision | None:
        """Keep predictor failures outside actuator safety and timers; related: controller.py."""
        try:
            return (self._apply_curve_prediction(decision, now) if model == "curve"
                    else self._apply_learned_prediction(decision, now))
        except Exception as err:
            self.off_prediction = None
            _LOGGER.error("%s prediction unavailable (%s); using fallback", model, type(err).__name__)
            return None

    @staticmethod
    def _feedback_model(model: str, forecast: dict | None) -> str:
        if model != "curve" or forecast is None:
            return model
        if forecast.get("kind") == WEIGHTED_VERSION:
            return "weighted_residual"
        return "hybrid" if forecast.get("kind") == HYBRID_VERSION else "additive"

    def _prediction_confidence(self, model: str) -> tuple[float | None, int]:
        """Estimate validated confidence from recent confirmed Peak errors; related: storage.py."""
        feedback = {"additive": self.additive_feedback, "hybrid": self.hybrid_feedback}.get(model)
        if model == "weighted_residual" and isinstance(self.curve_store, CurveStore):
            errors = [row["errors"]["curve"] for row in self.curve_store.control_feedback
                      if row.get("forecast_kind") == WEIGHTED_VERSION and "curve" in row.get("errors", {})][-20:]
        else:
            errors = feedback["errors"] if feedback is not None else self.prediction_errors.get(model, [])
        count = len(errors)
        if not count:
            return None, 0
        mean_absolute_error = sum(abs(value) for value in errors) / count
        # Five comparisons fill the evidence window; errors around 0.5 C halve the score.
        return min(1.0, count / 5) * exp(-mean_absolute_error / 0.5), count

    @property
    def active_off_model(self) -> str | None:
        """Report the live OFF forecast's model; related: climate.py, diagnostics.py."""
        return (self.off_prediction or {}).get("off_model")


    def _read_current_temperature(self, now: float, *, learn: bool = True) -> None:
        """Sample learning on its cadence and refresh ON control from newer HA reports."""
        if now < self._next_sensor_check:
            # Use new HA reports for ON stop decisions without adding learning samples or moving timers.
            # Related: predictive_off_control.py _hybrid_peak, test_runtime.py.
            if self.actuator.observed is True and self._startup_sensor_ready:
                indoor = self.hass.states.get(self.sensor)
                reported = getattr(indoor, "last_reported", None)
                temperature = self._temperature(indoor)
                if (temperature is not None and isinstance(reported, datetime)
                        and (self.temperature_last_reported is None or reported > self.temperature_last_reported)):
                    self.temperature_last_reported = reported
                    self._sensor_samples[self.sensor] = indoor
                    self._last_valid_temperature = temperature
                    self._last_valid_temperature_at = round(time.time(), 1)
                    self.controller.report_temperature(temperature, now)
            if self.controller.temperature is not None and self.controller.last_report is not None:
                self.controller.last_report = now
                if (self._learning_outage_deadline is None
                        and (self.climate_targets is None or self.actuator.pending is None)):
                    self.observation.advance_time(now)
            return
        in_settle = self._startup_settle_until is not None and now < self._startup_settle_until
        any_missing = False
        indoor_valid_live = False
        for entity_id in dict.fromkeys((self.sensor, *self._optional_sensors, self.sunrise_weather_entity)):
            if entity_id is None:
                continue
            state = self.hass.states.get(entity_id)
            valid = state is not None and state.state not in ("unavailable", "unknown") and (
                entity_id == self.sunrise_weather_entity or self._temperature(state) is not None
            )
            if valid:
                self._sensor_misses[entity_id] = 0
                self._sensor_samples[entity_id] = state
                if entity_id == self.sensor:
                    indoor_valid_live = True
            else:
                any_missing = True
                if in_settle and entity_id == self.sensor and not self._startup_sensor_ready:
                    self._sensor_misses[entity_id] = 0
                    continue
                misses = self._sensor_misses.get(entity_id, 0) + 1
                self._sensor_misses[entity_id] = min(misses, 2)
                if misses > 1:
                    self._sensor_samples[entity_id] = None
        if in_settle and any_missing:
            self._next_sensor_check = min(now + STARTUP_RETRY_INTERVAL, self._startup_settle_until)
        else:
            self._next_sensor_check = now + BUCKET_SECONDS
        wall_now = time.time()
        was_sensor_ready = self._startup_sensor_ready
        if indoor_valid_live:
            self._startup_sensor_ready = True
            self._startup_resumed_on = False
            self._startup_persisted_temperature = None
            self._startup_persisted_temperature_at = None
        indoor_just_recovered = indoor_valid_live and not was_sensor_ready
        indoor = self._sensor_samples.get(self.sensor)
        self.temperature_last_reported = getattr(indoor, "last_reported", None)
        temperature = self._temperature(indoor)
        if indoor_valid_live and temperature is not None:
            self._last_valid_temperature = temperature
            self._last_valid_temperature_at = round(wall_now, 1)
        if in_settle and not self._startup_sensor_ready:
            # Hold fresh persisted temperature without latching sensor_fault or fabricating reports.
            fallback = None
            if (self._startup_persisted_temperature is not None
                    and self._startup_persisted_temperature_at is not None
                    and -MAX_CLOCK_SKEW_SECONDS <= wall_now - self._startup_persisted_temperature_at <= self.controller.settings.sensor_timeout):
                fallback = self._startup_persisted_temperature
            else:
                self._startup_persisted_temperature = None
                self._startup_persisted_temperature_at = None
            self.controller.temperature = fallback
            self.controller.last_report = None
            self.controller.sensor_fault = False
            if fallback is not None and fallback >= OVERHEAT_TEMPERATURE:
                self.controller.faults.add("overheat")
            return
        # Apply the same checked snapshot to control and learning; related: controller.py.
        self.controller.report_temperature(temperature, now)
        try:
            self._observe_natural_cooling(wall_now, self.actuator.observed)
        except Exception as err:
            _LOGGER.warning("Natural cooling sample unavailable (%s)", type(err).__name__)
        if self._tracker_restore_ready():
            self._resolve_pending_tracker_restore(wall_now, self.actuator.observed, temperature)
        optional_retry_only = in_settle and any_missing and was_sensor_ready and now < self._next_learning_sample
        if learn and not optional_retry_only:
            self._next_learning_sample = now + BUCKET_SECONDS
            outdoor = self._optional_temperature(self.outdoor_sensor, now)
            if self.outdoor_sensor is not None:
                # The next sample supersedes this value, including on the second miss.
                # Allow one missed interval without gaps from timer dispatch jitter.
                self._defer_learning_report(
                    self.curve_tracker.report_cooling_outdoor, wall_now, outdoor, wall_now + 2 * BUCKET_SECONDS
                )
            if temperature is None:
                self.curve_tracker.invalidate("SENSOR_UNAVAILABLE")
                self._report_learning_temperature(None, now, wall_now, outdoor)
            else:
                self._defer_learning_report(self._report_learning_temperature, temperature, now, wall_now, outdoor)
        elif learn and indoor_just_recovered:
            self._next_learning_sample = now + BUCKET_SECONDS

    # Keep existing-model start and residual wait; OFF control belongs to the curve path.
    # Related: off_response.py, curve_learning.py, tests/components/adaptive_floor_heating/test_runtime.py.
    def _apply_learned_prediction(self, decision: Decision, now: float) -> Decision:
        """Fallback for residual waiting and shared ON control. Related: predictive_off_control.py."""
        if self.controller.temperature is None or self.actuator.observed is not False:
            return decision
        if decision.state in ("IDLE", "HEATING"):
            learned_wait = self._wait_after_off(now, "existing")
            if learned_wait is not None:
                return learned_wait
        predicted = self._predictive_start(decision, now)
        if decision.state != "HEATING" or predicted.state == "PREDICTIVE_ON":
            return predicted
        residual_target = self.controller.stop_target("auto")
        # Bound residual waiting to this observed coast; related: history.py.
        off_at = self.observation.off_at
        off_temperature = self.observation.off_temperature
        peak_delay = self.thermal_model.metrics["peak_delay"]["mean"]
        estimate = self.thermal_model.metrics["residual_rise"]["mean"]
        confidence = self.thermal_model.confidence("residual_rise")
        if (off_at is not None and off_temperature is not None
                and peak_delay is not None and now < off_at + peak_delay * 60
                and estimate is not None and confidence >= 0.25
                and not self.thermal_model.off_response_profiles
                # Measured cooling cannot be undone by an average-only estimate.
                # Related: predictive_off_control.py and test_runtime.py.
                and not self._measured_off_cooling(off_temperature, self.controller.temperature)):
            # Confidence gates use; it must not shrink the physical residual rise.
            # Related: off_response.py and the delayed-response restart guard.
            predicted_peak = off_temperature + estimate
            if predicted_peak >= residual_target:
                self._note_residual_wait("existing_average", "WAITING", now, predicted_peak,
                                         off_at + peak_delay * 60, off_temperature)
                return Decision(False, "PREDICTIVE_WAIT", off_at + peak_delay * 60)
        return decision

    # Snapshot forecast inputs and command gates without overriding the thermostat.
    # Related: start_learning.py, actuator.py, departure_cooling.py, frontend/panel.js.
    def _record_start_decision(self, decision, now, target_buffered, response_buffered):
        row = deepcopy(self.start_prediction)
        target = self.controller.target
        threshold = target - self.controller.start_tolerance()
        command = row.get("command", "none")
        if decision.heating:
            if self.actuator.busy and self.actuator.desired:
                command = "pending"
            elif target_buffered or response_buffered or self.actuator.busy:
                command = "buffered"
            else:
                command = "requested"
        reason = row.get("reason")
        if command == "buffered":
            reason = "target_buffer" if target_buffered else "actuator_busy"
        elif command == "overridden":
            reason = "controller_override"
        elif decision.heating and decision.state != "PREDICTIVE_ON" and command != "pending":
            temperature = self.controller.temperature
            reason = "threshold" if temperature is not None and temperature <= threshold else "controller_start"
        elif reason is None and row.get("status") == "blocked":
            reason = "minimum_off" if now < self._minimum_off_deadline() else decision.state
        elif reason is None and row.get("status") == "waiting":
            reason = "minimum_above_threshold"
        elif reason is None and row.get("status") in ("disabled", "no_cooling"):
            reason = row["status"]
        row.update(at=time.time(), target=target, threshold=threshold, preset=self.preset,
                   enabled=self.prediction_on, temperature=self.controller.temperature,
                   decision=decision.state, command=command, reason=reason,
                   saving_status=self.morning_plan.get("status"),
                   saving_deadline=self.morning_plan.get("deadline"))
        row["saving_evidence"] = saving_evidence(self.morning_plan, self._saving_review_reason)
        if self._residual_wait_context is not None:
            row["residual_wait"] = copy_evidence(self._residual_wait_context)
        # Compare ON timing on the diagnostic copy only. Related: start_learning.py, curve_storage.py.
        if self.preset != "away" and row["enabled"] and command != "pending":
            try:
                self._observe_start_delay(row, now)
            except Exception as err:
                # Optional analysis must never prevent the scheduled actuator request. Related: actuator.py.
                _LOGGER.warning("ON delay comparison unavailable (%s)", type(err).__name__)
        if self._start_trace.observe(row):
            self._queue_operation("on_decision", row["at"], row)

    # Keep candidate inputs local to the recorded decision. Related: start_learning.py, curve_storage.py.
    def _observe_start_delay(self, row, now):
        off_at = self.curve_tracker.last_off_at
        elapsed = (row["at"] - off_at) / 60 if off_at is not None and off_at <= row["at"] else None
        outdoor = self._optional_temperature(self.outdoor_sensor, now)
        slope = self.observation.temperature_slope
        context = delay_context(row["target"], row["temperature"], row["threshold"], outdoor, slope, elapsed)
        row.update(off_minutes=elapsed, temperature_slope=slope, outdoor_temperature=outdoor)
        records = getattr(self.curve_store, "start_records", ())
        baseline = row.get("response_delay_minutes")
        if baseline is None and (len(records) >= 3 or isinstance(self.curve_store, CurveStore)):
            baseline, _ = start_delay(self.curve_store, row["at"])
        row["delay_estimate"] = compare_delay(records, row["at"], context, baseline)
        # Compare only within the current OFF period. Related: start_minimum.py, curve_tracker.py.
        if (context is None or self._curve_storage_failed or self.controller.sensor_fault
                or self._sensor_misses.get(self.sensor, 0) or row["temperature"] >= row["target"]):
            return
        tracker = self.curve_tracker
        below = tracker._below_target_cooling
        cycle = tracker.cycle
        peak_at = below_at = None
        if cycle is None:
            if (below and not self.sunrise_saving_active
                    and abs(below.lower_temperature - row["threshold"]) < 1e-5):
                below_at = below.started_at
            comparison = self.last_peak_comparison or {}
            recorded = comparison.get("off_at")
            if off_at is not None and recorded is not None and abs(off_at - recorded) <= 2:
                peak_at = comparison.get("peak_at")
        elif not cycle.invalid_reason and cycle.heating_saved:
            off_at, peak_at = cycle.off_at, cycle.peak_at
        if off_at is None or peak_at is None or peak_at < off_at:
            peak_at = None
        estimate = minimum_forecast(row, self.curve_store, self.observation.history.samples,
                                    now, self.actuator.changed_at, below_at, peak_at)
        if estimate:
            row["minimum_estimate"] = estimate
        # Attach feedback only to the copied diagnostic row. Related: start_feedback.py, start_learning.py.
        if feedback := shadow_feedback(row, records):
            row["feedback"] = feedback

    # Publish the actual ON evidence without changing the decision; related: curve_learning.py, climate.py, frontend/panel.js.
    def _predictive_start(self, decision: Decision, now: float) -> Decision:
        """Use continuous cooling evidence over the full response delay; related: climate.py, switch.py."""
        threshold = self.controller.target - self.controller.start_tolerance()
        info = {"status": "insufficient_data", "predicted_minimum": None, "threshold": threshold}
        self.start_prediction = info
        if not self.prediction_on:
            info["status"] = "disabled"
            return decision
        # Basic threshold starts own their classification; predictive ON only advances an idle start.
        # Related: controller.py decide(), actuator.py command attribution and climate.py presets.
        if decision.state != "IDLE" or now < self._minimum_off_deadline():
            info["status"] = "blocked"
            return decision
        if self.curve_store is None or self._curve_storage_failed:
            info["reason"] = "learning_unavailable"
            return decision
        # Share the sample threshold with the ready sensor. Related: binary_sensor.py.
        model = self.curve_store.model
        count = self.predictive_activation_sample_count
        info.update(sample_count=count, required_runtime_samples=MIN_PREDICTIVE_ACTIVATION_SAMPLES)
        if count < MIN_PREDICTIVE_ACTIVATION_SAMPLES:
            info["reason"] = "insufficient_regular_samples"
            return decision
        if self.controller.temperature is None:
            info["reason"] = "temperature_unavailable"
            return decision
        # Start prediction only below the target; related: controller.py, docs/operation.md.
        if self.controller.temperature >= self.controller.target:
            info.update(status="blocked", reason="target_not_reached")
            return decision
        if self.controller.temperature <= threshold:
            info["status"] = "blocked"
            return decision
        # Use a matching confirmed Peak only for the cooling curve; related: history.py, curve_learning.py.
        cycle = self.curve_tracker.cycle
        off_at = peak_at = None
        if cycle is not None:
            if not cycle.invalid_reason:
                off_at, peak_at = cycle.off_at, cycle.peak_at
        else:
            off_at = self.curve_tracker.last_off_at
            comparison = self.last_peak_comparison or {}
            recorded_off = comparison.get("off_at")
            if off_at is not None and recorded_off is not None and abs(off_at - recorded_off) <= 2:
                peak_at = comparison.get("peak_at")
        wall_now = time.time()
        # Keep ON timing separate from OFF response models. Related: start_learning.py.
        delay, info["delay_source"] = start_delay(self.curve_store, wall_now)
        if delay is None:
            info["reason"] = "response_delay_missing"
            return decision
        # Use the lowest point of one fully covered curve; related: curve_learning.py, frontend/panel.js.
        outdoor = self._optional_temperature(self.outdoor_sensor, now)
        outdoor_group = model.outdoor_bucket(outdoor)
        info.update(response_delay_minutes=delay, outdoor_group=outdoor_group, outdoor_temperature=outdoor)
        curve_weights = []
        prediction = None
        source = "global"
        # Use the target crossing only within the matching hold. Related: curve_tracker.py.
        below = self.curve_tracker._below_target_cooling
        if (below is not None and cycle is None and abs(below.lower_temperature - threshold) < 1e-5
                and self.preset != "away" and not self.sunrise_saving_active):
            elapsed = (wall_now - below.started_at) / 60
            measured = below_prediction(getattr(self.curve_store, "below_bins", {}), elapsed, delay, outdoor)
            if measured:
                info.update(measured, elapsed_minutes=elapsed)
                source = measured["cooling_source"]
                prediction = measured["cooling_delta"], ("below_target",)
            else:
                info["below_fallback"] = "incomplete_coverage"
        if prediction is None and off_at is not None and peak_at is not None and off_at <= peak_at <= wall_now:
            elapsed = (wall_now - peak_at) / 60
            # Use actual weather when available. A legacy group is safe only if all of it fits ±5 C.
            # Related: curve_storage.py, start_learning.py.
            bins = getattr(self.curve_store, "peak_bins", {})
            legacy_group = model.legacy_cooling_group(outdoor, bins)
            if legacy_group is not None:
                prediction = model.predict_cooling(
                    elapsed, delay, outdoor_group=legacy_group, lowest=True, curve_weights=curve_weights)
                if prediction is not None:
                    source = "outdoor"
            if prediction is None:
                prediction = model.predict_cooling(elapsed, delay, lowest=True, curve_weights=curve_weights)
                if prediction is not None and bins and outdoor is not None:
                    measured = below_prediction(bins, elapsed, delay, outdoor, peak_delta=prediction[0])
                    if measured and measured["cooling_source"] == "outdoor":
                        info.update(measured)
                        source = "outdoor"
                        prediction = measured["cooling_delta"], prediction[1]
        if prediction is None:
            # Fall back to the recent measured slope without inventing a Peak; related: history.py, panel.js.
            slope = self.observation.temperature_slope
            if slope is None or not isfinite(slope):
                info["reason"] = "slope_unavailable"
                return decision
            delta, layers, source = min(0.0, slope * delay / 60), (), "slope"
            curve_weights = []
            info.update(temperature_slope=slope, cooling_basis="slope")
        else:
            delta, layers = prediction
            info.setdefault("cooling_basis", "peak")
        minimum = self.controller.temperature + delta
        start = delta < 0 and minimum <= threshold
        info.pop("reason", None)
        info.update(predicted_minimum=minimum, cooling_delta=delta, cooling_source=source,
                    cooling_layers=list(layers), curve_weights=curve_weights,
                    status="no_cooling" if delta >= 0 else "start" if start else "waiting")
        # Only shorten the predictive horizon. Never suppress a thermostat request.
        # Related: departure_cooling.py, controller.py, frontend/panel.js.
        if (start and self.morning_plan.get("status") == "ready" and self._departure_allowed()
                and not self._sensor_misses.get(self.sensor, 0)
                and self.actuator.pending is None and self._learning_outage_deadline is None):
            plan = self.morning_plan
            evidence = safe_until(getattr(self.curve_store, "below_bins", {}), below, wall_now,
                                  plan["deadline"], self.controller.temperature, self.controller.target,
                                  threshold, delay, self.observation.temperature_slope, outdoor)
            if evidence:
                plan.update(status="deferred", **evidence)
                info.update(status="waiting", reason="morning_saving")
                return decision
            plan["status"] = "normal_start"
        return Decision(True, "PREDICTIVE_ON") if start else decision

    def prediction_readiness(self, key: str) -> tuple[bool, dict]:
        """Report learned support independently of live control gates; related: binary_sensor.py."""
        attributes = {"available_models": []}
        # Expose independent diagnostic blockers without changing readiness or control.
        # Related: binary_sensor.py, predictive_off_control.py, start_learning.py.
        problems = []
        if self._learning_reset_pending:
            problems.append("learning_reset_pending")
        if self.curve_store is None:
            problems.append("learning_store_missing")
        if self._curve_storage_failed:
            problems.append("learning_storage_failed")
        attributes.update(learning_problems=problems, sensor_fault=bool(self.controller.sensor_fault),
                          controller_faults=sorted(self.controller.faults), mode=self.controller.mode)
        if key == "sunrise_saving_ready":
            attributes.update(enabled=self.sunrise_enabled, active=self.sunrise_saving_active,
                              daylight_window=self._saving_daylight(time.time()) if self.sunrise_enabled else None,
                              sunrise_sample_count=0, sunrise_model_ready=False,
                              prediction_source=((self.runtime_off_plan or {}).get("runtime_shutdown_limits") or {}).get("prediction_source"))
            attributes["application_blockers"] = [name for name, blocked in (
                ("disabled", not self.sunrise_enabled),
                ("not_auto", self.controller.mode != "auto"),
                ("outside_daylight_window", self.sunrise_enabled and not attributes["daylight_window"]),
            ) if blocked]
        if key == "predictive_on_ready":
            attributes.update(sample_count=0, required_runtime_samples=MIN_PREDICTIVE_ACTIVATION_SAMPLES)
        if self._learning_reset_pending or self.curve_store is None or self._curve_storage_failed:
            attributes["reason"] = "learning_unavailable"
            return False, attributes

        now = time.time()
        model = self.curve_store.model
        if key == "predictive_on_ready":
            attributes["sample_count"] = len(model.runtime_samples)
            if len(model.runtime_samples) < MIN_PREDICTIVE_ACTIVATION_SAMPLES:
                attributes["reason"] = "insufficient_regular_samples"
                attributes["learning_problems"].append("insufficient_regular_samples")
                return False, attributes
            delay, attributes["delay_source"] = start_delay(self.curve_store, now)
            # Apply the control path's outdoor eligibility to readiness. Related: curve_learning.py.
            outdoor = self._optional_temperature(self.outdoor_sensor, self.hass.loop.time())
            group = model.legacy_cooling_group(outdoor, getattr(self.curve_store, "peak_bins", {}))
            models = model.cooling_ready_models(delay, now, legacy_group=group) if delay is not None else []
            bins = getattr(self.curve_store, "below_bins", {})
            if delay is not None and (self.start_prediction.get("cooling_basis") == "below_target"
                                      or below_prediction(bins, 0, delay, None)):
                models.append("below_target")
            if (delay is not None and self.start_prediction.get("cooling_source") == "outdoor"
                    and "outdoor_cooling" not in models):
                models.append("outdoor_cooling")
            # Report current evidence separately from learned coverage. Related: binary_sensor.py.
            slope = self.observation.temperature_slope
            attributes.update(slope_available=slope is not None and isfinite(slope),
                              active_source=self.start_prediction.get("cooling_source"),
                              active_basis=self.start_prediction.get("cooling_basis"),
                              decision_status=self.start_prediction.get("status"))
            if delay is not None and attributes["slope_available"]:
                models.append("temperature_slope")
            attributes["response_delay_minutes"] = delay
            reason = "response_delay_missing" if delay is None else "cooling_coverage_missing"
        else:
            # Saving can bootstrap from regular forecasts until its own runtime model is ready.
            # Related: _off_runtime_limits() and binary_sensor.py.
            models = model.off_ready_models(now)
            confidence, comparisons = self._prediction_confidence("curve")
            attributes.update(
                sample_count=len(model.runtime_samples),
                required_runtime_samples=MIN_RUNTIME_SAMPLES,
                confidence=confidence, comparison_count=comparisons,
            )
            if key == "sunrise_saving_ready":
                attributes["required_runtime_samples"] = MIN_PREDICTIVE_ACTIVATION_SAMPLES
                sunrise = getattr(self.curve_store, "sunrise_runtime_model", None)
                sunrise_models = sunrise.off_ready_models(now) if sunrise is not None else []
                attributes["sunrise_sample_count"] = len(sunrise.runtime_samples) if sunrise is not None else 0
                attributes["sunrise_model_ready"] = "runtime" in sunrise_models
                attributes["regular_model_ready"] = bool(models)
                if "runtime" in sunrise_models:
                    models = ["sunrise_runtime", *models]
                if not self._sunrise_ready(now):
                    attributes.update(available_models=models, reason=(
                        "insufficient_regular_samples"
                        if len(model.runtime_samples) < MIN_PREDICTIVE_ACTIVATION_SAMPLES
                        else "off_model_support_missing"
                    ))
                    attributes["learning_problems"].append(attributes["reason"])
                    return False, attributes
            reason = "off_model_support_missing"
        attributes.update(available_models=models, reason=None if models else reason)
        if not models:
            attributes["learning_problems"].append(reason)
        return bool(models), attributes

    # Keep committed grants independent of live simulation availability and startup timing.
    # Related: storage.py _decode_morning_limit and test_restart_resume.py.
    def _apply_morning_limit(self, decision, now, cycle):
        if self._morning_limit is None:
            return decision
        key, until = self._morning_limit
        if (self.controller.mode != "auto" or self.actuator.observed is False
                or key[1] != self.actuator.changed_at
                or key[2] != self.controller.target):
            self._morning_limit = None
            return decision
        if self.actuator.observed is not True or not decision.heating:
            return decision
        if now >= until:
            return Decision(False, "PREDICTIVE_OFF")
        return replace(decision, deadline=min(until, decision.deadline) if decision.deadline is not None else until)

    # Round toward the earlier instant so serialization cannot add grant time on repeated restarts.
    # Related: storage.py absolute morning_limit validation and _restore_operating_state.
    def _morning_limit_snapshot(self):
        if self._morning_limit is None:
            return None
        key, until = self._morning_limit
        self._mono_to_wall(until)
        return dict(cycle_id=key[0], started_at=self._mono_to_wall(key[1]), target=key[2],
                    lower=key[3], upper=key[4], departure_at=key[5],
                    until=floor((until + self._wall_clock_offset) * 10) / 10)

    def _operating_state_snapshot(self) -> dict:
        """Export wall-clock operating timers and planned stop; related: storage.py."""
        mono_now = self.hass.loop.time()
        # A second restart before entity reconciliation must retain the first restart's absolute state.
        # Related: _restore_operating_state pending ON handling and storage.py validated timers.
        if (self._pending_operating_state is not None and self.controller.mode == "auto"
                and self._pending_operating_state.get("actuator_observed") is True):
            return deepcopy(self._pending_operating_state)
        min_off = self._minimum_off_until
        if self._reload_off_until > mono_now:
            min_off = max(min_off or 0.0, self._reload_off_until)
        if min_off is not None and min_off <= mono_now:
            min_off = None
        stop = self._predictive_stop
        return {
            "minimum_off_until": self._mono_to_wall(min_off),
            "actuator_changed_at": (self._mono_to_wall(self.actuator.changed_at)
                                    if self.actuator.observed is not None else None),
            "actuator_observed": self.actuator.observed,
            "confirmed_on_since": self._mono_to_wall(self._confirmed_on_since),
            "maximum_on_deadline": self._mono_to_wall(self._maximum_on_deadline),
            "runtime_limit_stop_pending": self._runtime_limit_stop_pending,
            "reprice_extension_spent": self._reprice_extension_spent,
            "runtime_off_started_at": self._mono_to_wall(self._runtime_off_started_at),
            "runtime_off_planned_at": self._mono_to_wall(self._runtime_off_planned_at),
            "runtime_off_plan": deepcopy(self.runtime_off_plan) if self.runtime_off_plan else None,
            "morning_limit": self._morning_limit_snapshot(),
            "extension_history": self._extension_history.snapshot(),
            "plan_changes": copy_evidence(self._pending_plan_changes[-32:]),
            "plan_change_dropped": self._plan_change_dropped,
            "off_transition_pending": self._off_transition_pending,
            "held_on": self._heater_held_on,
            "predictive_stop": ({
                "cycle_id": stop.cycle_id, "target": stop.target,
                "forecast": deepcopy(stop.forecast), "sunrise_saving": stop.sunrise_saving,
                "sunrise_response_minutes": stop.sunrise_response_minutes,
            } if stop is not None else None),
            "sunrise_coast": self._sunrise_coast,
        }

    def snapshot(self) -> dict:
        return {
            "schema_version": 1, "target": self.controller.target,
            "mode": self.controller.mode, "faults": sorted(self.controller.faults),
            "auto_external_override": self.controller.auto_external_override,
            "external_override_recovery": (
                {"mode": self._external_override_resume_mode,
                 "deadline": self._mono_to_wall(self._override_recovery_deadline)}
                if self._external_override_resume_mode in ("heat", "auto")
                and self._override_recovery_deadline is not None else None
            ),
            "preset": self.preset,
            "prediction_on": self.prediction_on,
            "prediction_mode": self.prediction_mode,
            "sunrise_enabled": self.sunrise_enabled,
            "departure_time": self.departure_time.isoformat(),
            "departure_history": list(self.departure.history),
            "departure_state": self.departure.snapshot(),
            "natural_cooling": self.natural_cooling.snapshot(),
            "automatic_saving": self.automatic_saving,
            "last_peak_comparison": self.last_peak_comparison,
            "last_cooling_prediction": self.last_cooling_prediction,
            "prediction_bias": dict(self.prediction_bias),
            "additive_feedback": {"bias": self.additive_feedback["bias"], "errors": list(self.additive_feedback["errors"])},
            "hybrid_feedback": {"bias": self.hybrid_feedback["bias"], "errors": list(self.hybrid_feedback["errors"])},
            "prediction_errors": {model: list(values) for model, values in self.prediction_errors.items()},
            "last_off_prediction": self.last_off_prediction,
            "last_temperature": self._last_valid_temperature,
            "last_temperature_at": self._last_valid_temperature_at,
            "operating_state": self._operating_state_snapshot(),
            "learning_reset_pending": self._learning_reset_pending,
            "preset_temperature": (
                self.controller.settings.home_temperature if self.preset == "home"
                else self.controller.settings.away_temperature
            ),
        }

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    # Serialize a per-entry learning reset with lifecycle persistence; related: button.py, storage.py, curve_storage.py.
    @property
    def can_reset_learning(self) -> bool:
        return (self.started and not self._closed and not self.controller.stopping
                and not self._learning_reset_in_progress and self.actuator.observed is False
                and self.actuator.pending is None and not self.actuator.busy
                and (self.climate_targets is None or self._climate_confirmed(False)))

    async def async_reset_learning(self) -> None:
        if self._learning_reset_in_progress:
            raise ValueError("A learning reset is already running")
        async with self._learning_reset_lock:
            if not self.can_reset_learning:
                raise ValueError("Wait for confirmed heater OFF and for pending commands to finish")
            if self._curve_storage_failed and self.curve_store is None:
                raise OSError("Curve storage is unavailable")
            self._learning_reset_in_progress = True
            self._learning_reset_pending = True
            self._notify()
            try:
                await self.store.save_reset_state(self.snapshot())
                await self._finish_learning_reset()
                _LOGGER.info("%s learning reset completed", self.heater)
            except Exception as err:
                _LOGGER.error("%s learning reset could not complete (%s)", self.heater, type(err).__name__)
                raise
            finally:
                self._learning_reset_in_progress = False
                self.evaluate()

    async def _finish_learning_reset(self) -> None:
        """Resume idempotently after an interrupted reset; related: storage.py."""
        self.departure = DepartureObserver()
        self.natural_cooling = NaturalCooling()
        self._departure_event_sequence = 0
        if self._curve_storage_failed and self.curve_store is None:
            raise OSError("Curve storage is unavailable")
        if self._curve_tasks:
            await asyncio.gather(*tuple(self._curve_tasks), return_exceptions=True)
        if self.curve_store is not None:
            await self.curve_store.reset()
        await self.learning_store.remove()

        self.thermal_model = ThermalLearningModel()
        self._learning_outage_deadline = None
        self._learning_outage_reports.clear()
        self.observation = ThermalObservation(max_report_gap=self.controller.settings.sensor_timeout,
                                              max_peak_wait_seconds=self.peak_observation_seconds)
        self.observation.seed_heater(self.actuator.observed)
        self.curve_tracker = CurveTracker(
            self.peak_observation_seconds, minimum_heating_seconds=self.controller.settings.minimum_on_time,
        )
        self.curve_tracker.preset = self.preset
        self.curve_tracker.seed(self.actuator.observed, self.controller.temperature, time.time())
        self._curve_storage_failed = False
        self.curve_fallback_reason = None
        self.prediction_bias = {"curve": 0.0, "existing": 0.0}
        self.prediction_errors = {"curve": [], "existing": []}
        self.additive_feedback = {"bias": 0.0, "errors": []}
        self.hybrid_feedback = {"bias": 0.0, "errors": []}
        self.last_peak_comparison = self.last_cooling_prediction = self.last_off_prediction = None
        self._extension_history = ExtensionHistory()
        self._extension_review_context = None
        self._pending_plan_changes = []
        self._plan_change_dropped = 0
        self._residual_wait_context = None
        self._saving_wait = self._saving_start = None
        self._off_predictions.clear()
        self._off_peak_deadlines.clear()
        self._off_prediction_confidences.clear()
        self._off_diagnostic_at = self._off_peak_forecast = None
        self._predictive_stop = None
        self._start_request = None
        self._start_trace = StartTrace()
        self._sunrise_coast = False
        self._pending_tracker_restore = None
        self._pending_operating_state = None
        self.off_prediction = None
        self._clear_runtime_off_schedule()
        self.heating_prediction_info = {"model": None}

        await self.store.save_reset_state({**self.snapshot(), "learning_reset_pending": False})
        self._learning_reset_pending = False

    # Debounce Climate target changes without buffering automatic evaluations; related: actuator.py.
    def _buffer_climate_target(self) -> None:
        if self.climate_targets is None:
            return
        if self._climate_target_timer is not None:
            self._climate_target_timer.cancel()
        self._climate_target_timer = self.hass.loop.call_later(3.0, self._climate_target_ready)

    def _climate_target_ready(self) -> None:
        self._climate_target_timer = None
        self.evaluate()

    # Replan using the original confirmed ON observation; related: curve_learning.py, history.py.
    def _clear_pending_runtime_off_schedule(self) -> None:
        """Discard a stale restored target plan; related: storage.py, test_restart_resume.py."""
        if self._pending_operating_state is not None:
            self._note_plan_change(self._pending_operating_state.get("runtime_off_plan"), None,
                                   "PENDING_RESERVATION_CLEARED")
            for key in ("runtime_off_plan", "runtime_off_started_at", "runtime_off_planned_at"):
                self._pending_operating_state.pop(key, None)

    def set_target(self, value: float) -> None:
        previous = self.controller.target
        self.controller.set_target(value)
        if self.controller.target != previous:
            self._buffer_climate_target()
            self._clear_pending_runtime_off_schedule()
            # A changed threshold invalidates the measured hold; related: curve_learning.py.
            if self.actuator.observed is not False:
                self.curve_tracker.invalidate_hold("MANUAL_TARGET_CHANGE")
                # Unknown heater state cannot establish a continuous measured run.
                if self.actuator.observed is not True:
                    self.curve_tracker.invalidate("MANUAL_TARGET_CHANGE")
                    self.observation.invalidate_cycle(self.actuator.observed)
                self._off_predictions = {}
            self._clear_runtime_off_schedule(reason="TARGET_CHANGED")
        self.evaluate()

    # Preserve learning and plans when a mode request fails; related: controller.py, curve_learning.py.
    def set_mode(self, mode: str) -> None:
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        previous_mode = self.controller.mode
        self._read_current_temperature(self.hass.loop.time())
        confirmed_heater = self.actuator.observed
        if self.climate_targets is not None and self.actuator.busy and self.controller.faults:
            confirmed_heater = None
        had_actuation_fault = "actuation_fault" in self.controller.faults
        self.controller.set_mode(mode, self.hass.loop.time(), confirmed_heater, self.actuator.changed_at)
        if had_actuation_fault and "actuation_fault" not in self.controller.faults:
            # Resuming a mode clears the fault; keep OFF retries armed; related: actuator.py.
            self.actuator.clear_off_exhausted()
        if self._override_recovery_deadline is not None or self._external_override_resume_mode is not None:
            # An explicit mode choice replaces any pending automatic return; related: _latch_external_override.
            self._clear_external_override_recovery(dismiss=True)
        if mode != previous_mode:
            # Preserve confirmed OFF forecasts until peak comparison. Related: test_runtime.py, issue #87.
            if self.actuator.observed is not False:
                self.curve_tracker.invalidate("MANUAL_MODE_CHANGE")
                self._off_predictions = {}
            self._clear_runtime_off_schedule(reason="MODE_CHANGED")
        if mode != previous_mode:
            self._recovery_overrides.clear()
        if self._startup_sensor_ready and self._startup_heater_ready:
            self._startup_settle_until = None
        if mode == "off":
            if self._climate_target_timer is not None:
                self._climate_target_timer.cancel()
                self._climate_target_timer = None
            self._startup_resumed_on = False
            self._startup_forced_off = False
            self._off_transition_pending = (
                self._off_transition_pending or self.actuator.observed is True
                or (self.actuator.busy and self.actuator.desired)
            )
            self.actuator.request(False, retry=True)
        elif (((mode == "auto" and previous_mode != "auto") or previous_mode == "off")
                and self.actuator.observed is not False):
            self._startup_resumed_on = False
            self._startup_forced_off = False
            self.controller.startup_off_seen = False
            self.observation.invalidate_cycle(self.actuator.observed)
            self.actuator.request(False, retry=True)
        if mode != "off":
            # Explicit control resumption ends cancellation-only OFF protection.
            self._off_transition_pending = False
        _LOGGER.info("%s requested HVAC mode: %s", self.heater, mode)
        self.evaluate()

    def set_preset(self, preset: str) -> None:
        """Select HOME/AWAY target using configured preset temperatures."""
        if preset not in ("home", "away"):
            raise ValueError("Preset must be home or away")
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        if preset != self.preset:
            # Keep the confirmed OFF interval and its forecasts until the actual heater transition.
            # Related: history.py observation state, curve_learning.py cooling eligibility.
            observed = self.actuator.observed
            self.curve_tracker.set_preset(preset, time.time())
            if observed is not False:
                self.observation.invalidate_cycle(observed)
                if self.curve_tracker.heater is False:
                    self.curve_tracker.invalidate("MANUAL_PRESET_CHANGE")
        previous_target = self.controller.target
        previous_band = self.controller.start_tolerance(), self.controller.stop_tolerance()
        self.preset = preset
        self.controller.set_target(
            self.controller.settings.home_temperature if preset == "home"
            else self.controller.settings.away_temperature
        )
        if (self.controller.target != previous_target
                or previous_band != (self.controller.start_tolerance(), self.controller.stop_tolerance())):
            self._buffer_climate_target()
            self._clear_pending_runtime_off_schedule()
            # Recalculate the reservation for the new preset target; related: _runtime_cutoff_decision.
            if self.actuator.observed is not False:
                self.curve_tracker.invalidate_hold("MANUAL_TARGET_CHANGE")
            self._clear_runtime_off_schedule(reason="PRESET_CHANGED")
        self.evaluate()

    def set_prediction_on(self, enabled: bool) -> None:
        """Enable or disable predictive ON independently of prediction_mode; related: switch.py, storage.py."""
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        previous = self.controller.start_tolerance()
        self.prediction_on = bool(enabled)
        self.controller.prediction_on = self.prediction_on
        if self.controller.start_tolerance() != previous and self.actuator.observed is not False:
            self.curve_tracker.invalidate_hold("MANUAL_TARGET_CHANGE")
        self.evaluate()

    def set_prediction_mode(self, mode: str) -> None:
        """Apply a selected predictive start strength; related: select.py, storage.py."""
        if mode not in PREDICTION_MODES:
            raise ValueError("Prediction mode must be eco, balanced or comfort")
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        previous = self.controller.start_tolerance()
        self.prediction_mode = mode
        self.controller.prediction_mode = mode
        if self.controller.start_tolerance() != previous and self.actuator.observed is not False:
            self.curve_tracker.invalidate_hold("MANUAL_TARGET_CHANGE")
        self.evaluate()

    def set_peak_observation_hours(self, hours: int) -> None:
        """Update the peak observation horizon without discarding the active cycle."""
        if (isinstance(hours, bool) or not isinstance(hours, int)
                or not MIN_PEAK_OBSERVATION_HOURS <= hours <= MAX_PEAK_OBSERVATION_HOURS):
            raise ValueError("Peak observation must be between 1 and 12 hours")
        if self.controller.stopping:
            raise ValueError("The integration is stopping; retry after reload")
        if self.controller.settings.peak_observation_hours == hours:
            return
        self.controller.settings = replace(
            self.controller.settings, peak_observation_hours=hours
        )
        self.peak_observation_seconds = hours * 3600
        cycle = self.curve_tracker.cycle
        self.observation.max_peak_wait_seconds = (
            float("inf") if cycle and (cycle.sunrise_peak_excess or {}).get("ends_observation")
            else self.peak_observation_seconds
        )
        self.curve_tracker.max_peak_wait_seconds = self.peak_observation_seconds
        if self.curve_store is not None:
            self.curve_store.max_peak_wait_minutes = hours * 60
            self.curve_store.model.max_peak_wait_minutes = hours * 60
            self.curve_store.sunrise_runtime_model.max_peak_wait_minutes = hours * 60
        self.evaluate()
        self._notify()

    # Leave a running floor heating alone on unload; related: __init__.py, storage.py.
    @property
    def keeps_heater_running_on_detach(self) -> bool:
        """Return whether an unload may leave this confirmed heat run to the next owner."""
        return (self.started and not self._closed
                and self.actuator.observed is True and self.actuator.desired is True
                and self.controller.mode in ("heat", "auto")
                and not self.controller.faults and not self.controller.sensor_fault)

    async def async_stop_for_reload(self) -> bool:
        """Hand the heater to the next owner instead of forcing OFF a running cycle."""
        if not self.started or self._closed:
            return True
        if self.keeps_heater_running_on_detach:
            await self._detach()
            return True
        already_off = self.actuator.observed is False and self.actuator.pending is not True
        if not await self.async_stop():
            return False
        reload_off = self.hass.data.setdefault(DOMAIN, {}).setdefault("reload_off", {})
        for heater in self.heaters:
            if already_off:
                reload_off.setdefault(heater, None)
            else:
                reload_off[heater] = (self.actuator.changed_at, self._minimum_off_deadline())
        return True

    async def _detach(self) -> None:
        """Persist resumable state and drop listeners while the heater keeps its command."""
        _LOGGER.info(
            "%s stays ON across unload or restart; the next runtime resumes the running cycle",
            self.heater,
        )
        self._heater_held_on = True
        self._queue_curve_results()
        await self._persist(save_tracker=True)
        await self._close()

    async def async_stop(self) -> bool:
        """Keep fault monitoring alive if a normal unload cannot confirm OFF."""
        if not self.started or self._closed:
            return True
        self.controller.stopping = True
        self._startup_resumed_on = False
        self._startup_forced_off = False
        self.actuator.request(False, retry=True)
        self.evaluate()
        stopped = await self.actuator.wait()
        if not stopped:
            self.controller.stopping = False
            self.evaluate()
            return False
        self._queue_curve_results()
        await self._persist(save_tracker=True)
        # State events may arrive while storage awaits disk I/O. Do not detach
        # monitoring if a new ON or pending OFF appeared during that await.
        if (self.actuator.observed is not False or self.actuator.busy
                or (self.climate_targets is not None and not self._climate_confirmed(False))):
            self.controller.stopping = False
            self.evaluate()
            return False
        await self._close()
        return True

    async def _persist(self, *, save_tracker: bool = False) -> None:
        """Flush intent, operating timers, learned model, and active curve cycle."""
        async with self._learning_reset_lock:
            stores = [(self.store, self.snapshot(), "thermostat")]
            if not self._learning_reset_pending:
                stores.append((self.learning_store, self.thermal_model.snapshot(), "thermal model"))
            for store, data, label in stores:
                try:
                    await store.save(data)
                except Exception as err:
                    _LOGGER.error("Could not persist %s (%s)", label, type(err).__name__)
            if self._curve_tasks:
                await asyncio.gather(*tuple(self._curve_tasks), return_exceptions=True)
            if (save_tracker and isinstance(self.curve_store, CurveStore)
                    and not self._learning_reset_pending):
                try:
                    if self._pending_tracker_restore is not None:
                        orig_saved_at, orig_payload, _ = self._pending_tracker_restore
                        await self.curve_store.save_pending_tracker(orig_saved_at, orig_payload)
                    else:
                        wall_now = time.time()
                        await self.curve_store.save_pending_tracker(
                            wall_now, self.curve_tracker.dump_state(wall_now),
                        )
                except Exception as err:
                    _LOGGER.warning("Pending curve cycle could not be saved (%s)", type(err).__name__)

    async def _close(self) -> None:
        self._closed = True
        self.started = False
        for handle in (self._timer, self._queued, self._climate_target_timer):
            if handle is not None:
                handle.cancel()
        self._timer = self._queued = None
        self._climate_target_timer = None
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        unsub, self._stop_unsub = self._stop_unsub, None
        if unsub is not None:
            unsub()
        await self.actuator.close()

    # Bound the final storage flush independently; related: actuator.py, test_runtime.py.
    async def _shutdown(self, event) -> None:
        """Keep a running heater through HA stop and persist resumable state."""
        # This one-shot listener is consumed here; dropping the handle prevents a second removal.
        self._stop_unsub = None
        if self.keeps_heater_running_on_detach:
            try:
                async with asyncio.timeout(15):
                    await self._detach()
            except TimeoutError:
                _LOGGER.error("HA shutdown ended before the running cycle was saved")
                await self._close()
            return
        try:
            async with asyncio.timeout(15):
                await self.async_stop()
        except TimeoutError:
            _LOGGER.error("HA shutdown ended before heater OFF was confirmed")
        finally:
            try:
                if not self._closed:
                    self._queue_curve_results()
                    try:
                        async with asyncio.timeout(5):
                            await self._persist(save_tracker=True)
                    except TimeoutError:
                        _LOGGER.error("HA shutdown ended before final state was persisted")
            finally:
                await self._close()
