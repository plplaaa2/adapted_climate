"""HA boundary lifecycle tests with virtual switches; related: runtime.py, climate.py."""

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import IntFlag, StrEnum
import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

from custom_components.adaptive_floor_heating.const import DOMAIN
from custom_components.adaptive_floor_heating.controller import Settings
from custom_components.adaptive_floor_heating.runtime import HeatingRuntime


class FakeBus:
    def __init__(self):
        self.listeners = []

    def async_listen(self, event_type, listener, event_filter=None):
        item = (event_type, listener, event_filter)
        self.listeners.append(item)
        def remove():
            if item in self.listeners:
                self.listeners.remove(item)
        return remove

    def async_listen_once(self, event_type, listener):
        return self.async_listen(event_type, listener)

    def fire(self, event_type, data):
        for kind, listener, filter_ in tuple(self.listeners):
            if kind == event_type and (filter_ is None or filter_(data)):
                listener(SimpleNamespace(data=data))


class FakeStore:
    def __init__(self, hass, version, key, **kwargs):
        self.hass, self.key = hass, key

    async def async_load(self):
        return self.hass.saved.get(self.key)

    def async_delay_save(self, producer, delay):
        self.hass.saved[self.key] = producer()

    async def async_save(self, data):
        self.hass.saved[self.key] = data

    async def async_remove(self):
        self.hass.saved.pop(self.key, None)


class FakeClimateEntity:
    async def async_added_to_hass(self):
        self.remove_callbacks = []

    async def async_will_remove_from_hass(self):
        for callback in self.remove_callbacks:
            callback()

    def async_on_remove(self, callback):
        self.remove_callbacks.append(callback)

    def async_write_ha_state(self):
        self.writes = getattr(self, "writes", 0) + 1


def boundary_modules():
    modules = {name: types.ModuleType(name) for name in (
        "homeassistant", "homeassistant.core", "homeassistant.const", "homeassistant.helpers",
        "homeassistant.helpers.storage", "homeassistant.helpers.start", "homeassistant.exceptions", "homeassistant.components",
        "homeassistant.components.climate",
        "homeassistant.components.persistent_notification",
        "homeassistant.components.button",
        "homeassistant.components.switch",
        "homeassistant.components.time",
        "homeassistant.components.select",
        "homeassistant.components.sensor",
        "homeassistant.components.binary_sensor",
        "homeassistant.helpers.device_registry",
        "homeassistant.util",
        "homeassistant.helpers.entity_registry",
    )}
    for name in ("homeassistant", "homeassistant.helpers", "homeassistant.components"):
        modules[name].__path__ = []
    modules["homeassistant.core"].callback = lambda fn: fn
    # Capture persistent notifications by ID, matching HA replacement behavior.
    # Related: runtime.py, test_restart_resume.py.
    def create_notification(hass, message, title=None, notification_id=None):
        if not hasattr(hass, "notifications"):
            hass.notifications = {}
        hass.notifications[notification_id] = {"message": message, "title": title}
    modules["homeassistant.components.persistent_notification"].async_create = create_notification
    # Pretend HA is already running unless a startup test replaces this helper.
    # Related: runtime.py, test_restart_resume.py.
    modules["homeassistant.helpers.start"].async_at_started = lambda hass, fn: (fn(hass), lambda: None)[1]
    modules["homeassistant.helpers.storage"].Store = FakeStore
    # Mirror device metadata imports used by climate.py.
    modules["homeassistant.helpers.device_registry"].DeviceInfo = dict
    modules["homeassistant.helpers.device_registry"].async_get = lambda hass: (
        SimpleNamespace(
            async_get_device_by_identifier=lambda identifier, config_entry_id: (
                setattr(hass, "registered_device_lookup", (identifier, config_entry_id))
                or getattr(hass, "registered_device", None)
            )
        )
    )
    modules["homeassistant.util"].slugify = lambda name: name.lower().replace(" ", "_")
    modules["homeassistant.helpers.device_registry"].DeviceEntryType = SimpleNamespace(SERVICE="service")
    modules["homeassistant.helpers.entity_registry"].async_get = lambda hass: hass.entity_registry
    modules["homeassistant.helpers.entity_registry"].async_entries_for_config_entry = (
        lambda registry, entry_id: registry.get(entry_id, [])
    )
    const = modules["homeassistant.const"]
    const.Platform = SimpleNamespace(CLIMATE="climate", SENSOR="sensor", SELECT="select", NUMBER="number", SWITCH="switch", BUTTON="button", TIME="time")
    const.Platform.BINARY_SENSOR = "binary_sensor"
    const.ATTR_TEMPERATURE = "temperature"
    const.UnitOfTemperature = SimpleNamespace(CELSIUS="°C", FAHRENHEIT="°F")
    const.EntityCategory = SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config")
    exceptions = modules["homeassistant.exceptions"]
    exceptions.ConfigEntryError = type("ConfigEntryError", (Exception,), {})
    exceptions.HomeAssistantError = type("HomeAssistantError", (Exception,), {})
    exceptions.ServiceValidationError = type("ServiceValidationError", (Exception,), {})
    climate = modules["homeassistant.components.climate"]
    climate.ClimateEntity = FakeClimateEntity
    climate.ClimateEntityFeature = IntFlag("ClimateEntityFeature", {"TARGET_TEMPERATURE": 1, "TURN_ON": 2, "TURN_OFF": 4, "PRESET_MODE": 8})
    climate.HVACMode = StrEnum("HVACMode", {"OFF": "off", "HEAT": "heat", "AUTO": "auto"})
    climate.HVACAction = StrEnum("HVACAction", {"OFF": "off", "HEATING": "heating", "IDLE": "idle"})
    modules["homeassistant.components.switch"].SwitchEntity = FakeClimateEntity
    modules["homeassistant.components.time"].TimeEntity = FakeClimateEntity
    modules["homeassistant.components.button"].ButtonEntity = FakeClimateEntity
    modules["homeassistant.components.select"].SelectEntity = FakeClimateEntity
    sensor = modules["homeassistant.components.sensor"]
    @dataclass(frozen=True, kw_only=True)
    class FakeSensorEntityDescription:
        key: str
        translation_key: str | None = None
        name: str | None = None
        icon: str | None = None
        device_class: str | None = None
        native_unit_of_measurement: str | None = None
        suggested_display_precision: int | None = None
        state_class: str | None = None
        entity_category: str | None = None
        entity_registry_enabled_default: bool = True
        options: list[str] | None = None
    sensor.SensorEntityDescription = FakeSensorEntityDescription
    binary_sensor = modules["homeassistant.components.binary_sensor"]
    binary_sensor.BinarySensorEntityDescription = FakeSensorEntityDescription
    binary_sensor.BinarySensorEntity = FakeClimateEntity
    sensor.SensorEntity = FakeClimateEntity
    sensor.SensorStateClass = SimpleNamespace(MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing")
    sensor.SensorDeviceClass = SimpleNamespace(
        DURATION="duration", TEMPERATURE_DELTA="temperature_delta", TIMESTAMP="timestamp",
        TEMPERATURE="temperature", ENUM="enum",
    )
    return modules


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    # Exercise every average fallback through the real controller and final virtual command.
    # Related: predictive_off_control.py _measured_off_cooling and runtime.py.
    async def test_measured_cooling_release_binds_both_average_fallbacks(self):
        import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        from custom_components.adaptive_floor_heating.curve_types import CurveCycle
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        r = self.runtime
        await r.async_start()
        now, wall = self.hass.loop.time(), time.time()
        r.controller.mode, r.controller.target = "auto", 24.1
        r._curve_cleanup_at = now + 86400
        for _ in range(10):
            r.thermal_model.add_cycle(CompletedCycle(30, 1, 60, .4))
        self.assertFalse(r.thermal_model.off_response_profiles)
        model = CurveStandards()
        model.residual["WARM_HEATING"] = (1.0, 10)
        model.peak_delay["WARM_HEATING"] = (60.0, 10)
        cases = ((.49, 60, 0, "PREDICTIVE_WAIT"), (.50, 60, 0, "PREDICTIVE_WAIT"),
                 (.51, 60, 0, "HEATING"), (.60, 60, 0, "HEATING"),
                 (.60, 60, 120, "WAIT_MIN_OFF"), (.49, 3700, 0, "HEATING"))
        try:
            for source in ("curve", "existing"):
                r.curve_store = SimpleNamespace(model=model) if source == "curve" else None
                for drop, age, wait, expected in cases:
                    with self.subTest(source=source, drop=drop, age=age, wait=wait):
                        r.actuator.observed, r.actuator.changed_at = False, now - age
                        r.observation.seed_heater(False)
                        r.observation.observe_heater(True, now - age - 1800, 24)
                        r.observation.observe_heater(False, now - age, 24)
                        r.curve_tracker.cycle = (CurveCycle(
                            "cooling-review", wall-age-1800, "THRESHOLD_START", "BALANCED",
                            "WARM_HEATING", 23, 24, wall, wall+300,
                            off_at=wall-age, off_temperature=24) if source == "curve" else None)
                        r._off_predictions = {source: 25}
                        r._off_peak_deadlines = {source: now + 3600 - age}
                        r._minimum_off_until = now + wait if wait else None
                        r._reload_off_until = 0
                        with patch.object(r.actuator, "request") as command, patch.object(r, "_queue_operation"):
                            self.write("sensor.room", str(24-drop), sample=False)
                            r._next_sensor_check = now
                            r.evaluate()
                            self.assertEqual(r.decision.state, expected)
                            command.assert_called_with(expected == "HEATING", predictive_start=False)
        finally:
            r.curve_store = None

    # Freeze matching original stop metadata independently of mutable live state and restore it.
    # Related: runtime.py _record_peak_comparison and storage.py _valid_stop_metadata.
    async def test_confirmed_comparison_preserves_original_stop_metadata(self):
        import time
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.peak_prediction import forecast, sample

        r, wall = self.runtime, time.time()
        peak = forecast([sample(22, 23, 23.5, minutes, 0, wall-(i+1)*86400)
                         for i, minutes in enumerate((20, 30, 40))],
                        start=22, temperature=23, minutes=30, outdoor=0, now=wall)
        metadata = {"advance_minutes": 3, "decision_target": 23.3, "heating_start_temperature": 22,
                    "peak_forecast": peak,
                    "decision_forecast": {"cycle_id": "stop-review", "generated_at": wall-2, "forecast": peak}}
        r.last_off_prediction = {"off_at": wall, "predictions": {"curve": peak["predicted_peak"]},
                                 "confidences": {"curve": None}, "selected_model": "curve", "off_model": "hybrid",
                                 **deepcopy(metadata)}
        original = deepcopy(r.last_off_prediction)
        r._record_peak_comparison(23.5, wall, wall+600)
        for key, value in metadata.items():
            self.assertEqual(r.last_peak_comparison[key], value)
        self.assertEqual(r.last_off_prediction, original)
        restored = await r.store.load()
        for key, value in metadata.items():
            self.assertEqual(restored["last_peak_comparison"][key], value)
        r.last_off_prediction["peak_forecast"]["predicted_peak"] = 99
        self.assertEqual(r.last_peak_comparison["peak_forecast"], peak)
        r.last_peak_comparison = None
        r._record_peak_comparison(23.5, wall+3000, wall+3600)
        self.assertTrue(all(key not in r.last_peak_comparison for key in metadata),
                        "unmatched and legacy comparisons must not invent original stop evidence")

    # Distinguish morning starts from afternoon heating. Related: runtime.py, curve_tracker.py.
    async def test_post_sunrise_heating_uses_same_day(self):
        from custom_components.adaptive_floor_heating.curve_storage import CurveStore
        store = object.__new__(CurveStore)
        store.heating_metrics = {"mean_absolute_peak_error": .3}
        self.runtime.curve_store = store
        self.runtime._off_predictions = {"curve": 24}
        rise = datetime(2026, 12, 25, 7, tzinfo=UTC)
        tomorrow = rise + timedelta(days=1)
        self.states["sun.sun"] = SimpleNamespace(state="above_horizon", attributes={
            "next_rising": tomorrow.isoformat()})
        solar = SimpleNamespace(get_astral_event_date=lambda *_: rise)
        with patch.dict(sys.modules, {"homeassistant.helpers.sun": solar}):
            for hours, expected in [(1, rise), (4, tomorrow)]:
                start = rise.timestamp() + hours * 3600
                self.runtime.curve_tracker.cycle = SimpleNamespace(started_at=start)
                self.assertEqual(self.runtime._sunrise_peak_baseline(start + 3000)["sunrise_at"],
                                 expected.timestamp())
        self.runtime.curve_tracker.cycle = None
        self.runtime.curve_store = None

    # Freeze the same recent MAE displayed in diagnostics; related: curve_storage.py.
    async def test_sunrise_observation_policy_mae_boundary_and_missing_evidence(self):
        from custom_components.adaptive_floor_heating.curve_storage import CurveStore
        store = object.__new__(CurveStore)
        self.runtime.curve_store = store
        self.runtime._off_predictions = {"curve": 23}
        self.states["sun.sun"] = SimpleNamespace(state="below_horizon", attributes={
            "next_rising": datetime.fromtimestamp(2000, UTC).isoformat(),
        })
        for mae, unlimited in ((None, False), (.50001, False), (.5, True), (.49, True), (0, True)):
            with self.subTest(mae=mae):
                store.heating_metrics = {"mean_absolute_peak_error": mae}
                baseline = self.runtime._sunrise_peak_baseline(1000)
                self.assertEqual(baseline is not None, unlimited)
                if unlimited:
                    self.assertTrue(baseline["ends_observation"])
                    self.assertEqual(baseline["mean_absolute_error"], mae)
        self.runtime._off_predictions = {}
        self.assertIsNone(self.runtime._sunrise_peak_baseline(1000))
        self.runtime.curve_store = None

    # Cover first-rise timing, Issue #31 context capture, and heater interruption; related: runtime.py, curve_learning.py.
    async def test_solar_sampling_saves_one_hour_after_rise_and_stops_on_heater_activity(self):
        runtime = self.runtime
        runtime.curve_store = object()
        runtime.actuator.observed = False
        runtime._aggregate_heater_state = lambda: False
        runtime._optional_temperature = lambda *_: -3.5
        runtime.peak_observation_seconds = 3600
        runtime.curve_tracker.last_off_at = 3500
        runtime.sunrise_weather_entity = "weather.home"
        sun = self.states["sun.sun"] = SimpleNamespace(state="below_horizon", attributes={
            "next_rising": datetime.fromtimestamp(1000, UTC).isoformat(), "elevation": 0,
        })
        runtime._sensor_samples["weather.home"] = SimpleNamespace(state="sunny")
        save = AsyncMock()
        runtime._save_curve_result = save
        self.assertEqual(runtime._observe_solar_gain(0, 900), 3700)
        sun.state = "above_horizon"
        sun.attributes["next_rising"] = datetime.fromtimestamp(87400, UTC).isoformat()
        self.assertEqual(runtime._observe_solar_gain(100, 1000), 3700)
        self.assertIsNone(runtime._solar_observation)
        temperatures = (22, 22.15, 22.4, 22.25, 22.1, 22.55, 22.4, 22.25) + (22.25,) * 6
        # Capture changing raw weather without affecting the existing observation timeline.
        # Related: solar_observation.py, frontend/panel.js.
        weather_states = ("sunny", None, "cloudy", "rainy", "snowy", "snowy-rainy", "partlycloudy",
                          "pouring", "hail", "lightning-rainy", "fog", "unknown", "unavailable", "windy")
        for index, temperature in enumerate(temperatures):
            runtime.controller.temperature = temperature
            state = weather_states[index]
            runtime._sensor_samples["weather.home"] = SimpleNamespace(state=state) if state else None
            deadline = runtime._observe_solar_gain(3700 + index * 300, 4600 + index * 300)
            if index < 13:
                self.assertEqual(deadline, 3700 + (index + 1) * 300)
                self.assertFalse(runtime._curve_tasks)
        await asyncio.gather(*runtime._curve_tasks)
        solar = save.await_args.args[0]
        self.assertEqual(solar.started_at, 4900)
        self.assertIsNone(solar.peak_at)
        self.assertEqual(solar.ended_at, 8500)
        self.assertEqual(set(solar.buckets), set(range(12)))
        self.assertEqual(solar.solar_observation["rise_baseline_at"], 4600)
        self.assertEqual(solar.solar_observation["rise_started_at"], 4900)
        self.assertEqual(solar.solar_observation["rise_detected_at"], 5200)
        self.assertEqual(solar.solar_observation["window_seconds"], 3600)
        self.assertEqual([x["sunny"] for x in solar.solar_samples[:3]], [1, None, 0])
        self.assertEqual([x["weather_state"] for x in solar.solar_samples], list(weather_states))
        self.assertEqual([x["weather_pattern"] for x in solar.solar_samples],
                         ["sunny", None, "cloudy", "rain_snow", "rain_snow", "rain_snow", "cloudy",
                          "rain_snow", "rain_snow", "rain_snow", "cloudy", None, None, None])
        self.assertEqual(solar.solar_samples[0]["outdoor_temperature"], -3.5)
        self.assertEqual(solar.solar_samples[0]["heater_off_at"], 3500)
        self.assertEqual(runtime._observe_solar_gain(8810, 9710), 90100)
        runtime._observe_solar_gain(90100, 91000)
        self.assertIsNotNone(runtime._solar_observation)
        runtime.actuator.observed = True
        runtime._observe_solar_gain(90101, 91001)
        self.assertIsNone(runtime._solar_observation)
        self.assertEqual(save.await_count, 1)
        runtime.curve_store = None

    async def test_delayed_wait_releases_on_large_cooling_and_expiry(self):
        await self.runtime.async_start()
        now = self.hass.loop.time()
        observation = self.runtime.observation
        observation.observe_heater(True, now - 1800, 24)
        observation.observe_heater(False, now, 24)
        self.runtime.controller.target = 24.1
        self.runtime._off_predictions = {"existing": 24.7, "curve": 24.7}
        self.runtime._off_peak_deadlines = {"existing": now + 6000, "curve": now + 6000}
        for model in ("existing", "curve"):
            self.runtime.controller.temperature = 23.9
            self.assertEqual(self.runtime._wait_after_off(now + 60, model).state, "PREDICTIVE_WAIT")
            self.runtime.controller.temperature = 23.4
            self.assertIsNone(self.runtime._wait_after_off(now + 60, model))
            self.runtime.controller.temperature = 23.9
            self.assertIsNone(self.runtime._wait_after_off(now + 6001, model))

    # Cover the base floor and factor limits. Related: runtime.py, controller.py.
    def test_minimum_off_multiplier(self):
        for factor, expected in ((0, 1800), (0.5, 1800), (1.1, 3960), (3, 10800)):
            settings = Settings.from_options({"minimum_off_time": 1800, "minimum_off_multiplier": factor})
            self.assertAlmostEqual(self.make_runtime(settings)._minimum_off_duration(3600), expected)
        for invalid in (-0.1, 3.1, 1.25, True):
            with self.assertRaises(ValueError):
                Settings.from_options({"minimum_off_multiplier": invalid})

    def test_off_peak_hold_overrides_minimum_off_restart(self):
        """A residual forecast must survive the minimum-OFF boundary."""
        from custom_components.adaptive_floor_heating.controller import Decision

        self.runtime.curve_store = SimpleNamespace(model=None)
        self.runtime.controller.temperature = 22.4
        self.runtime.actuator.observed = False
        hold = Decision(False, "PREDICTIVE_WAIT", self.hass.loop.time() + 3600)
        with patch.object(self.runtime, "_wait_after_off", return_value=hold):
            result = self.runtime._apply_curve_prediction(
                Decision(False, "WAIT_MIN_OFF"), self.hass.loop.time()
            )
        self.assertIs(result, hold)

    # Replay a 30-minute flat ON phase through actual AUTO dispatch; related: off_response.py, curve_memory.py.
    async def test_delayed_short_pulse_keeps_runtime_stop_and_observation_without_residual_support(self):
        import time
        import tempfile
        from pathlib import Path
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.history import CompletedCycle
        from custom_components.adaptive_floor_heating.curve_learning import CurveResult
        from custom_components.adaptive_floor_heating.curve_storage import CurveStore

        await self.runtime.async_start()
        for selected in ("curve",):
            with self.subTest(selected=selected), tempfile.TemporaryDirectory() as folder:
                self.calls.clear()
                self.runtime.controller.mode = "off"
                self.write("sensor.room", "24")
                await self.settle()
                now, wall = self.hass.loop.time(), time.time()
                observation, tracker = self.runtime.observation, self.runtime.curve_tracker
                observation.history.clear()
                observation.seed_heater(False)
                observation.observe_heater(True, now - 1800, 24)
                tracker.close_incomplete(wall, "TEST_BOUNDARY")
                tracker.take_results()
                tracker.seed(False, 24, wall - 1800)
                tracker.switch(True, wall - 1800)
                for elapsed in (600, 1200, 1799):
                    observation.report_temperature(24, now - 1800 + elapsed)
                    tracker.report_temperature(24, wall - 1800 + elapsed)
                context = observation.off_context(now)
                sample = CompletedCycle(60, 0.7, 100, 0, heating_duration_minutes=30,
                                        slope_at_off=0, off_context=context)
                for _ in range(8):
                    self.runtime.thermal_model.add_cycle(sample)
                store = CurveStore(SimpleNamespace(config=SimpleNamespace(
                    path=lambda *parts: str(Path(folder).joinpath(*parts)))), "pulse")
                await store.open()
                result = CurveResult(
                    "pulse", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                    "PEAK_CONFIRMED", "BALANCED", wall - 7800, wall - 6000, wall, wall,
                    {i: 0 for i in range(6)}, 0.7, None,
                    start_temperature=24, off_temperature=24, peak_temperature=24.7,
                    off_profile={"duration": 30, "slope": 0, "rise": 0.7,
                                 "points": [[0, 0], [10, -0.1], [30, 0], [100, 0.7]], "context": context},
                )
                for i in range(8):
                    await store.save(replace(result, cycle_id=f"pulse-{i}", started_at=result.started_at+(i-4)*90,
                                             peak_at=result.peak_at-i, ended_at=result.ended_at-i))
                # Isolate the intended lack of residual evidence while retaining independent runtime cycles.
                store.model.peak_samples.clear()
                self.runtime.curve_store = store
                self.runtime.controller.mode = "auto"
                self.runtime.controller.target = 24.1
                self.runtime.controller.startup_off_seen = True
                self.runtime.actuator.observed = True
                self.runtime.actuator.changed_at = now - 1800
                self.runtime._heater_states["switch.heater"] = True
                self.states["switch.heater"] = SimpleNamespace(state="on", attributes={})
                self.runtime.evaluate()
                await self.settle()
                self.assertEqual(self.calls[-1][1], "turn_off")
                self.assertFalse(self.runtime.actuator.observed)
                self.assertEqual(self.runtime.decision.state, "IDLE")
                self.assertAlmostEqual(self.runtime._off_predictions[selected], 24.7)
                self.assertNotIn("curve", self.runtime._off_peak_deadlines)
                from custom_components.adaptive_floor_heating.diagnostics import diagnostic_snapshot
                from custom_components.adaptive_floor_heating.storage import decode_state
                recorded = self.runtime.last_off_prediction
                # Capture the physical ON baseline before persisting the OFF record. Related: runtime.py, storage.py.
                self.assertEqual(recorded["heating_start_temperature"], 24)
                self.assertEqual(recorded["selected_model"], selected)
                self.assertEqual(recorded["predictions"], self.runtime._off_predictions)
                self.assertEqual(recorded["off_model"], "runtime")
                self.assertEqual(recorded["off_control"]["action"], "plan_off")
                self.assertFalse(recorded["off_control"]["forecast_available"])
                # Ordinary stops do not imply saving. Related: storage.py, runtime.py.
                saving = recorded["off_control"]["automatic_saving"]
                self.assertFalse(saving["applied"])
                self.assertIsNone(saving["advance_minutes"])
                self.assertEqual(set(recorded["confidences"]), {"curve", "existing"})
                self.assertEqual(decode_state(self.runtime.snapshot())["last_off_prediction"], recorded)
                readings = diagnostic_snapshot(self.runtime)
                self.assertEqual(readings["prediction_status"], "waiting_peak")
                self.assertEqual(readings["observation_status"], "response_wait")
                self.assertIsNotNone(observation.off_at)
                self.assertEqual(tracker.cycle.off_context, context)
                calls_before = list(self.calls)
                self.write("sensor.room", "23.9")
                await self.settle()
                self.assertTrue(self.runtime.decision.state in ("IDLE", "WAIT_MIN_OFF"))
                self.assertEqual(self.calls, calls_before)
                await asyncio.gather(*tuple(self.runtime._curve_tasks))
                self.runtime.curve_store = None
                self.runtime.controller.mode = "off"

    @classmethod
    def setUpClass(cls):
        cls.module_patch = patch.dict(sys.modules, boundary_modules())
        cls.module_patch.start()
        cls.integration = importlib.import_module("custom_components.adaptive_floor_heating")
        cls.climate = importlib.import_module("custom_components.adaptive_floor_heating.climate")
        cls.sensor = importlib.import_module("custom_components.adaptive_floor_heating.sensor")
        cls.binary_sensor = importlib.import_module("custom_components.adaptive_floor_heating.binary_sensor")
        cls.select = importlib.import_module("custom_components.adaptive_floor_heating.select")
        cls.button = importlib.import_module("custom_components.adaptive_floor_heating.button")

    @classmethod
    def tearDownClass(cls):
        cls.module_patch.stop()

    async def asyncSetUp(self):
        self._init_fixture()

    # Give each parameter set fresh HA state, listeners and timers. Related: runtime.py, actuator.py.
    async def _run_cases(self, check, cases):
        for index, (name, options) in enumerate(cases.items()):
            if index:
                await self._close_fixture()
                self._init_fixture()
            with self.subTest(case=name, **options):
                await check(**options)

    def _init_fixture(self):
        self.states, self.calls, self.entities, self.sensor_entities, self.buttons = {}, [], [], [], []
        self.binary_sensor_entities = []
        self.report_time = datetime(2026, 1, 1, tzinfo=UTC)
        self.confirm_commands = True
        self.hass = SimpleNamespace(
            loop=asyncio.get_running_loop(), bus=FakeBus(), saved={}, data={},
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(async_call=self.call),
        )
        self.hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=self.forward,
            async_unload_platforms=self.unload,
            async_entries=lambda domain: [self.entry],
        )
        self.hass.entity_registry = {}
        self.entry = self.new_entry("one")
        self.write("switch.heater", "off")
        self.write("sensor.room", "18", {"device_class": "temperature", "unit_of_measurement": "°C"})
        self.runtime = self.make_runtime()

    async def test_prediction_confidence_uses_confirmed_peak_errors_not_runtime_sample_count(self):
        confidence, count = self.runtime._prediction_confidence("curve")
        self.assertIsNone(confidence)
        self.assertEqual(count, 0)
        self.runtime.prediction_errors["curve"] = [-0.48]
        confidence, count = self.runtime._prediction_confidence("curve")
        self.assertAlmostEqual(confidence, 0.2 * __import__("math").exp(-0.48 / 0.5))
        self.assertEqual(count, 1)

    async def test_prediction_ready_sensors_follow_learning_and_reset(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards

        model = CurveStandards()
        self.entry.runtime_data = self.runtime
        entities = []
        await self.binary_sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        off, on, sunrise = entities
        for entity in entities:
            await entity.async_added_to_hass()
            self.assertEqual(entity.entity_description.entity_category, "diagnostic")
        with patch.object(self.runtime, "curve_store", SimpleNamespace(model=model)):
            self.assertFalse(off.is_on)
            self.assertFalse(on.is_on)
            self.assertFalse(sunrise.is_on)
            samples = [(20, .4, 10), (30, .8, 10), (40, 1.2, 10)] * 3
            model.load_runtime_samples(samples)
            self.assertFalse(on.is_on)
            self.assertEqual(on.extra_state_attributes["sample_count"], 9)
            self.assertEqual(on.extra_state_attributes["required_runtime_samples"], 10)
            model.load_runtime_samples(samples + [(40, 1.2, 10)])
            model.buckets["COOLING"] = {0: (-.1, 3)}
            # A missing live slope cannot fill a gap in learned cooling. Related: runtime.py.
            with patch.object(type(self.runtime.observation), "temperature_slope", new_callable=PropertyMock) as slope:
                slope.return_value = None
                self.assertFalse(on.is_on)
                self.assertEqual(on.extra_state_attributes["available_models"], [])
                model.outdoor_cooling = {("COLD", i): (-.1, 3) for i in range(2)}
                self.assertFalse(on.is_on)
                with patch.object(self.runtime, "_optional_temperature", return_value=-2):
                    self.assertEqual(on.extra_state_attributes["available_models"], ["outdoor_cooling"])
                    self.runtime.curve_store.peak_bins = {0: [(-.1, 4)]}
                    self.assertFalse(on.is_on)
                slope.return_value = -.2
                self.assertTrue(on.is_on)
                self.assertEqual(on.extra_state_attributes["available_models"], ["temperature_slope"])
            model.buckets["COOLING"][1] = (-.1, 3)
            self.runtime.prediction_mode = "eco"
            self.runtime.sunrise_enabled = False
            self.runtime.controller.temperature = None
            self.runtime._notify()
            self.assertTrue(all(entity.is_on and entity.writes == 1 for entity in (off, on)))
            self.assertEqual(off.extra_state_attributes["sample_count"], 10)
            self.assertIn("global_cooling", on.extra_state_attributes["available_models"])
            self.assertEqual("temperature_slope" in on.extra_state_attributes["available_models"],
                             on.extra_state_attributes["slope_available"])
            model.load_runtime_samples([(20, .4, 10), (30, .8, 10), (40, 1.2, 10)] * 3)
            self.assertFalse(sunrise.is_on)
            self.assertEqual(sunrise.extra_state_attributes["required_runtime_samples"], 10)
            model.load_runtime_samples([(20, .4, 10), (30, .8, 10), (40, 1.2, 10)] * 3
                                       + [(40, 1.2, 10)])
            self.assertTrue(sunrise.is_on)
            for index, delay in enumerate((40, 55, 65, 55, 55, 60, 90, 55, 110, 85)):
                minutes, rise, _, completed = model.runtime_samples[index]
                model.runtime_samples[index] = (minutes, rise, delay, completed)
            self.assertEqual(self.runtime._sunrise_response_minutes(), 85)
            with patch.object(self.runtime, "_learning_reset_pending", True):
                self.assertFalse(any(entity.is_on for entity in entities))
        for entity in entities:
            await entity.async_will_remove_from_hass()

    async def test_off_deadline_combines_existing_waits_and_run_duration(self):
        self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800))
        self.runtime.actuator.changed_at = 1000.0
        for explicit, reload_wait in ((None, 0.0), (2500.0, 0.0), (4000.0, 3500.0), (2000.0, 5000.0)):
            with self.subTest(explicit=explicit, reload_wait=reload_wait):
                self.runtime._minimum_off_until = explicit
                self.runtime._reload_off_until = reload_wait
                self.assertEqual(self.runtime._minimum_off_deadline(),
                                 max(2800.0, explicit or 2800.0, reload_wait))
        self.assertEqual(self.runtime._minimum_off_duration(300), 1800)
        self.assertEqual(self.runtime._minimum_off_duration(1200), 2400)
        self.runtime._minimum_off_until = 4000.0
        self.runtime._set_minimum_off_deadline(3000.0, extend=True)
        self.assertEqual(self.runtime._minimum_off_until, 4000.0)
        self.runtime._set_minimum_off_deadline(3000.0)
        self.assertEqual(self.runtime._minimum_off_until, 3000.0)

    # Use real runtime/actuator dispatch with a virtual Climate and deterministic acknowledgements.
    # Related: runtime.py maximum cutoff/Climate buffering, actuator.py request.
    async def _start_climate_maximum_case(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "18")
        self.write("climate.boiler", "heat", {"temperature":18, "hvac_action":"idle"})
        commands = []
        async def send(domain, action, data, blocking):
            value = data["temperature"]
            commands.append(value)
            self.write("climate.boiler", "heat", {"temperature":value,
                       "hvac_action":"heating" if value == 30 else "idle"}, sample=False)
        self.hass.services.async_call = send
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        r = self.runtime
        r.actuator._confirmation_delay = r.actuator._stability_seconds = 0
        r.actuator._timeout = 1
        r.set_mode("heat")
        await self.settle()
        self.assertTrue(r.actuator.observed)
        self.assertFalse(r.actuator.busy)
        self.assertEqual(commands, [30])
        return r, commands

    # The maximum deadline must remain scheduled even when an ordinary OFF is target-buffered.
    # Related: runtime.py evaluate final priority, scheduler and protective_stop.
    async def test_climate_maximum_runtime_preempts_target_buffer_at_exact_deadline(self):
        r, commands = await self._start_climate_maximum_case()
        r.set_target(20.1)
        self.assertIsNotNone(r._climate_target_timer)
        self.write("sensor.room", "25", sample=False)
        deadline = self.hass.loop.time()+2
        r._maximum_on_deadline = deadline
        r.evaluate()
        self.assertEqual(r.decision.state, "IDLE")
        self.assertFalse(r._runtime_limit_stop_pending)
        self.assertEqual(commands, [30])
        self.assertAlmostEqual(r._timer.when(), deadline, delta=.02)
        with patch.object(self.hass.loop, "time", return_value=deadline):
            r.evaluate()
        self.assertEqual(r.decision.state, "MAXIMUM_RUNTIME_LIMIT")
        self.assertTrue(r._runtime_limit_stop_pending)
        await self.settle()
        self.assertEqual(commands, [30,18])
        self.assertFalse(r.actuator.observed)
        self.assertEqual(r.curve_tracker.cycle.off_reason, "MAXIMUM_RUNTIME_LIMIT")
        r._climate_target_timer.cancel()
        r._climate_target_ready()
        await self.settle()
        self.assertEqual(commands, [30,18])

    # A pre-existing thermostat OFF cannot leave a pending ON stability task above the hard cap.
    # Related: runtime.py maximum priority and actuator.py OFF preemption/coalescing.
    async def test_climate_maximum_runtime_cancels_pending_on_after_thermostat_stop(self):
        r, commands = await self._start_climate_maximum_case()
        r.actuator._stability_seconds = .2
        r.actuator.request(True, force=True)
        on_task = r.actuator._task
        await self.settle()
        self.assertTrue(r.actuator.observed)
        self.assertTrue(r.actuator.busy)
        self.assertEqual(commands, [30,30])
        self.write("sensor.room", "25", sample=False)
        r._maximum_on_deadline = self.hass.loop.time()-1
        r.evaluate()
        self.assertEqual(r.decision.state, "MAXIMUM_RUNTIME_LIMIT")
        await self.settle()
        self.assertTrue(on_task.cancelled())
        self.assertEqual(commands, [30,30,18])
        off_task = r.actuator._task
        r.evaluate()
        self.assertIs(r.actuator._task, off_task)
        await off_task
        await self.settle()
        self.assertFalse(r.actuator.observed)
        self.assertEqual(commands, [30,30,18])

    # Cover both sides of the hard boundary independently of pre-existing decisions and buffers.
    # Related: runtime.py evaluate final command gate; real Climate dispatch is covered above.
    async def test_maximum_runtime_prioritizes_all_existing_stop_decisions(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        await self.start_heating()
        r = self.runtime
        deadline = self.hass.loop.time()+10
        r._maximum_on_deadline = deadline
        r._next_sensor_check = deadline+300
        for state in ("HEATING","IDLE","PREDICTIVE_OFF","FAULT"):
            for target_buffer, response_buffer in ((False,False),(True,False),(False,True),(True,True)):
                for offset in (-.01,0,.01):
                    r._runtime_limit_stop_pending = False
                    with self.subTest(state=state,target_buffer=target_buffer,response_buffer=response_buffer,offset=offset), \
                            patch.object(r,"climate_targets",(18,30)), \
                            patch.object(r,"_climate_target_timer",object() if target_buffer else None), \
                            patch.object(type(r.actuator),"busy",new_callable=PropertyMock,return_value=response_buffer), \
                            patch.object(r.controller,"decide",return_value=Decision(state=="HEATING",state)), \
                            patch.object(self.hass.loop,"time",return_value=deadline+offset), \
                            patch.object(r.actuator,"request") as request:
                        r.evaluate()
                        if offset < 0:
                            self.assertNotEqual(r.decision.state,"MAXIMUM_RUNTIME_LIMIT")
                            self.assertFalse(r._runtime_limit_stop_pending)
                        else:
                            self.assertEqual(r.decision.state,"MAXIMUM_RUNTIME_LIMIT")
                            self.assertTrue(r._runtime_limit_stop_pending)
                            self.assertFalse(request.call_args.args[0])

    async def test_climate_maximum_runtime_preempts_response_stability(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "18")
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        commands = []
        async def send(domain, action, data, blocking):
            commands.append(data["temperature"])
        self.hass.services.async_call = send
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = .10
        self.runtime.set_mode("heat")
        await self.settle()
        self.runtime.actuator.observed = True
        self.runtime._maximum_on_deadline = self.hass.loop.time() - 1
        self.runtime.controller.faults.add("overheat")
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual(commands, [30, 18])
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        await self.runtime.actuator._task

    async def test_climate_overheat_stop_waits_for_response_stability(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "18")
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        commands = []
        async def send(domain, action, data, blocking):
            commands.append(data["temperature"])
        self.hass.services.async_call = send
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = .08
        self.runtime.set_mode("heat")
        await self.settle()
        self.write("climate.boiler", "heat", {"temperature": 30, "hvac_action": "heating"})
        task = self.runtime.actuator._task
        self.runtime.controller.faults.add("overheat")
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual(commands, [30])
        await task
        await self.settle()
        self.assertEqual(commands, [30, 18])
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        await self.runtime.actuator._task

    async def test_climate_buffer_holds_raw_state_and_explicit_off_preempts(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "18")
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        commands = []
        async def send(domain, action, data, blocking):
            commands.append(data["temperature"])
        self.hass.services.async_call = send
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = .10
        self.runtime.set_mode("heat")
        await self.settle()
        self.assertEqual(commands, [30])
        self.write("climate.boiler", "heat", {"temperature": 30, "hvac_action": "heating"})
        self.assertIs(self.runtime.actuator.observed, False)
        self.runtime.set_target(19.0)
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual(commands, [30])
        self.runtime.set_mode("off")
        await self.settle()
        self.assertEqual(commands, [30, 18])
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        await self.runtime.actuator._task
        self.assertFalse(self.runtime.controller.faults)

    # Confirm both Climate commands after their echoes; related: runtime.py, actuator.py.
    async def test_climate_echoes_do_not_confirm_commands_or_start_learning_early(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        commands = []

        async def set_temperature(domain, action, data, blocking):
            commands.append((domain, action, data))

        self.hass.services.async_call = set_temperature
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.assertEqual(self.runtime.actuator._confirmation_delay, 1)
        self.assertEqual(self.runtime.actuator._stability_seconds, 3)
        self.runtime.actuator._confirmation_delay = 0.05
        self.runtime.actuator._stability_seconds = 0.03
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertEqual(commands[-1], ("climate", "set_temperature", {
            "entity_id": "climate.boiler", "temperature": 30, "hvac_mode": "heat",
        }))
        self.assertTrue(self.runtime.actuator.busy)
        self.assertFalse(self.runtime.actuator.observed)
        self.assertIsNone(self.runtime._confirmed_on_since)
        self.write("climate.boiler", "heat", {"temperature": 30, "hvac_action": "idle"})
        await self.settle()
        self.assertTrue(self.runtime.actuator.busy)
        self.assertIsNone(self.runtime._confirmed_on_since)
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        self.write("climate.boiler", "heat", {"temperature": 30, "hvac_action": "heating"})
        stable_started = self.hass.loop.time()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertFalse(self.runtime.observation.heater_state)
        self.assertEqual(len(commands), 1)
        await self.runtime.actuator._task
        self.assertLessEqual(self.runtime.actuator.changed_at, stable_started)
        self.assertTrue(self.runtime.observation.heater_state)
        self.assertEqual(self.runtime._confirmed_on_since, self.runtime.actuator.changed_at)
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.assertNotIn("external_override", self.runtime.controller.faults)
        self.write("sensor.room", "24")
        await self.settle()
        self.assertEqual(commands[-1], ("climate", "set_temperature", {
            "entity_id": "climate.boiler", "temperature": 18,
        }))
        self.assertTrue(self.runtime.actuator.busy)
        self.assertTrue(self.runtime.observation.heater_state)
        self.assertFalse(self.runtime.can_reset_learning)
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "heating"})
        self.write("climate.boiler", "heat", {"temperature": 30, "hvac_action": "heating"})
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.assertTrue(self.runtime.observation.heater_state)
        self.assertEqual(len(commands), 2)
        await self.runtime.actuator._task
        self.assertFalse(self.runtime.observation.heater_state)
        self.assertIsNone(self.runtime._confirmed_on_since)
        self.assertTrue(self.runtime.can_reset_learning)
        self.assertEqual(self.runtime.controller.mode, "auto")
        reload = AsyncMock()
        self.hass.config_entries.async_reload = reload
        self.entry.options["climate_high"] = 29
        await self.integration._async_update_options(self.hass, self.entry)
        reload.assert_awaited_once_with(self.entry.entry_id)
        self.write("climate.boiler", "off", {"temperature": 18})
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertIn("external_override", self.runtime.controller.faults)

    # Reload only when the selected indoor sensor changes; related: __init__.py, config_flow.py.
    async def test_indoor_sensor_option_requests_reload_and_is_used_by_new_runtime(self):
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.assertEqual(self.runtime.sensor, "sensor.room")
        self.hass.config_entries.async_reload = AsyncMock()
        self.entry.options["temperature_sensor"] = "sensor.other"
        await self.integration._async_update_options(self.hass, self.entry)
        self.hass.config_entries.async_reload.assert_awaited_once_with(self.entry.entry_id)
        replacement = self.make_runtime(self.runtime.controller.settings)
        self.assertEqual(replacement.sensor, "sensor.other")

    async def test_new_idle_climate_can_heat_without_skipping_later_cooldown(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30, minimum_off_time=1800)
        self.hass.saved.pop("adaptive_floor_heating.one.runtime")
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        targets = []

        async def set_temperature(domain, action, data, blocking):
            target = data["temperature"]
            targets.append(target)
            self.write("climate.boiler", "heat", {
                "temperature": target, "hvac_action": "heating" if target == 30 else "idle",
            })

        self.hass.services.async_call = set_temperature
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = 0
        self.runtime.set_mode("heat")
        await self.settle()
        self.assertEqual(targets, [30])
        self.write("sensor.room", "25")
        await self.settle()
        self.assertEqual(targets, [30, 18])
        self.write("sensor.room", "17")
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "WAIT_MIN_OFF")
        self.assertEqual(targets, [30, 18])

        self.assertTrue(await self.runtime.async_stop())
        await self.runtime.async_start()
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "WAIT_MIN_OFF")
        self.assertEqual(targets, [30, 18])
        self.runtime.prediction_errors["curve"] = [0.0] * 5
        self.assertEqual(self.runtime._prediction_confidence("curve"), (1.0, 5))

    # Exercise an already OFF Climate through entry reload; related: __init__.py, runtime.py.
    async def test_reload_already_off_climate_resets_minimum_off_wait(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30, minimum_off_time=1800)
        self.hass.saved.pop("adaptive_floor_heating.one.runtime")
        self.write("climate.boiler", "heat", {"temperature": 18})
        targets = []

        async def set_temperature(domain, action, data, blocking):
            target = data["temperature"]
            targets.append(target)
            self.write("climate.boiler", "heat", {"temperature": target})

        self.hass.services.async_call = set_temperature
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = 0
        self.runtime.set_mode("auto")
        await self.settle()
        self.write("sensor.room", "25")
        await self.settle()
        self.write("sensor.room", "17")
        self.assertEqual(targets, [30, 18])
        self.assertEqual(self.runtime.decision.state, "WAIT_MIN_OFF")

        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = 0
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.assertEqual(targets, [30, 18, 30])

        self.write("sensor.room", "25")
        await self.settle()
        self.assertEqual(targets, [30, 18, 30, 18])
        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        await self.integration.async_remove_entry(self.hass, self.entry)
        self.entry = self.new_entry("replacement")
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30, minimum_off_time=1800)
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = 0
        self.write("sensor.room", "17")
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertEqual(targets, [30, 18, 30, 18, 30])

    # A reload or reinstall hands the running heater over without a new minimum-OFF wait; related: __init__.py, runtime.py.
    async def test_reload_and_reinstall_keep_a_running_heater_on(self):
        self.entry.options["minimum_off_time"] = 1800
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertIs(self.runtime.actuator.observed, True)
        self.runtime._confirmed_on_since = self.hass.loop.time() - 1200

        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertIsNone(self.runtime._minimum_off_until)
        self.assertEqual(self.states["switch.heater"].state, "on")
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "HEATING")
        self.assertIsNone(self.runtime._minimum_off_until)
        self.assertEqual([call[1] for call in self.calls], ["turn_on"])

        # A replacement entry claims the still-running heater and starts with default OFF intent.
        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        await self.integration.async_remove_entry(self.hass, self.entry)
        self.entry = self.new_entry("replacement")
        self.entry.options["minimum_off_time"] = 1800
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertEqual(self.runtime.decision.state, "OFF")
        self.assertIs(self.runtime.actuator.observed, True)
        self.assertIsNone(self.runtime._minimum_off_until)
        self.assertEqual([call[1] for call in self.calls], ["turn_on"])
        self.assertNotIn("switch.heater", self.hass.data[DOMAIN].get("held_heaters", {}))

    async def test_prediction_validation_errors_persist_and_restore(self):
        from custom_components.adaptive_floor_heating.storage import decode_state
        self.runtime.prediction_errors["curve"] = [-0.48, 0.2]
        restored = decode_state(self.runtime.snapshot())
        self.assertEqual(restored["prediction_errors"]["curve"], [-0.48, 0.2])

    # Verify native controls and a local window across midnight; related: time.py, storage.py.
    async def test_sunrise_schedule_entities_restore_and_handle_midnight(self):
        from datetime import time, timezone

        await self.runtime.async_start()
        self.entry.runtime_data = self.runtime
        platform = importlib.import_module("custom_components.adaptive_floor_heating.time")
        switch_platform = importlib.import_module("custom_components.adaptive_floor_heating.switch")
        times, switches = [], []
        await platform.async_setup_entry(self.hass, self.entry, times.extend)
        await switch_platform.async_setup_entry(self.hass, self.entry, switches.extend)
        # Ignore retired state. Related: storage.py, switch.py.
        from custom_components.adaptive_floor_heating.storage import decode_state
        self.assertNotIn("temperature_hold", decode_state({**self.runtime.snapshot(), "temperature_hold": True}))
        self.assertNotIn("temperature_hold", self.runtime.snapshot())
        departure, = times
        self.assertEqual(departure.native_value, time())
        await departure.async_set_value(time(8))
        self.assertEqual(departure.native_value, time(8))
        saving = next(entity for entity in switches if isinstance(entity, switch_platform.SunriseSavingSwitch))
        self.assertFalse(saving.is_on)
        automatic = next(entity for entity in switches if isinstance(entity, switch_platform.AutomaticSavingSwitch))
        self.assertFalse(automatic.is_on)
        await automatic.async_turn_on()
        from homeassistant.exceptions import ServiceValidationError
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        model = CurveStandards()
        with patch.object(self.runtime, "curve_store", SimpleNamespace(model=model)):
            model.load_runtime_samples([(30, .4)] * 9)
            with self.assertRaises(ServiceValidationError):
                await saving.async_turn_on()
            self.assertFalse(saving.is_on)
            model.load_runtime_samples([(30, .4)] * 10)
            await saving.async_turn_on()
        self.assertTrue(await self.runtime.async_stop())
        await self.runtime.async_start()
        self.assertTrue(saving.is_on)
        self.assertTrue(automatic.is_on)
        self.assertEqual(departure.native_value, time(8))
        await automatic.async_turn_off()
        self.assertTrue(saving.is_on)
        self.assertEqual(self.runtime._morning_plan(0)["status"], "disabled")

    # Report simultaneous learning failures across readiness sensors. Related: runtime.py.
    async def test_readiness_reports_independent_learning_failures(self):
        runtime = self.runtime
        runtime._learning_reset_pending = True
        runtime._curve_storage_failed = True
        for key in ("predictive_on_ready", "predictive_off_ready", "sunrise_saving_ready"):
            with self.subTest(key=key):
                ready, attributes = runtime.prediction_readiness(key)
                self.assertFalse(ready)
                self.assertEqual(attributes["reason"], "learning_unavailable")
                self.assertIn("learning_reset_pending", attributes["learning_problems"])
                self.assertIn("learning_storage_failed", attributes["learning_problems"])

    # Validate the inclusive start and exclusive end. Related: runtime.py, controller.py.
    async def test_saving_daylight_offsets(self):
        r = self.runtime
        r.sunrise_enabled = True
        self.write("sun.sun", "above_horizon")
        rise = datetime(2026, 1, 1, 7, tzinfo=UTC)
        events = {"sunrise": rise, "sunset": rise + timedelta(hours=10)}
        solar = SimpleNamespace(get_astral_event_date=lambda _, event, day: events[event])
        with patch.dict(sys.modules, {"homeassistant.helpers.sun": solar}):
            for seconds, active in ((3599, False), (3600, True), (32399, True), (32400, False)):
                self.assertEqual(r._saving_daylight(rise.timestamp() + seconds), active)
            r.controller.settings = replace(r.controller.settings, sunrise_delay_minutes=10, sunset_advance_minutes=20)
            self.assertTrue(r._saving_daylight(rise.timestamp() + 600))
            self.assertFalse(r._saving_daylight(rise.timestamp() + 34800))
            events["sunset"] = None
            self.assertFalse(r._saving_daylight(rise.timestamp() + 7200))

    # Check future saving boundaries independently of current sun state; related: runtime.py.
    async def test_future_saving_window_overlap(self):
        r = self.runtime
        r.sunrise_enabled = True
        r.controller.settings = replace(r.controller.settings, sunrise_delay_minutes=10, sunset_advance_minutes=20)
        rise = datetime(2026, 1, 1, 7, tzinfo=UTC)
        solar = SimpleNamespace(get_astral_event_date=lambda _, event, day: (
            datetime.combine(day, rise.time(), tzinfo=UTC) + timedelta(hours=10 if event == "sunset" else 0)))
        with patch.dict(sys.modules, {"homeassistant.helpers.sun": solar}):
            start = rise.timestamp()
            self.assertFalse(r._saving_window_overlaps(start, start + 599))
            self.assertTrue(r._saving_window_overlaps(start, start + 600))
            self.assertFalse(r._saving_window_overlaps(start + 34800, start + 36000))
            r.sunrise_enabled = False
            self.assertFalse(r._saving_window_overlaps(start, start + 3600))

    # Apply provider-independent weather gates to actual and anticipated saving windows.
    # Related: runtime.py, solar_observation.py; raw solar learning remains sunny-only.
    async def test_clear_night_saving_window_weather_boundaries(self):
        r = self.runtime
        r.sunrise_enabled = True
        r.sunrise_weather_entity = "weather.generic"
        rise = datetime(2026, 1, 1, 7, tzinfo=UTC)
        solar = SimpleNamespace(get_astral_event_date=lambda _, event, day:
                                rise + timedelta(hours=10 if event == "sunset" else 0))
        self.states["sun.sun"] = SimpleNamespace(state="above_horizon")
        with patch.dict(sys.modules, {"homeassistant.helpers.sun": solar}):
            for weather, expected in (("clear-night", True), ("sunny", True), ("cloudy", False),
                                      ("partlycloudy", False), ("rainy", False), ("snowy", False),
                                      ("unknown", False), ("unavailable", False), (None, False)):
                with self.subTest(weather=weather):
                    self.states[r.sunrise_weather_entity] = SimpleNamespace(state=weather)
                    self.assertEqual(r._saving_daylight(rise.timestamp()+3600), expected)
                    self.assertFalse(r._saving_window_overlaps(rise.timestamp(), rise.timestamp()+3599))
                    self.assertEqual(r._saving_window_overlaps(rise.timestamp(), rise.timestamp()+3600), expected)
                    self.assertFalse(r._saving_window_overlaps(rise.timestamp()+32400, rise.timestamp()+36000))

    # Include ON-to-rise lag, revoke a retained saving reservation when the sky changes.
    # Related: runtime.py, predictive_off_control.py, storage.py.
    async def test_clear_night_response_overlap_and_cloudy_reprice(self):
        import time
        await self.start_heating()
        r = self.runtime
        r.controller.mode, r.sunrise_enabled = "auto", True
        r.sunrise_weather_entity = "weather.generic"
        self.states[r.sunrise_weather_entity] = SimpleNamespace(state="clear-night")
        calls, horizons = [], []
        def calculate(model, decision, now):
            saving = r.sunrise_control_active
            calls.append(saving)
            if r.runtime_off_plan is None:
                minutes = 20 if saving else 30
                r._runtime_off_started_at = r.actuator.changed_at
                r._runtime_off_planned_at = now + minutes*60
                r.runtime_off_plan = dict(model="runtime", planned_minutes=minutes,
                    planned_off_at=time.time()+minutes*60, off_learning_source="global",
                    runtime_shutdown_limits={"mode": "sunrise_saving" if saving else "regular"})
            return decision
        def overlap(start, end):
            horizons.append((end-start)/60)
            return end-start >= 59*60
        with patch.object(r, "_sunrise_ready", return_value=True), \
             patch.object(r, "_saving_daylight", return_value=False), \
             patch.object(r, "_sunrise_response_minutes", return_value=60), \
             patch.object(r, "_saving_window_overlaps", side_effect=overlap), \
             patch.object(r, "_safe_model_prediction", side_effect=calculate):
            r.evaluate()
            self.assertEqual(calls, [False, True])
            self.assertGreater(horizons[0], 59)
            self.assertTrue(r.runtime_off_plan["sunrise_anticipated"])
            self.assertEqual(r._predictive_off_target(), r.controller.target)
            calls.clear()
            # Include the restart restoration path: changed weather invalidates its saving policy.
            r._restored_runtime_off_plan = True
            self.states[r.sunrise_weather_entity].state = "cloudy"
            r.evaluate()
            self.assertFalse(r.sunrise_control_active)
            self.assertEqual(calls, [False])
            self.assertEqual(r.runtime_off_plan["runtime_shutdown_limits"]["mode"], "regular")
            self.assertNotIn("sunrise_anticipated", r.runtime_off_plan)
            self.assertEqual(r._predictive_off_target(), r.controller.stop_target("auto"))

    # Weather-only installations must reevaluate on generic weather state changes.
    # Related: runtime.py async_start event subscriptions and predictive_off_control.py.
    async def test_solar_weather_events_without_workday_schedule(self):
        r = self.runtime
        r.sunrise_weather_entity = "weather.generic"
        self.write(r.sunrise_weather_entity, "clear-night")
        await r.async_start()
        self.assertFalse(r.workday_sensor)
        with patch.object(r, "evaluate") as evaluate:
            self.write(r.sunrise_weather_entity, "cloudy")
            evaluate.assert_called_once_with()

    # Drive a real learned reservation across sunrise using lag rather than the OFF timestamp.
    # Related: runtime.py, predictive_off_control.py, curve_learning.py, actuator.py.
    async def test_clear_night_learned_rise_stops_with_minimum_on_protection(self):
        import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.controller.mode, r.controller.target, r.sunrise_enabled = "auto", 20, True
        r.controller.settings = replace(r.controller.settings, minimum_on_time=3600, hot_tolerance=.5)
        r.actuator.changed_at = now - 3000
        r.sunrise_weather_entity = "weather.generic"
        self.write(r.sunrise_weather_entity, "clear-night", sample=False)
        self.write("sensor.room", "19.2", sample=False)
        r._next_sensor_check = 0
        model = CurveStandards()
        model.load_runtime_samples([(20, .5, 80), (40, 1.0, 80), (60, 1.5, 80)] * 5)
        r.curve_store = SimpleNamespace(model=model)
        r.curve_tracker.cycle = CurveCycle("clear-night", wall-3000, "THRESHOLD_START", "BALANCED",
                                          "WARM_HEATING", 19, 19.2, wall, wall+300)
        # The configured one-hour sunrise delay starts saving 20 minutes from now.
        rise = datetime.fromtimestamp(wall-2400, UTC)
        solar = SimpleNamespace(get_astral_event_date=lambda _, event, day:
                                rise + timedelta(hours=10 if event == "sunset" else 0))
        try:
            with patch.dict(sys.modules, {"homeassistant.helpers.sun": solar}), \
                 patch.object(r, "_sunrise_ready", return_value=True), \
                 patch.object(r, "_saving_daylight", return_value=False), \
                 patch.object(r, "_hybrid_peak", return_value=(None, 0)):
                r.evaluate()
                self.assertTrue(r.runtime_off_plan.get("sunrise_anticipated"))
                self.assertTrue(r.actuator.observed)
                self.assertTrue(r.decision.heating)
                # Check a separate reservation at the normal minimum, without retaining the 60-minute floor.
                r._clear_runtime_off_schedule(reason="TEST_NEXT_RESERVATION")
                r.controller.settings = replace(r.controller.settings, minimum_on_time=0)
                r.evaluate()
                self.assertLess(r.runtime_off_plan["planned_minutes"], 60)
                self.assertEqual(r.runtime_off_plan["runtime_shutdown_limits"]["mode"], "sunrise_saving")
                self.assertEqual(r.decision.state, "PREDICTIVE_OFF")
                await self.settle()
                self.assertFalse(r.actuator.observed)
                self.assertTrue(r.last_off_prediction["sunrise_anticipated"])
        finally:
            r.curve_store = None

    # Reprice before the actual daylight boundary and preserve the plan across decoding.
    # Related: runtime.py, predictive_off_control.py, storage.py.
    async def test_anticipated_sunrise_reprices_and_restores_reservation(self):
        import time
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan

        await self.start_heating()
        r = self.runtime
        r.controller.mode = "auto"
        r.sunrise_enabled = True
        decisions = []
        def forecast(model, decision, now):
            decisions.append(r.sunrise_control_active)
            minutes = 30 if r.sunrise_control_active else 60
            if r.runtime_off_plan is None:
                r._runtime_off_started_at = r.actuator.changed_at
                r._runtime_off_planned_at = now + minutes * 60
                r.runtime_off_plan = {"model": "runtime", "planned_minutes": minutes,
                                      "planned_off_at": time.time() + minutes * 60,
                                      "off_learning_source": "global", "outdoor_temperature": None}
            return decision
        with patch.object(r, "_sunrise_ready", return_value=True), \
             patch.object(r, "_saving_daylight", return_value=False), \
             patch.object(r, "_saving_window_overlaps", return_value=True), \
             patch.object(r, "_safe_model_prediction", side_effect=forecast):
            r.evaluate()
        self.assertEqual(decisions, [False, True])
        self.assertFalse(r.sunrise_saving_active)
        self.assertTrue(r.sunrise_control_active)
        self.assertEqual(r.runtime_off_plan["planned_minutes"], 30)
        self.assertTrue(_decode_runtime_off_plan(r.runtime_off_plan)["sunrise_anticipated"])
        # An extension consumed before the overlap remains consumed after repricing.
        r.runtime_off_plan = {"model": "runtime", "planned_minutes": 65,
                              "planned_off_at": time.time() + 3600, "off_learning_source": "global",
                              "outdoor_temperature": None, "original_planned_minutes": 60,
                              "extension_minutes": 5}
        r._runtime_off_started_at = r.actuator.changed_at
        r._runtime_off_planned_at = self.hass.loop.time() + 3600
        decisions.clear()
        with patch.object(r, "_sunrise_ready", return_value=True), \
             patch.object(r, "_saving_daylight", return_value=False), \
             patch.object(r, "_saving_window_overlaps", return_value=True), \
             patch.object(r, "_safe_model_prediction", side_effect=forecast):
            r.evaluate()
        self.assertEqual(decisions, [False, True])
        self.assertTrue(r.runtime_off_plan["sunrise_no_extension"])
        self.assertEqual(r.runtime_off_plan["sunrise_prior_extension"], 5)
        self.assertTrue(_decode_runtime_off_plan(r.runtime_off_plan)["sunrise_no_extension"])
        # If daylight begins before anticipation was possible, the same cap remains closed.
        r.runtime_off_plan = {"model": "runtime", "planned_minutes": 65,
                              "planned_off_at": time.time() + 3600, "off_learning_source": "global",
                              "outdoor_temperature": None, "original_planned_minutes": 60,
                              "extension_minutes": 5, "runtime_shutdown_limits": {"mode": "regular"}}
        r._runtime_off_started_at = r.actuator.changed_at
        r._runtime_off_planned_at = self.hass.loop.time() + 3600
        with patch.object(r, "_sunrise_ready", return_value=True), \
             patch.object(r, "_saving_daylight", return_value=True), \
             patch.object(r, "_safe_model_prediction", side_effect=forecast):
            r.evaluate()
        self.assertTrue(r.sunrise_saving_active)
        self.assertTrue(r.runtime_off_plan["sunrise_no_extension"])
        self.assertNotIn("sunrise_anticipated", r.runtime_off_plan)
        self.assertTrue(_decode_runtime_off_plan(r.runtime_off_plan)["sunrise_no_extension"])

    # Restore displayed state as well as the reservation when repricing fails; related: runtime.py.
    async def test_failed_sunrise_reprice_restores_diagnostics(self):
        import time
        await self.start_heating()
        r = self.runtime
        r.controller.mode, r.sunrise_enabled = "auto", True
        def calculate(model, decision, now):
            if r.sunrise_control_active:
                r.heating_prediction_info = {"model":"broken"}
                r.hybrid_control_support = {"action":"broken"}
                r.morning_plan = {"status":"broken"}
                return None
            r._runtime_off_started_at = r.actuator.changed_at
            r._runtime_off_planned_at = now + 3600
            r.runtime_off_plan = {"model":"runtime", "planned_minutes":60, "planned_off_at":time.time()+3600}
            r.heating_prediction_info = {"model":"runtime"}
            r.hybrid_control_support = {"action":"keep_plan"}
            return decision
        with patch.object(r, "_sunrise_ready", return_value=True), \
             patch.object(r, "_saving_daylight", return_value=False), \
             patch.object(r, "_saving_window_overlaps", return_value=True), \
             patch.object(r, "_safe_model_prediction", side_effect=calculate):
            r.evaluate()
        self.assertEqual(r.runtime_off_plan["planned_minutes"],60)
        self.assertEqual(r.heating_prediction_info,{"model":"runtime"})
        self.assertEqual({key: value for key, value in r.hybrid_control_support.items()
                          if key != "extension_history"}, {"action":"keep_plan"})
        self.assertNotEqual(r.hybrid_control_support["extension_history"]["reviews"][-1]["status"], "applied")
        self.assertNotEqual(r.morning_plan.get("status"),"broken")

    # Preserve general-stop diagnostics without using them for feedback. Related: storage.py, panel.js.
    async def test_base_stop_diagnostic_is_retained_without_feedback(self):
        from custom_components.adaptive_floor_heating.storage import decode_state
        await self.start_heating()
        r = self.runtime
        r.controller.mode = "auto"
        r.controller.settings = replace(r.controller.settings, minimum_on_time=0)
        self.write("sensor.room", "21", sample=False)
        r._next_sensor_check = 0
        before = dict(r.prediction_bias)
        # A stale reservation must not become the thermostat stop's control prediction.
        import time
        r.runtime_off_plan = {"planned_minutes":60, "planned_off_at":time.time()+3600,
            "stop_forecast":{"model":"curve", "predicted_peak":20.2, "generated_at":time.time()-600,
                "off_control":{"action":"plan_off", "comparable_cycles":12,
                    "planned_minutes":60,"forecast_available":True}}}
        r._runtime_off_started_at = r.actuator.changed_at
        r._runtime_off_planned_at = self.hass.loop.time()+3600
        with patch.object(r, "_hybrid_peak", return_value=({"predicted_peak": 21.4}, 12)):
            r.evaluate()
            await self.settle()
        record = r.last_off_prediction
        self.assertEqual(record["predictions"], {})
        self.assertEqual(record["off_control"]["action"], "base_control")
        self.assertEqual(record["diagnostic_forecast"]["predicted_peak"], 21.4)
        self.assertEqual(record["diagnostic_forecast"]["source"], "stop_decision")
        self.assertEqual(decode_state(r.snapshot())["last_off_prediction"], record)
        r._record_peak_comparison(21.3, record["off_at"], record["off_at"] + 60)
        self.assertEqual(r.last_peak_comparison["predictions"], {})
        self.assertEqual(r.last_peak_comparison["diagnostic_forecast"]["predicted_peak"], 21.4)
        self.assertEqual(r.prediction_bias, before)
        self.assertEqual(decode_state(r.snapshot())["last_peak_comparison"], r.last_peak_comparison)

    # Disabling saving invalidates an extended reservation while retaining consumed allowance.
    # Related: runtime.py, storage.py, predictive_off_control.py.
    async def test_disabling_sunrise_reprices_extended_plan(self):
        import time
        from custom_components.adaptive_floor_heating.storage import decode_state
        await self.start_heating()
        r = self.runtime
        r.controller.mode, r.sunrise_enabled = "auto", True
        r.runtime_off_plan = {"model":"runtime", "planned_minutes":32,
            "original_planned_minutes":30, "extension_minutes":2, "sunrise_prior_extension":1,
            "planned_off_at":time.time()+1800, "sunrise_anticipated":True,
            "runtime_shutdown_limits":{"mode":"sunrise_saving"}}
        r._runtime_off_started_at = r.actuator.changed_at
        r._runtime_off_planned_at = self.hass.loop.time()+1800
        r._restored_runtime_off_plan = True
        r.set_sunrise_schedule(enabled=False)
        self.assertIsNone(r.runtime_off_plan)
        self.assertFalse(r.sunrise_control_active)
        self.assertEqual(r._reprice_extension_spent,3)
        self.assertEqual(decode_state(r.snapshot())["operating_state"]["reprice_extension_spent"],3)

    # Preserve the applied daylight target for a thermostat stop; related: runtime.py, curve_tracker.py.
    async def test_daylight_base_stop_keeps_learning_target(self):
        await self.start_heating()
        r = self.runtime
        r.controller.mode, r.controller.target, r.sunrise_enabled = "auto", 23, True
        r.controller.settings = replace(r.controller.settings, hot_tolerance=.5, minimum_on_time=0)
        with patch.object(r, "_saving_daylight", return_value=True), \
             patch.object(r, "_sunrise_ready", return_value=True), \
             patch.object(r, "_sunrise_response_minutes", return_value=None), \
             patch.object(r, "_hybrid_peak", return_value=({"predicted_peak":23.6},12)):
            self.write("sensor.room", "23.1")
            await self.settle()
        self.assertEqual(r.curve_tracker.cycle.target_peak_temperature, 23)
        self.assertTrue(r.curve_tracker.cycle.sunrise_saving)
        self.assertEqual(r.last_off_prediction["diagnostic_forecast"]["target"], 23)

    # Exercise the real runtime model when the ordinary reservation spans sunrise.
    # Related: predictive_off_control.py, storage.py.
    async def test_anticipated_sunrise_uses_lower_real_runtime_target(self):
        import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.controller.mode = "auto"
        r.controller.target = 20
        r.controller.settings = replace(r.controller.settings, minimum_on_time=0, hot_tolerance=.5)
        r.actuator.changed_at = now - 3000
        r.sunrise_enabled = True
        self.write("sensor.room", "19.2", sample=False)
        r._next_sensor_check = 0
        model = CurveStandards()
        model.load_runtime_samples([(20, .5), (40, 1.0), (60, 1.5)] * 5)
        r.curve_store = SimpleNamespace(model=model)
        r.curve_tracker.cycle = CurveCycle("anticipated", wall-3000, "THRESHOLD_START", "BALANCED",
                                          "WARM_HEATING", 19, 19.2, wall, wall+300)
        try:
            with patch.object(r, "_sunrise_ready", return_value=True), \
                 patch.object(r, "_saving_daylight", return_value=False), \
                 patch.object(r, "_saving_window_overlaps", return_value=True), \
                 patch.object(r, "_hybrid_peak", return_value=(None, 0)):
                r.evaluate()
                self.assertTrue(r.runtime_off_plan["sunrise_anticipated"])
                self.assertEqual(r.runtime_off_plan["runtime_shutdown_limits"]["mode"], "sunrise_saving")
                self.assertLess(r.runtime_off_plan["planned_minutes"], 60)
                self.assertFalse(r.sunrise_saving_active)
                self.assertEqual(r.decision.state, "PREDICTIVE_OFF")
                await self.settle()
                self.assertFalse(r.actuator.observed)
                self.assertTrue(r.last_off_prediction["sunrise_anticipated"])
                self.assertFalse(r.last_off_prediction["sunrise_daylight_at_decision"])
        finally:
            r.curve_store = None

    async def test_sunrise_saving_applies_daylight_stop_targets(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards

        await self.runtime.async_start()
        model = CurveStandards()
        model.load_runtime_samples([(20, .5), (40, 1.0)] * 5)
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.mode = "auto"
        self.runtime.controller.settings = replace(self.runtime.controller.settings, sunrise_delay_minutes=0, sunset_advance_minutes=0)
        self.runtime.set_sunrise_schedule(enabled=True)
        controller = self.runtime.controller
        with patch.object(controller, "decide", wraps=controller.decide) as decide:
            self.write("sun.sun", "above_horizon")
            self.assertTrue(self.runtime.sunrise_saving_active)
            self.assertEqual(self.runtime._predictive_off_target(), controller.target)
            self.assertEqual(decide.call_args.kwargs["heating_stop_target"], controller.target)
            self.write("sun.sun", "below_horizon")
            self.assertFalse(self.runtime.sunrise_saving_active)
            self.assertEqual(self.runtime._predictive_off_target(), controller.target + controller.settings.hot_tolerance)
            self.assertIsNone(decide.call_args.kwargs["heating_stop_target"])
            self.write("sun.sun", "above_horizon")
            self.runtime.set_sunrise_schedule(enabled=False)
            self.assertFalse(self.runtime.sunrise_saving_active)
            self.assertIsNone(decide.call_args.kwargs["heating_stop_target"])

    # Freeze the daylight decision across delayed OFF confirmation. Related: runtime.py.
    async def test_sunrise_off_confirmation_across_sunset(self):
        excluded = True
        from datetime import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample

        await self.start_heating()
        now = self.hass.loop.time()
        wall = datetime(2026, 1, 1, 5, 59, 59, tzinfo=UTC).timestamp()
        model = CurveStandards()
        self.runtime.outdoor_sensor = "sensor.outdoor"
        self.write("sensor.outdoor", "5", {"unit_of_measurement": "°C", "device_class": "temperature"})
        self.runtime._sensor_samples["sensor.outdoor"] = self.states["sensor.outdoor"]
        model.load_runtime_samples([(20, .5), (25, .7), (45, 1.3)] * 4)
        model.peak_samples = [sample(19, 19.8, 20.1, minutes, 5, wall-10000-i)
            for i, minutes in enumerate((25, 26, 34, 35))]
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.mode = "auto"
        self.runtime.actuator.changed_at = now - 1800
        tracker = self.runtime.curve_tracker
        tracker.cycle = CurveCycle("sunrise", wall-1800, "THRESHOLD_START", "BALANCED",
                                   "WARM_HEATING", 19, 19.8, wall, wall+300)
        self.confirm_commands = False
        self.write("sensor.room", "19.8")
        self.runtime.controller.settings = replace(self.runtime.controller.settings, sunrise_delay_minutes=0, sunset_advance_minutes=0)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall) as clock:
            self.write("sun.sun", "above_horizon")
            self.runtime.set_sunrise_schedule(enabled=True)
            await self.settle()
            self.assertEqual(self.runtime.decision.state, "PREDICTIVE_OFF")
            entity = self.climate.AdaptiveFloorHeatingClimate(self.entry, self.runtime)
            self.assertTrue(entity.extra_state_attributes["sunrise_saving_enabled"])
            self.assertTrue(entity.extra_state_attributes["sunrise_saving_active"])
            self.assertIs(self.runtime.actuator.pending, False)
            clock.return_value = wall + 2
            self.write("sun.sun", "below_horizon")
            self.assertFalse(entity.extra_state_attributes["sunrise_saving_active"])
            self.write("switch.heater", "off")
            await self.settle()
            self.assertEqual(tracker.cycle.sunrise_saving, excluded)
            self.assertEqual(tracker.cycle.target_peak_temperature, 20)
            self.assertEqual(tracker.cycle.off_setpoint, 20)
            self.assertEqual(tracker.cycle.off_stop_tolerance, self.runtime.controller.settings.hot_tolerance)
            if excluded:
                self.assertEqual(tracker.cycle.sunrise_prediction["off_model"], "hybrid")
                self.assertAlmostEqual(tracker.cycle.sunrise_prediction["predicted_peak"], 20.1)
            else:
                self.assertIsNone(tracker.cycle.sunrise_prediction)
            self.assertEqual(self.runtime.last_off_prediction["off_model"], "hybrid")
            self.assertEqual(self.runtime.last_off_prediction["decision_target"], 20)
            self.assertAlmostEqual(self.runtime.last_off_prediction["predictions"]["curve"], 20.1)
            off_at = tracker.cycle.off_at
            before = self.runtime.snapshot()
            self.runtime._record_peak_comparison(20.2, off_at, off_at+600)
            after = self.runtime.snapshot()
            self.assertEqual(after["last_peak_comparison"].get("sunrise_saving", False), excluded)
            for key in ("prediction_bias", "prediction_errors"):
                self.assertEqual(after[key], before[key])
            if excluded:
                self.assertEqual(after["hybrid_feedback"], before["hybrid_feedback"])
            else:
                self.assertAlmostEqual(after["hybrid_feedback"]["bias"], 0)
        self.runtime.curve_store = None

    # A model transition must not reset the extension budget; related: runtime.py.
    async def test_sunrise_transition_preserves_initial_reservation(self):
        from datetime import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards

        await self.start_heating()
        self.runtime.controller.mode = "auto"
        now = self.hass.loop.time()
        wall = datetime(2026, 1, 1, 4, 59, 59, tzinfo=UTC).timestamp()
        model = CurveStandards()
        model.load_runtime_samples([(15, .3), (20, .5), (40, 1.5), (60, 2.0)] * 3)
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.actuator.changed_at = now - 1200
        self.runtime.curve_tracker.cycle = CurveCycle(
            "runtime-sunrise", wall-1200, "THRESHOLD_START", "BALANCED",
            "WARM_HEATING", 19, 19.2, wall, wall+300,
        )
        self.runtime.controller.settings = replace(self.runtime.controller.settings, sunrise_delay_minutes=0, sunset_advance_minutes=0)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall) as clock:
            self.write("sensor.room", "19.2")
            self.runtime.set_sunrise_schedule(enabled=True)
            initial = self.runtime._runtime_off_planned_at
            self.assertEqual(self.runtime.active_off_model, "runtime")
            self.assertIsNotNone(initial)
            clock.return_value = wall + 2
            self.write("sun.sun", "above_horizon")
            self.assertEqual(self.runtime._predictive_off_target(), 20)
            self.assertEqual(self.runtime.active_off_model, "runtime")
            self.assertLessEqual(self.runtime._runtime_off_planned_at, initial)
        self.runtime.curve_store = None

    # Verify legacy weather-free rows still reserve a cutoff without old error bias.
    async def test_runtime_uses_uncorrected_global_curve_for_legacy_samples(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards

        await self.start_heating()
        now, wall = self.hass.loop.time(), datetime.now(UTC).timestamp()
        model = CurveStandards()
        model.load_runtime_samples([(15, .3), (20, .5), (40, 1.5), (60, 2)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.temperature = 19.2
        self.runtime.actuator.changed_at = now - 1200
        cycle = CurveCycle("global", wall-1200, "THRESHOLD_START", "BALANCED",
                           "WARM_HEATING", 19, 19.2, wall, wall+300, outdoor_temperature=12,
                           heating_outdoor_reports=[(wall-1200, 12, wall+300)])
        self.runtime.curve_tracker.cycle = cycle
        decision = Decision(True, "HEATING")
        try:
            self.runtime.prediction_bias["curve"] = -.25
            self.runtime._apply_runtime_off(decision, now, False, 20.5, 19.2, cycle, model)
            self.assertFalse(self.runtime.off_prediction["outdoor_conditioned"])
            self.assertAlmostEqual(self.runtime.runtime_off_plan["planned_minutes"], 40)
            self.runtime.last_off_prediction = {"off_at": wall, "predictions": {"curve": 20.5}}
            self.runtime._record_peak_comparison(20.5, wall, None)
            self.assertEqual(self.runtime.prediction_bias["curve"], -.25)
        finally:
            self.runtime.curve_store = None

    async def test_peak_observation_hours_update_active_observers(self):
        self.runtime.curve_store = SimpleNamespace(
            max_peak_wait_minutes=360,
            model=SimpleNamespace(max_peak_wait_minutes=360),
            sunrise_runtime_model=SimpleNamespace(max_peak_wait_minutes=360),
        )
        self.runtime.set_peak_observation_hours(8)
        self.assertEqual(self.runtime.controller.settings.peak_observation_hours, 8)
        self.assertEqual(self.runtime.observation.max_peak_wait_seconds, 8 * 3600)
        self.assertEqual(self.runtime.curve_tracker.max_peak_wait_seconds, 8 * 3600)
        self.assertEqual(self.runtime.curve_store.max_peak_wait_minutes, 480)
        self.assertEqual(self.runtime.curve_store.model.max_peak_wait_minutes, 480)
        self.assertEqual(self.runtime.curve_store.sunrise_runtime_model.max_peak_wait_minutes, 480)
        self.runtime.set_peak_observation_hours(2)
        self.assertEqual(self.runtime.curve_store.model.max_peak_wait_minutes, 120)
        self.assertEqual(self.runtime.curve_store.sunrise_runtime_model.max_peak_wait_minutes, 120)
        with self.assertRaises(ValueError):
            self.runtime.set_peak_observation_hours(13)

    def new_entry(self, entry_id):
        return SimpleNamespace(
            entry_id=entry_id, title="Test thermostat", options={"minimum_on_time": 0, "minimum_off_time": 0},
            data={"mode": "standalone", "heater": "switch.heater", "temperature_sensor": "sensor.room"},
            runtime_data=None, async_on_unload=lambda fn: None,
            add_update_listener=lambda fn: (lambda: None),
        )

    # Observation settings must never dispatch heating. Related: runtime.py, storage.py.
    async def test_departure_clock_is_read_only_for_heating(self):
        from datetime import time
        from unittest.mock import patch
        from custom_components.adaptive_floor_heating.storage import decode_state
        runtime = self.make_runtime()
        with patch.object(runtime.actuator, "request") as command:
            runtime.set_departure_time(time(8, 15))
            command.assert_not_called()
        self.assertEqual(decode_state(runtime.snapshot())["departure_time"], "08:15:00")

    def make_runtime(self, settings=None):
        self.hass.saved.setdefault("adaptive_floor_heating.one.runtime", {
            "schema_version": 1, "target": 20, "mode": "off", "faults": [], "preset": "home",
        })
        runtime = HeatingRuntime(self.hass, self.entry, settings or Settings(minimum_on_time=0, minimum_off_time=0))
        runtime.actuator._timeout = 0.01
        runtime.actuator._retry_delays = (0, 0)
        return runtime

    def seed_off_response(self, now, temperature, rise=1.0):
        """Create real learned OFF conditions and a comparable live ON history."""
        from custom_components.adaptive_floor_heating.history import CompletedCycle, TemperatureSample
        for _ in range(8):
            self.runtime.thermal_model.add_cycle(CompletedCycle(
                10, rise, 30, 1.0, response_curve=((0, 0), (10, 1/6), (20, 1/3), (30, 0.5)),
                coast_curve=((0, 0), (10, 0.4), (30, 1)), heating_duration_minutes=30,
                slope_at_off=1.0,
            ))
        observation = self.runtime.observation
        observation.heater_state = True
        observation.heating_started = now - 1800
        observation._on_start_temperature = temperature - 0.5
        observation._on_samples = [TemperatureSample(now - 1800, temperature - 0.5),
                                   TemperatureSample(now - 900, temperature - 0.25),
                                   TemperatureSample(now, temperature)]
        observation.history.clear()
        # Isolate cutoff policy with an evenly reported rise; held-state regression is tested separately.
        for elapsed in range(0, 1801, 300):
            observation.history.add(now - 1800 + elapsed, temperature - .5 + elapsed / 3600)

    def write(self, entity_id, value, attributes=None, *, sample=True):
        previous = self.states.get(entity_id)
        if attributes is None:
            attributes = previous.attributes if previous else {}
        self.report_time += timedelta(seconds=1)
        last_changed = (datetime.now(UTC) if previous is None or previous.state != value
                        else previous.last_changed)
        state = SimpleNamespace(state=value, attributes=attributes, last_reported=self.report_time,
                                 last_changed=last_changed)
        self.states[entity_id] = state
        kind = "state_reported" if previous and previous.state == value and previous.attributes == attributes else "state_changed"
        self.hass.bus.fire(kind, {"entity_id": entity_id, "new_state": state, "old_state": previous})
        # Other runtime tests inject sensor readings at a check boundary; see runtime.py.
        if sample:
            entry = getattr(self, "entry", None)
            for runtime in {getattr(self, "runtime", None), getattr(entry, "runtime_data", None)} - {None}:
                if runtime.started and entity_id == runtime.sensor:
                    runtime._next_sensor_check = self.hass.loop.time()
                    runtime.evaluate()

    async def call(self, domain, action, data, blocking):
        self.calls.append((domain, action, data["entity_id"]))
        if self.confirm_commands:
            entity_ids = data["entity_id"]
            for entity_id in entity_ids if isinstance(entity_ids, list) else [entity_ids]:
                self.write(entity_id, "on" if action == "turn_on" else "off")

    async def settle(self):
        for _ in range(12):
            await asyncio.sleep(0)

    async def forward(self, entry, platforms):
        for platform in platforms:
            if platform == "climate":
                entity = self.climate.AdaptiveFloorHeatingClimate(entry, entry.runtime_data)
                entity.hass = self.hass
                self.entities.append(entity)
                await entity.async_added_to_hass()
            if platform == "sensor":
                await self.sensor.async_setup_entry(self.hass, entry, self.sensor_entities.extend)
                for entity in self.sensor_entities:
                    entity.hass = self.hass
                    await entity.async_added_to_hass()
            if platform == "binary_sensor":
                entities = []
                await self.binary_sensor.async_setup_entry(self.hass, entry, entities.extend)
                self.binary_sensor_entities.extend(entities)
                for entity in entities:
                    entity.hass = self.hass
                    await entity.async_added_to_hass()
            if platform == "button":
                buttons = []
                await self.button.async_setup_entry(self.hass, entry, buttons.extend)
                self.buttons.extend(buttons)
                for entity in buttons:
                    entity.hass = self.hass
                    await entity.async_added_to_hass()

    async def unload(self, entry, platforms):
        for entity in self.entities:
            await entity.async_will_remove_from_hass()
        self.entities.clear()
        for entity in self.sensor_entities:
            await entity.async_will_remove_from_hass()
        self.sensor_entities.clear()
        for entity in self.binary_sensor_entities:
            await entity.async_will_remove_from_hass()
        self.binary_sensor_entities.clear()
        for entity in self.buttons:
            await entity.async_will_remove_from_hass()
        self.buttons.clear()
        return True

    async def asyncTearDown(self):
        await self._close_fixture()

    # Stop the active fixture between cases and at teardown. Related: runtime.py.
    async def _close_fixture(self):
        self.confirm_commands = True
        runtimes = {self.runtime}
        if self.entry.runtime_data:
            runtimes.add(self.entry.runtime_data)
        for runtime in runtimes:
            await runtime.async_stop()
            await runtime._close()

    async def start_heating(self):
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("heat")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    # Freeze only a confirmed local ON and retry diagnostic writes independently of actuation.
    # Related: natural_cooling.py, curve_storage.py, storage.py.
    async def test_natural_cooling_confirmed_on_and_retry(self):
        import time
        from test_natural_cooling import observer
        await self.runtime.async_start()
        r=self.runtime
        # Keep manual confirmation inside a test-local deadline on Windows; related: actuator.py, runtime.py.
        r.actuator._timeout=1
        at=datetime.now(UTC).replace(hour=16,minute=0,second=0,microsecond=0).timestamp()
        r.natural_cooling=observer(at)
        self.confirm_commands=False
        with patch("custom_components.adaptive_floor_heating.runtime.time.time",return_value=at):
            self.report_time=datetime.fromtimestamp(at-10,UTC)
            self.write("sensor.room","18")
            r.set_mode("heat")
            await self.settle()
            self.assertEqual(r.natural_cooling.pending,[])
            self.assertIs(r.actuator.pending,True)
            self.assertTrue(r.actuator.busy)
            self.assertNotIn("actuation_fault",r.controller.faults)
            self.assertEqual(self.calls[-1],("switch","turn_on","switch.heater"))
            # Exercise the real freeze path rather than an external ON; related: natural_cooling.py.
            with patch.object(r.natural_cooling,"freeze",wraps=r.natural_cooling.freeze) as freeze_record:
                self.write("switch.heater","on")
                await self.settle()
                freeze_record.assert_called_once()
        self.assertTrue(r.actuator.observed)
        self.assertNotIn("external_override",r.controller.faults)
        self.assertEqual(len(r.natural_cooling.pending),1)
        row=r.natural_cooling.pending[0]
        self.assertEqual(row["confirmed_at"],at)
        self.assertFalse(row["prediction_applied"])
        self.assertEqual(len(row["points"]),13)
        self.assertEqual(row["status"],"complete")
        saved=AsyncMock(side_effect=OSError("diagnostic storage unavailable"))
        r.curve_store=SimpleNamespace(save_natural_cooling=saved)
        try:
            with self.assertLogs("custom_components.adaptive_floor_heating.runtime",level="WARNING"):
                r._flush_natural_cooling()
                await asyncio.gather(*tuple(r._curve_tasks))
            self.assertEqual(len(r.natural_cooling.pending),1)
            self.assertTrue(r.actuator.observed)
            saved.side_effect=None
            r._flush_natural_cooling()
            await asyncio.gather(*tuple(r._curve_tasks))
            self.assertEqual(r.natural_cooling.pending,[])
            self.assertEqual(saved.await_count,2)
        finally:
            r.curve_store=None

    # Both the active tracker and detached observers exclude natural cooling. Related: natural_cooling.py.
    def test_natural_cooling_overlap_includes_residual_tail_and_below_target(self):
        r=self.runtime
        tracker=r.curve_tracker
        self.assertFalse(r._natural_cooling_overlap())
        tracker.cycle=SimpleNamespace(off_at=100,peak_at=None)
        self.assertTrue(r._natural_cooling_overlap())
        tracker.cycle=None
        tracker._cooling_tail=SimpleNamespace(cycle=SimpleNamespace(off_at=100))
        self.assertTrue(r._natural_cooling_overlap())
        tracker._cooling_tail=SimpleNamespace(cycle=None,_below_target_cooling=object())
        self.assertTrue(r._natural_cooling_overlap())
        tracker._cooling_tail=None
        tracker._below_target_cooling=object()
        self.assertTrue(r._natural_cooling_overlap())
        tracker._below_target_cooling=None

    # Confirm real overlap rejection before tracker replacement; related: runtime.py, natural_cooling.py, actuator.py.
    async def test_natural_cooling_overlap_is_checked_before_on_replaces_tracker(self):
        import time
        from test_natural_cooling import observer
        await self.runtime.async_start()
        r=self.runtime
        r.actuator._timeout=1
        at=datetime.now(UTC).replace(hour=16,minute=0,second=0,microsecond=0).timestamp()
        r.natural_cooling=observer(at)
        self.confirm_commands=False
        with patch("custom_components.adaptive_floor_heating.runtime.time.time",return_value=at):
            self.report_time=datetime.fromtimestamp(at-10,UTC)
            self.write("sensor.room","18")
            r.set_mode("heat")
            await self.settle()
            self.assertIs(r.actuator.pending,True)
            self.assertTrue(r.actuator.busy)
            self.assertNotIn("actuation_fault",r.controller.faults)
            self.assertEqual(self.calls[-1],("switch","turn_on","switch.heater"))
            # switch() removes the old observer: the exclusion must have been captured beforehand.
            active={"value":True}
            original=r.curve_tracker.switch
            def switch(*args,**kwargs):
                overlap.assert_called()
                result=original(*args,**kwargs)
                active["value"]=False
                return result
            with patch.object(r,"_natural_cooling_overlap",side_effect=lambda:active["value"]) as overlap, \
                    patch.object(r.curve_tracker,"switch",side_effect=switch) as tracker_switch, \
                    patch.object(r.natural_cooling,"freeze",wraps=r.natural_cooling.freeze) as freeze_record:
                self.write("switch.heater","on")
                await self.settle()
                tracker_switch.assert_called_once()
                freeze_record.assert_called_once()
                self.assertFalse(active["value"])
        self.assertTrue(r.actuator.observed)
        self.assertNotIn("external_override",r.controller.faults)
        self.assertEqual(r.natural_cooling.pending,[])

    # Exercise the HA button, queued writes, and persistence across reload; related: button.py, storage.py.
    async def test_learning_reset_button_clears_only_its_entry_and_drains_writes(self):
        import tempfile
        from pathlib import Path
        from homeassistant.exceptions import ServiceValidationError
        from custom_components.adaptive_floor_heating.curve_learning import CurveResult
        from custom_components.adaptive_floor_heating.curve_storage import CurveStore
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        with tempfile.TemporaryDirectory() as folder:
            self.hass.config = SimpleNamespace(path=lambda *parts: str(Path(folder).joinpath(*parts)))
            self.write("sensor.room", "25")
            await self.integration.async_setup_entry(self.hass, self.entry)
            runtime = self.entry.runtime_data
            button, = self.buttons
            self.assertEqual(button.entity_id, "button.adaptive_heating_climate_learning_reset")
            self.assertTrue(button.available)
            runtime.set_target(22.5)
            runtime.set_mode("auto")
            runtime.set_prediction_mode("comfort")
            runtime.prediction_bias["curve"] = .2
            runtime.thermal_model.add_cycle(CompletedCycle(20, .5, 35, .4))
            runtime.learning_store.schedule(runtime.thermal_model.snapshot())
            from time import time
            wall = time()
            result = CurveResult("before", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                                 "PEAK_CONFIRMED", "ECO", wall-3600, wall-1800, wall-300, wall, {0: .1, 1: .1}, .5,
                                 None, start_temperature=22, off_temperature=22.5, peak_temperature=23,
                                 target_peak_temperature=23.5, observed_peak_temperature=23)
            await runtime.curve_store.save(result, {"off_at": result.off_at, "actual_peak": 23,
                                                   "predictions": {"curve": 23.5}})
            self.assertEqual((await runtime.curve_store.read_cycles())["accuracy"]["count"], 1)
            other = CurveStore(self.hass, "another-entry")
            await other.open()
            await other.save(result)

            runtime.actuator.observed = True
            with self.assertRaises(ServiceValidationError):
                await button.async_press()
            runtime.actuator.observed = False
            runtime.actuator.pending = True
            with self.assertRaises(ServiceValidationError):
                await button.async_press()
            runtime.actuator.pending = None

            release = asyncio.Event()
            async def save_queued_cycle():
                from dataclasses import replace
                await release.wait()
                await runtime.curve_store.save(replace(result, cycle_id="queued"))
            queued = asyncio.create_task(save_queued_cycle())
            runtime._curve_tasks.add(queued)
            queued.add_done_callback(runtime._curve_tasks.discard)
            press = asyncio.create_task(button.async_press())
            await self.settle()
            self.assertFalse(button.available)
            with self.assertRaises(ServiceValidationError):
                await button.async_press()
            release.set()
            await press
            saved = await runtime.curve_store.read_cycles()
            self.assertEqual(saved["total"], 0)
            self.assertEqual(saved["accuracy"]["count"], 0)
            self.assertEqual(runtime.curve_store.model.shortfall_samples, [])
            self.assertEqual(runtime.curve_store.model.runtime_samples, [])
            self.assertEqual((await other.read_cycles())["total"], 1)
            self.assertIsNone(await runtime.learning_store.load())
            self.assertEqual(runtime.prediction_bias["curve"], 0)
            self.assertFalse(runtime.snapshot()["learning_reset_pending"])
            self.assertEqual((runtime.controller.target, runtime.controller.mode, runtime.prediction_mode),
                             (22.5, "auto", "comfort"))
            self.assertEqual(self.calls, [])
            self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
            await self.integration.async_setup_entry(self.hass, self.entry)
            self.assertEqual((await self.entry.runtime_data.curve_store.read_cycles())["total"], 0)
            self.assertEqual(self.entry.runtime_data.controller.target, 22.5)
            self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))

    async def test_pending_learning_reset_completes_on_startup(self):
        await self.runtime.async_start()
        self.runtime.prediction_bias["curve"] = .3
        with patch.object(self.runtime.learning_store, "remove", side_effect=OSError("interrupted")):
            with self.assertLogs(level="ERROR"), self.assertRaises(OSError):
                await self.runtime.async_reset_learning()
        self.assertTrue((await self.runtime.store.load())["learning_reset_pending"])
        await self.runtime.async_stop()
        await self.runtime.async_start()
        self.assertFalse((await self.runtime.store.load())["learning_reset_pending"])
        self.assertEqual(self.runtime.prediction_bias["curve"], 0)

    async def test_initial_off_then_heat_and_temperature_cutoff(self):
        await self.runtime.async_start()
        await self.settle()
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.runtime.controller.last_report)
        self.assertEqual(self.runtime.controller.temperature, 18)
        self.write("sensor.room", "18")
        self.runtime.set_mode("heat")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.write("sensor.room", "20.0")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertFalse(self.runtime.controller.faults)
        self.assertEqual(self.runtime.curve_tracker.cycle.off_stop_tolerance,
                         self.runtime.controller.settings.heat_hot_tolerance)

    async def test_same_temperature_report_is_consumed(self):
        await self.runtime.async_start()
        first = self.runtime.controller.last_report
        self.assertIsNotNone(first)
        self.write("sensor.room", "18")
        await asyncio.sleep(0)
        self.write("sensor.room", "18")
        self.assertGreater(self.runtime.controller.last_report, first)

    async def test_existing_restored_temperature_makes_climate_available(self):
        self.states["sensor.room"].attributes["restored"] = True
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.assertEqual(self.entities[0]._attr_temperature_unit, "°C")
        self.assertEqual(self.entities[0].current_temperature, 18)
        self.assertTrue(self.entities[0].available)

    # Exercise the native API without overriding deprecated names; related: climate.py.
    async def test_climate_uses_native_temperatures_when_supported(self):
        class NativeClimateEntity(FakeClimateEntity):
            @property
            def native_temperature_unit(self):
                return self._attr_native_temperature_unit

        spec = self.climate.__spec__
        climate = importlib.util.module_from_spec(spec)
        with patch("homeassistant.components.climate.ClimateEntity", NativeClimateEntity):
            spec.loader.exec_module(climate)

        entity = climate.AdaptiveFloorHeatingClimate(self.entry, self.runtime)
        await self.runtime.async_start()
        self.assertEqual(entity.native_temperature_unit, "°C")
        self.assertEqual(entity.native_current_temperature, 18)
        await entity.async_set_temperature(temperature=22)
        self.assertEqual(entity.native_target_temperature, 22)
        for name in ("_attr_temperature_unit", "current_temperature", "target_temperature"):
            self.assertNotIn(name, vars(type(entity)))

    async def test_unavailable_initial_temperature_keeps_climate_unavailable(self):
        attrs = {"device_class": "temperature", "unit_of_measurement": "°C"}
        for invalid in ("unknown", "unavailable"):
            self.assertIsNone(self.runtime._temperature(SimpleNamespace(state=invalid, attributes=attrs)))
        self.write("sensor.room", "unavailable")
        await self.integration.async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        self.assertFalse(runtime.controller.sensor_fault)
        self.assertEqual(runtime.startup_status, "waiting_for_sensor")
        # Once the startup settle window expires, strict unavailability rules apply.
        runtime._startup_settle_until = self.hass.loop.time()
        runtime.evaluate()
        self.assertFalse(self.entities[0].available)
        self.assertTrue(runtime.controller.sensor_fault)

    async def test_concurrent_entity_starts_subscribe_only_once(self):
        original_load = self.runtime.store.load

        async def delayed_load(**kwargs):
            await asyncio.sleep(0)
            return await original_load(**kwargs)

        self.runtime.store.load = delayed_load
        await asyncio.gather(self.runtime.async_start(), self.runtime.async_start())
        self.assertEqual(len(self.hass.bus.listeners), 3)
        self.assertTrue(self.runtime.started)

    async def test_unchanged_sensor_is_learned_once_per_check(self):
        await self.runtime.async_start()
        reported_listener = next(
            item for item in self.hass.bus.listeners if item[0] == "state_reported"
        )
        self.assertEqual(len(reported_listener), 3)
        self.write("sensor.room", "18", sample=False)
        self.assertEqual(len(self.runtime.observation.history.samples), 0)
        self.runtime._read_current_temperature(self.runtime._next_sensor_check)
        self.assertEqual(len(self.runtime.observation.history.samples), 1)

    async def test_temperature_report_time_is_observation_data_not_a_sensor(self):
        await self.integration.async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        initial_report = runtime.temperature_last_reported
        self.assertEqual(initial_report, self.states["sensor.room"].last_reported)
        self.write("sensor.room", "18")
        self.assertGreater(runtime.temperature_last_reported, initial_report)
        self.assertEqual(runtime.temperature_last_reported, self.states["sensor.room"].last_reported)
        self.assertNotIn("temperature_last_reported", {
            entity.entity_description.key for entity in self.sensor_entities
        })

    async def test_sensor_report_gap_preserves_observation_history(self):
        self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=0, sensor_timeout=0.02))
        await self.start_heating()
        await self.integration.async_setup_entry(self.hass, self.entry)
        await asyncio.sleep(0.04)
        await self.settle()
        self.assertFalse(self.runtime.controller.sensor_fault)
        self.assertEqual(self.runtime.controller.temperature, 18)
        self.assertTrue(self.runtime.actuator.observed)
        self.assertEqual(len(self.runtime.observation.history.samples), 1)
        self.assertTrue(self.entities[0].available)
        # Runtime validates held HA state without manufacturing reports; related: history.py.
        observation = self.runtime.observation
        started = observation.heating_started
        self.assertIsNotNone(started)
        self.assertIsNotNone(observation.heating_profile(self.hass.loop.time(), .02))
        self.write("sensor.room", "18.1")
        await self.settle()
        self.assertEqual(observation.heating_started, started)
        self.assertIsNotNone(observation.heating_profile(self.hass.loop.time(), .02))
        self.write("sensor.room", "unavailable")
        self.write("sensor.room", "unavailable")
        await self.settle()
        self.assertIsNone(observation.heating_started)
        self.assertIsNone(observation.heating_profile(self.hass.loop.time(), .02))

    async def test_minimum_off_timer_starts_without_new_sensor_event(self):
        self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=0.02))
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("heat")
        self.assertFalse(self.runtime.actuator.observed)
        await asyncio.sleep(0.04)
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    # Validate time-driven predictive slopes using live held HA state; related: runtime.py, history.py.
    async def test_held_state_refreshes_slope_without_reports_and_resets_on_loss(self):
        await self.runtime.async_start()
        # Use an exact-second fixture so floating-point grid boundaries do not shift held reports.
        # Related: history.py TemperatureHistory.slope.
        now = int(self.hass.loop.time())
        observation = self.runtime.observation
        observation.history.clear()
        for elapsed in range(-2700, 1, 300):
            observation.history.add(now + elapsed, 18 + elapsed / 3600)
        self.runtime._read_current_temperature(now + 1)
        self.assertAlmostEqual(observation.temperature_slope, 1)
        reports = observation.history.samples
        self.runtime._read_current_temperature(now + 3000)
        self.assertAlmostEqual(observation.temperature_slope, 0)
        self.assertGreaterEqual(len(observation.history.samples), len(reports))
        self.assertEqual(observation.completed_cycles, 0)
        self.write("sensor.room", "unavailable", sample=False)
        self.runtime._read_current_temperature(now + 3300)
        self.runtime._read_current_temperature(now + 3600)
        self.assertIsNone(observation.temperature_slope)

    async def test_auto_schedules_held_slope_refresh_within_five_minutes(self):
        await self.runtime.async_start()
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertIsNotNone(self.runtime._timer)
        self.assertLessEqual(self.runtime._timer.when() - self.hass.loop.time(), 300)

    # Compare the exact sum used by control and confirmed-OFF diagnostics; related: peak_prediction.py, storage.py.

    # Exercise AWAY prediction eligibility with HOME evidence; related: runtime.py, curve_learning.py.
    async def test_away_residual_off_requires_valid_observation_and_supported_forecast(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        self.runtime.outdoor_sensor = "sensor.outdoor"
        self.write("sensor.outdoor", "5", {"unit_of_measurement": "°C", "device_class": "temperature"})
        self.runtime._sensor_samples["sensor.outdoor"] = self.states["sensor.outdoor"]
        home_samples = [sample(20, 20.2, 21.2, minutes, 5, wall - 10000 - index)
                        for index, minutes in enumerate((55, 55, 60, 60, 65, 65))]
        self.runtime.curve_store = SimpleNamespace(model=model)
        cycle = CurveCycle("away", wall - 3600, "THRESHOLD_START", "BALANCED",
                           "WARM_HEATING", 20, 20.2, wall, wall + 300,
                           preset="away", invalid_reason="AWAY_CYCLE")
        self.runtime.curve_tracker.cycle = cycle
        self.runtime.controller.temperature = 20.2
        self.runtime.controller.target = 20.5
        self.runtime.controller.settings = Settings(minimum_on_time=900, hot_tolerance=0)
        self.runtime.actuator.observed = True
        heating = Decision(True, "HEATING")
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
            self.runtime.actuator.changed_at = now - 3600
            cycle.invalid_reason = "AWAY_CYCLE"
            model.peak_samples = home_samples
            self.assertIsNone(self.runtime._apply_curve_prediction(heating, now))
            self.assertEqual(self.runtime.hybrid_control_support["reason"], "NO_RUNTIME_PLAN")
            model.load_runtime_samples([(45, .2), (55, .3), (80, .6)])
            self.assertEqual(self.runtime._apply_curve_prediction(heating, now).state,
                             "PREDICTIVE_OFF")
            self.assertEqual(cycle.invalid_reason, "AWAY_CYCLE")
            self.runtime.actuator.changed_at = now - 100
            self.assertTrue(self.runtime._apply_curve_prediction(heating, now).heating)
            self.runtime.actuator.changed_at = now - 3600
            cycle.invalid_reason = "SENSOR_UNAVAILABLE"
            self.assertIsNone(self.runtime._apply_curve_prediction(heating, now))
            cycle.invalid_reason = "AWAY_CYCLE"
            model.peak_samples = []
            model.runtime_samples.clear()
            self.assertIsNone(self.runtime._apply_curve_prediction(heating, now))
        self.runtime.curve_store = None

    async def test_invalid_sensor_stops_on_second_check_and_recovers_on_next_valid_check(self):
        await self.start_heating()
        cycle = self.runtime.curve_tracker.cycle
        self.write("sensor.room", "unavailable")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.write("sensor.room", "unknown")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertEqual(cycle.invalid_reason, "SENSOR_UNAVAILABLE")
        self.write("sensor.room", "18")
        await self.settle()
        self.runtime._minimum_off_until = self.hass.loop.time()
        self.runtime.evaluate()
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    # Verify the real check deadline and per-sensor fallback. Related: runtime.py, history.py.
    async def test_five_minute_checks_share_sensor_state_with_control_and_learning(self):
        self.entry.options.update(outdoor_temperature_sensor="sensor.outdoor", sunrise_weather_entity="weather.home")
        self.write("sensor.outdoor", "5", {"device_class": "temperature", "unit_of_measurement": "°C"})
        self.write("weather.home", "sunny")
        self.runtime = self.make_runtime()
        await self.start_heating()
        runtime = self.runtime
        start = runtime._next_sensor_check

        self.write("sensor.room", "unavailable", sample=False)
        self.write("sensor.outdoor", "unknown", sample=False)
        self.write("weather.home", "unavailable", sample=False)
        with patch.object(self.hass.loop, "time", return_value=start - 1):
            runtime.evaluate()
        self.assertEqual(runtime._sensor_misses["sensor.room"], 0)

        with patch.object(self.hass.loop, "time", return_value=start):
            runtime.evaluate()
        self.assertTrue(runtime.actuator.observed)
        self.assertEqual(runtime.controller.temperature, 18)
        self.assertEqual(runtime.curve_tracker.temperature, 18)
        self.assertEqual(runtime._optional_temperature("sensor.outdoor", start), 5)
        self.assertEqual(runtime._sensor_samples["weather.home"].state, "sunny")

        self.write("sensor.room", "18.1", sample=False)
        with patch.object(self.hass.loop, "time", return_value=start + 300):
            runtime.evaluate()
        self.assertEqual(runtime._sensor_misses["sensor.room"], 0)
        self.assertEqual(runtime.curve_tracker.temperature, 18.1)
        self.assertIsNone(runtime._optional_temperature("sensor.outdoor", start + 300))
        self.assertIsNone(runtime._sensor_samples["weather.home"])
        self.assertTrue(runtime.actuator.observed)

    # Stop on a fresh HA report before the scheduled sample, without extra learning observations.
    # Related: runtime.py _read_current_temperature and controller.py.
    async def test_fresh_stop_temperature_does_not_wait_for_learning_sample(self):
        await self.start_heating()
        runtime = self.runtime
        runtime.controller.mode = "auto"
        deadline = runtime._next_sensor_check
        learning = runtime._next_learning_sample
        wall = datetime.now(UTC).timestamp()
        runtime.runtime_off_plan = dict(model="runtime", planned_minutes=40, planned_off_at=wall+600,
                                       original_planned_minutes=35, extension_minutes=5, off_learning_source="global")
        runtime._runtime_off_started_at = runtime.actuator.changed_at
        runtime._runtime_off_planned_at = self.hass.loop.time()+600
        buckets = dict(runtime.curve_tracker.cycle.heating_buckets)
        self.write("sensor.room", "21", sample=False)
        reported = self.states["sensor.room"].last_reported
        with patch.object(self.hass.loop, "time", return_value=deadline - 1), \
                patch.object(runtime, "_report_learning_temperature", wraps=runtime._report_learning_temperature) as learn:
            runtime.evaluate()
            learn.assert_not_called()
        self.assertEqual(runtime.controller.temperature, 21)
        self.assertEqual(runtime.temperature_last_reported, reported)
        self.assertEqual(runtime._next_sensor_check, deadline)
        self.assertEqual(runtime._next_learning_sample, learning)
        self.assertEqual(runtime.curve_tracker.cycle.heating_buckets, buckets)
        self.assertFalse(runtime.decision.heating)
        await self.settle()
        self.assertFalse(runtime.actuator.observed)
        # Both OFF observers must use the fresh control reading without extra ON samples.
        # Related: runtime.py _state_event and curve_tracker.py switch.
        self.assertEqual(runtime.curve_tracker.cycle.off_temperature, 21)
        self.assertEqual(runtime.observation.off_temperature, 21)
        self.assertEqual(runtime.curve_tracker.cycle.off_reports[0][1], 21)
        self.assertEqual(runtime.last_off_prediction["off_control"]["initial_off_at"], wall+300)
        self.assertEqual(runtime.last_off_prediction["off_control"]["planned_off_at"], wall+600)

    # Close elapsed ON bins with their held readings before setting the confirmed OFF anchor.
    # Related: runtime.py _state_event, curve_tracker.py advance and residual learning.
    async def test_fresh_off_anchor_preserves_elapsed_buckets_and_residual(self):
        await self.start_heating()
        r = self.runtime
        r.actuator._timeout = 1
        self.confirm_commands = False
        wall = datetime.now(UTC).timestamp()
        cycle = r.curve_tracker.cycle
        cycle.started_at, cycle.last_tick, cycle.next_tick = wall-290, wall-290, wall+10
        original_history = cycle.on_history.dump()
        r._next_sensor_check = self.hass.loop.time()+300
        self.write("sensor.room", "21", sample=False)
        r.evaluate()
        frozen = dict(r._predictive_stop.forecast)
        self.assertEqual(cycle.off_at, None)
        await self.settle()
        with patch("time.time", return_value=wall+11):
            self.write("switch.heater", "off", sample=False)
        self.assertEqual(cycle.heating_buckets, {0: 0})
        self.assertEqual(cycle.on_history.dump(), original_history)
        self.assertEqual(cycle.off_temperature, 21)
        self.assertEqual(r.observation.off_temperature, 21)
        self.assertEqual(cycle.peak_tracker.peak_temperature, 21)
        self.assertEqual(r.last_off_prediction["decision_target"], r.controller.stop_target())
        self.assertEqual(frozen["stop_state"], "IDLE")
        off = cycle.off_at
        for seconds, temperature in ((600,21.4),(900,21.2),(1200,21.1)):
            r.curve_tracker.report_temperature(temperature, off+seconds)
        result = next(row for row in r.curve_tracker.take_results() if row.cycle_id == cycle.id)
        self.assertEqual(result.off_temperature, 21)
        self.assertAlmostEqual(result.residual_rise, .4)

    # Identical values can have a newer HA report; never replace its provenance with the poll time.
    # Related: predictive_off_control.py _common_curve_evidence.
    async def test_unchanged_temperature_refreshes_actual_report_time(self):
        await self.start_heating()
        r = self.runtime
        deadline = r._next_sensor_check
        previous = r.temperature_last_reported
        self.write("sensor.room", "18", sample=False)
        reported = self.states["sensor.room"].last_reported
        r._read_current_temperature(deadline - 1)
        self.assertGreater(reported, previous)
        self.assertEqual(r.temperature_last_reported, reported)
        self.assertEqual(r.controller.temperature, 18)
        self.assertEqual(r._next_sensor_check, deadline)
        self.assertTrue(r.actuator.observed)

    async def test_overheat_is_applied_from_fresh_report_before_sensor_check(self):
        await self.start_heating()
        runtime = self.runtime
        deadline = runtime._next_sensor_check
        self.write("sensor.room", "36", sample=False)
        with patch.object(self.hass.loop, "time", return_value=deadline - 1):
            runtime.evaluate()
        await self.settle()
        self.assertIn("overheat", runtime.controller.faults)
        self.assertFalse(runtime.actuator.observed)

    # Cover transient and lasting reports after reconnect; related: runtime.py, actuator.py, const.py.
    async def test_climate_reconnect_ignores_brief_setpoint_mismatch_and_sends_off(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "25")
        self.write("climate.boiler", "heat", {"temperature": 18})
        commands = []

        async def send_target(domain, action, data, blocking):
            commands.append(data["temperature"])

        self.hass.services.async_call = send_target
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = 0
        self.runtime.set_mode("auto")
        self.write("climate.boiler", "unavailable")
        self.write("climate.boiler", "heat", {"temperature": 18})
        self.write("climate.boiler", "heat", {"temperature": 30})
        await self.settle()
        self.assertEqual(commands, [18])
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.assertNotIn("external_override", self.runtime.controller.faults)
        self.write("climate.boiler", "heat", {"temperature": 18})
        await self.settle()

        self.runtime._heater_recovery_deadlines["climate.boiler"] = self.hass.loop.time()
        self.runtime.evaluate()
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.assertNotIn("external_override", self.runtime.controller.faults)
        self.write("climate.boiler", "heat", {"temperature": 30})
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertIn("external_override", self.runtime.controller.faults)
        self.write("climate.boiler", "heat", {"temperature": 18})
        await self.settle()

    async def test_reconnect_latches_persistent_mismatch_at_deadline_without_new_report(self):
        self.write("sensor.room", "25")
        await self.runtime.async_start()
        self.runtime.set_mode("auto")
        self.confirm_commands = False

        with patch("custom_components.adaptive_floor_heating.runtime.HEATER_RECOVERY_OVERRIDE_GRACE", 0.05):
            self.write("switch.heater", "unknown")
            self.write("switch.heater", "off")
            self.write("switch.heater", "on")
            await self.settle()
            self.assertEqual(self.runtime.controller.mode, "auto")
            self.assertNotIn("external_override", self.runtime.controller.faults)
            self.assertEqual(self.calls[-1][1], "turn_off")
            await asyncio.sleep(0.08)

        self.assertIn("external_override", self.runtime.controller.faults)
        self.assertEqual(self.runtime.controller.mode, "off")

    async def test_reconnect_climate_explicit_off_reverts_or_latches_with_same_setpoint(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "25")
        self.write("climate.boiler", "heat", {"temperature": 18})
        self.hass.services.async_call = AsyncMock()
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.actuator._confirmation_delay = 0
        self.runtime.actuator._stability_seconds = 0
        self.runtime.set_mode("auto")
        self.write("climate.boiler", "unavailable")
        self.write("climate.boiler", "heat", {"temperature": 18})
        await self.settle()
        self.write("climate.boiler", "off", {"temperature": 18})
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.write("climate.boiler", "heat", {"temperature": 18})
        self.assertNotIn("external_override", self.runtime.controller.faults)
        self.write("climate.boiler", "off", {"temperature": 18})
        self.runtime._heater_recovery_deadlines["climate.boiler"] = self.hass.loop.time()
        self.runtime.evaluate()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertIn("external_override", self.runtime.controller.faults)

    async def test_climate_target_buffer_blocks_other_evaluations_but_not_off(self):
        self.hass.config = SimpleNamespace(units=SimpleNamespace(temperature_unit="°C"))
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18, climate_high=30)
        self.write("sensor.room", "22")
        self.write("climate.boiler", "heat", {"temperature": 18, "hvac_action": "idle"})
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.runtime = self.entry.runtime_data
        self.runtime.set_mode("heat")
        with patch.object(self.runtime.actuator, "request") as request:
            self.runtime.set_target(24.1)
            self.runtime.evaluate()
            request.assert_not_called()
            self.runtime._climate_target_timer.cancel()
            self.runtime._climate_target_ready()
            self.assertTrue(request.called)
            request.reset_mock()
            self.runtime.set_target(23.2)
            self.runtime.set_mode("off")
            request.assert_called_with(False, retry=True)
            self.assertIsNone(self.runtime._climate_target_timer)

    async def test_climate_target_changes_restart_buffer_and_keep_latest_target(self):
        self.runtime.climate_targets = (18, 30)
        with patch.object(self.runtime, "evaluate") as evaluate:
            self.runtime.set_target(23.2)
            first = self.runtime._climate_target_timer
            self.runtime.set_target(24.1)
            self.assertTrue(first.cancelled())
            self.runtime.set_target(21.3)
            self.runtime.set_target(22.7)
            self.assertEqual(self.runtime.controller.target, 22.7)
            self.assertIsNotNone(self.runtime._climate_target_timer)
            self.runtime._climate_target_timer.cancel()
            self.runtime._climate_target_ready()
            self.assertIsNone(self.runtime._climate_target_timer)
            self.assertEqual(evaluate.call_count, 5)

    async def test_target_change_discards_only_pending_target_plan(self):
        pending = {"runtime_off_plan": {"planned_minutes": 20},
                   "runtime_off_started_at": 100.0, "runtime_off_planned_at": 200.0,
                   "confirmed_on_since": 100.0, "maximum_on_deadline": 300.0}
        self.runtime._pending_operating_state = pending
        with patch.object(self.runtime, "evaluate"):
            self.runtime.set_target(self.runtime.controller.target)
            self.assertIn("runtime_off_planned_at", pending)
            self.runtime.set_target(24.0 if self.runtime.controller.target != 24.0 else 23.0)
        self.assertNotIn("runtime_off_planned_at", pending)
        self.assertNotIn("runtime_off_plan", pending)
        self.assertEqual(pending["confirmed_on_since"], 100.0)
        self.assertEqual(pending["maximum_on_deadline"], 300.0)

    async def test_target_change_keeps_off_forecast_for_new_target(self):
        self.runtime.actuator.observed = False
        self.runtime.observation.off_at = 10.0
        self.runtime.observation._off_temperature = 20.0
        self.runtime.controller.temperature = 20.0
        self.runtime._off_predictions = {"curve": 22.0}
        self.runtime._off_peak_deadlines = {"curve": 100.0}
        with patch.object(self.runtime, "evaluate"):
            self.runtime.set_target(21.0)
            self.assertIsNotNone(self.runtime._wait_after_off(50.0, "curve"))
            self.runtime.set_target(24.0)
            self.assertIsNone(self.runtime._wait_after_off(50.0, "curve"))
        self.assertEqual(self.runtime._off_peak_deadlines, {"curve": 100.0})

    async def test_rejected_mode_change_preserves_learning_and_plans(self):
        self.runtime._off_predictions = {"curve": 22.0}
        self.runtime._runtime_off_planned_at = 123.0
        self.runtime.runtime_off_plan = {"planned_minutes": 30}
        with patch.object(self.runtime.controller, "set_mode", side_effect=ValueError("rejected")):
            with patch.object(self.runtime.curve_tracker, "invalidate") as invalidate:
                with self.assertRaisesRegex(ValueError, "rejected"):
                    self.runtime.set_mode("heat")
                invalidate.assert_not_called()
        self.assertEqual(self.runtime._off_predictions, {"curve": 22.0})
        self.assertEqual(self.runtime._runtime_off_planned_at, 123.0)
        self.assertEqual(self.runtime.runtime_off_plan, {"planned_minutes": 30})

    async def test_external_switch_change_latches_off(self):
        await self.start_heating()
        self.write("switch.heater", "off")
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertIn("external_override", self.runtime.controller.faults)
        self.runtime.set_mode("heat")
        self.runtime._minimum_off_until = self.hass.loop.time()
        self.runtime.evaluate()
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    # Verify AUTO recovery without bypassing actuator cooldown; related: runtime.py, controller.py, storage.py.
    async def test_auto_external_override_resumes_mode_during_off_wait(self):
        self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800))
        self.write("sensor.room", "22")
        await self.runtime.async_start()
        self.runtime.set_mode("auto")
        self.write("switch.heater", "on")
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertTrue((await self.runtime.store.load())["auto_external_override"])

        with self.assertRaisesRegex(ValueError, "confirmed OFF"):
            self.runtime.set_mode("auto")
        self.runtime._confirmed_on_since = self.hass.loop.time() - 1200
        self.runtime.set_mode("off")
        await self.settle()
        self.assertIs(self.runtime.actuator.observed, False)
        self.write("sensor.room", "18")
        self.runtime.set_mode("heat")
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "heat")
        self.assertFalse(self.runtime.controller.faults)
        self.assertEqual(self.runtime.decision.state, "WAIT_MIN_OFF")
        self.assertEqual(self.runtime.decision.deadline, self.runtime._minimum_off_until)
        self.assertEqual([call[1] for call in self.calls], ["turn_off"])
        self.assertFalse((await self.runtime.store.load())["auto_external_override"])

        self.runtime.actuator.changed_at -= 1800
        self.runtime.evaluate()
        self.assertEqual(self.runtime.decision.state, "WAIT_MIN_OFF")
        self.runtime._minimum_off_until = self.hass.loop.time()
        self.runtime.evaluate()
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.assertEqual([call[1] for call in self.calls], ["turn_off", "turn_on"])

    # Branch 1: a reconnect bounce OFF is re-synced to the target after the grace window.
    async def test_reconnect_off_mismatch_resyncs_instead_of_latching_external_override(self):
        await self.start_heating()
        runtime = self.runtime
        self.confirm_commands = False
        self.write("switch.heater", "unavailable")
        # Wait for retries before reconnecting. Related: actuator.py, runtime.py.
        await asyncio.wait_for(runtime.actuator.wait(), timeout=2)
        self.assertTrue(runtime.actuator.off_exhausted)
        self.write("switch.heater", "on")
        await self.settle()
        self.write("switch.heater", "off")
        await self.settle()
        self.assertEqual(runtime.controller.mode, "heat")
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.decision.state, "WAIT_MIN_OFF")
        self.assertIn("switch.heater", runtime._recovery_overrides)
        self.confirm_commands = True
        # Expire the grace window deterministically. Related: runtime.py.
        runtime._heater_recovery_deadlines["switch.heater"] = self.hass.loop.time()
        runtime.evaluate()
        await self.settle()
        self.assertEqual(runtime._recovery_overrides, {})
        self.assertEqual(runtime.controller.mode, "heat")
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.decision.state, "WAIT_MIN_OFF")
        # The remaining minimum OFF wait is still honored before restarting heat.
        runtime._minimum_off_until = runtime.hass.loop.time()
        runtime.evaluate()
        await self.settle()
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertEqual(self.calls[-1][1], "turn_on")
        self.assertTrue(runtime.actuator.observed)

    # The same re-sync still waits for the configured minimum OFF time.
    async def test_reconnect_resync_respects_minimum_off_time(self):
        runtime = self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800))
        self.write("sensor.room", "18")
        await runtime.async_start()
        runtime.set_mode("heat")
        await self.settle()
        self.assertTrue(runtime.actuator.observed)
        self.confirm_commands = False
        self.write("switch.heater", "unavailable")
        # Reconnect after retries complete. Related: actuator.py, runtime.py.
        await asyncio.wait_for(runtime.actuator.wait(), timeout=2)
        self.assertTrue(runtime.actuator.off_exhausted)
        self.write("switch.heater", "on")
        await self.settle()
        self.write("switch.heater", "off")
        await self.settle()
        self.confirm_commands = True
        sent = len(self.calls)
        # Expire the grace window deterministically. Related: runtime.py.
        runtime._heater_recovery_deadlines["switch.heater"] = self.hass.loop.time()
        runtime.evaluate()
        await self.settle()
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.controller.mode, "heat")
        self.assertEqual(runtime.decision.state, "WAIT_MIN_OFF")
        self.assertGreater(runtime.decision.deadline, runtime.actuator.changed_at + 1700)
        self.assertNotIn("turn_on", [call[1] for call in self.calls[sent:]])

    # Branch 2: a genuine override excludes the cycle and reports the stop.
    async def test_external_override_notifies_and_excludes_cycle_from_learning(self):
        self.hass.config = SimpleNamespace(language="en", units=SimpleNamespace(temperature_unit="°C"))
        await self.start_heating()
        cycle = self.runtime.curve_tracker.cycle
        self.assertIsNotNone(cycle)
        self.write("switch.heater", "off")
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertIn("external_override", self.runtime.controller.faults)
        self.assertEqual(cycle.invalid_reason, "EXTERNAL_OVERRIDE")
        notice = self.hass.notifications[f"{DOMAIN}_external_override_{self.entry.entry_id}"]
        self.assertEqual(notice["title"], "External heater override detected")
        self.assertIn("switch.heater", notice["message"])
        self.assertIn("Automatic recovery is off", notice["message"])
        # With 0 minutes the existing manual reset behavior is kept.
        self.assertIsNone(self.runtime._override_recovery_deadline)
        self.runtime.evaluate()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.runtime.set_mode("heat")
        self.assertEqual(self.runtime.controller.mode, "heat")
        self.assertNotIn("external_override", self.runtime.controller.faults)

    # Configured minutes return control to the previous mode after the timeout.
    async def test_external_override_auto_recovers_previous_mode_after_timeout(self):
        self.hass.config = SimpleNamespace(language="ko", units=SimpleNamespace(temperature_unit="°C"))
        runtime = self.runtime = self.make_runtime(Settings(
            minimum_on_time=0, minimum_off_time=0, external_override_auto_recovery_minutes=15))
        await runtime.async_start()
        self.write("sensor.room", "18")
        runtime.set_mode("auto")
        await self.settle()
        self.assertTrue(runtime.actuator.observed)
        self.write("switch.heater", "off")
        await self.settle()
        self.assertEqual(runtime.controller.mode, "off")
        self.assertIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime._external_override_resume_mode, "auto")
        deadline = runtime._override_recovery_deadline
        self.assertAlmostEqual(deadline, runtime.hass.loop.time() + 900, delta=1)
        notice = self.hass.notifications[f"{DOMAIN}_external_override_{self.entry.entry_id}"]
        self.assertEqual(notice["title"], "바닥난방 외부 조작 감지")
        self.assertIn("15분 뒤 AUTO 모드로 자동 복귀", notice["message"])
        runtime.evaluate()
        self.assertEqual(runtime.controller.mode, "off")
        self.assertIn("external_override", runtime.controller.faults)
        with patch.object(self.hass.loop, "time", return_value=deadline):
            runtime.evaluate()
            await self.settle()
        self.assertEqual(runtime.controller.mode, "auto")
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertIsNone(runtime._override_recovery_deadline)
        self.assertIsNone(runtime._external_override_resume_mode)
        self.assertTrue(runtime.actuator.observed)
        self.assertEqual(runtime.decision.state, "HEATING")

    # Automatic recovery requires idle and confirmed OFF. Related: runtime.py, controller.py.
    async def test_override_recovery_waits_for_idle_confirmed_off(self):
        await self.start_heating()
        runtime = self.runtime
        runtime._latch_external_override()
        now = self.hass.loop.time()
        for observed, busy in ((True, False), (None, False), (False, True)):
            runtime._override_recovery_deadline = now
            with patch.object(runtime.actuator, "observed", observed), patch.object(
                    type(runtime.actuator), "busy", new_callable=PropertyMock, return_value=busy):
                runtime._recover_external_override_if_due(now)
            self.assertIn("external_override", runtime.controller.faults)
            self.assertEqual(runtime.controller.mode, "off")
            self.assertGreater(runtime._override_recovery_deadline, now)

    # Preserve actuation faults raised after reconnect. Related: runtime.py, actuator.py.
    async def test_reconnect_resync_preserves_new_actuation_fault(self):
        await self.start_heating()
        runtime = self.runtime
        runtime._recovery_overrides["switch.heater"] = (False, False)
        runtime.controller.faults.add("actuation_fault")
        runtime.actuator.off_exhausted = True
        runtime._resync_after_heater_recovery("switch.heater")
        self.assertIn("actuation_fault", runtime.controller.faults)
        self.assertTrue(runtime.actuator.off_exhausted)
        self.assertNotIn("switch.heater", runtime._recovery_overrides)

    # A saved recovery countdown resumes after a restart that kept the fault latch.
    async def test_persisted_external_override_recovery_resumes_after_restart(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {
            "schema_version": 1, "mode": "off", "target": 20, "faults": ["external_override"],
            "preset": "home", "auto_external_override": True,
            "external_override_recovery": {
                "mode": "auto", "deadline": datetime.now(UTC).timestamp() - 5,
            },
        }
        self.write("sensor.room", "18")
        runtime = self.runtime = self.make_runtime(Settings(
            minimum_on_time=0, minimum_off_time=0, external_override_auto_recovery_minutes=15))
        await runtime.async_start()
        await self.settle()
        self.assertEqual(runtime.controller.mode, "off")
        self.assertIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime._external_override_resume_mode, "auto")
        with patch.object(self.hass.loop, "time", return_value=runtime._startup_settle_until + 1):
            runtime.evaluate()
            await self.settle()
        self.assertEqual(runtime.controller.mode, "auto")
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertTrue(runtime.actuator.observed)

    async def test_restart_confirms_off_and_waits_for_cooldown(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23, "faults": [], "auto_control": True}
        self.write("switch.heater", "on")
        self.runtime = self.make_runtime(Settings())
        await self.runtime.async_start()
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertEqual(self.runtime.controller.target, 23)
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.write("sensor.room", "18")
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "WAIT_MIN_OFF")
        self.assertEqual([call[1] for call in self.calls], ["turn_off"])

    async def test_restart_uses_elapsed_time_since_restored_heater_off(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23, "faults": [], "auto_control": True}
        self.write("switch.heater", "off")
        self.states["switch.heater"].last_changed = datetime.now(UTC) - timedelta(minutes=20)
        self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=600))
        await self.runtime.async_start()
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "HEATING")
        self.assertTrue(self.runtime.actuator.observed)

    async def test_startup_off_state_does_not_start_a_new_minimum_off_wait(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23, "faults": [], "auto_control": True}
        self.runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=600))
        await self.runtime.async_start()
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "HEATING")
        self.assertTrue(self.runtime.actuator.observed)

    async def test_reconnected_off_heater_resumes_without_cooldown(self):
        await self.runtime.async_start()
        self.runtime.controller.mode = "heat"
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 18
        self.runtime.controller.startup_off_seen = False
        self.runtime._heater_states["switch.heater"] = None
        self.runtime.actuator.observe(None)
        self.write("switch.heater", "off")
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "HEATING")
        self.assertTrue(self.runtime.actuator.observed)

    async def test_storage_corruption_starts_off(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {"schema_version": 9, "mode": "heat"}
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "off")
        self.assertEqual(self.calls, [])

    async def test_learned_model_restores_and_flushes_separately(self):
        from custom_components.adaptive_floor_heating.thermal_model import ThermalLearningModel

        model = ThermalLearningModel()
        model.add_cycle(SimpleNamespace(response_delay_minutes=45, residual_rise=0.7, peak_delay_minutes=35))
        self.hass.saved["adaptive_floor_heating.one.learning"] = model.snapshot()
        await self.runtime.async_start()
        self.assertEqual(self.runtime.thermal_model.metrics["residual_rise"]["mean"], 0.7)
        self.runtime.thermal_model.add_cycle(
            SimpleNamespace(response_delay_minutes=50, residual_rise=0.9, peak_delay_minutes=45)
        )
        self.assertTrue(await self.runtime.async_stop())
        saved = self.hass.saved["adaptive_floor_heating.one.learning"]
        self.assertEqual(saved["metrics"]["residual_rise"]["samples"], 2)
        self.assertEqual(self.hass.saved["adaptive_floor_heating.one.runtime"]["mode"], "off")

    async def test_completed_observation_trains_model_without_heater_command(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        await self.runtime.async_start()

        def complete_cycle(temperature, now):
            self.runtime.observation.completed_cycles += 1
            self.runtime.observation.last_cycle = CompletedCycle(45, 0.7, 35)

        self.runtime.observation.report_temperature = complete_cycle
        self.write("sensor.room", "19")
        await self.settle()
        self.assertEqual(self.runtime.thermal_model.accepted_cycles, 1)
        self.assertEqual(self.runtime.thermal_model.metrics["residual_rise"]["mean"], 0.7)
        self.assertEqual(self.calls, [])

    async def test_failed_unload_keeps_subscriptions_and_bounds_retries(self):
        await self.start_heating()
        self.confirm_commands = False
        self.assertFalse(await self.runtime.async_stop())
        self.assertTrue(self.runtime.started)
        self.assertEqual(len(self.hass.bus.listeners), 3)
        self.assertEqual([call[1] for call in self.calls].count("turn_off"), 3)
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual([call[1] for call in self.calls].count("turn_off"), 3)

    async def test_successful_stop_removes_all_listeners_and_timers(self):
        await self.start_heating()
        self.assertTrue(await self.runtime.async_stop())
        self.assertEqual(len(self.hass.bus.listeners), 0)
        self.assertIsNone(self.runtime._timer)
        self.assertIsNone(self.runtime._queued)
        self.assertFalse(self.runtime.started)

    # Ensure shutdown cleanup proceeds when both stop and final persistence stall.
    # Related: runtime.py and actuator.py.
    async def test_shutdown_bounds_final_persistence_and_closes(self):
        original_timeout = asyncio.timeout

        async def stall(**_kwargs):
            await asyncio.Event().wait()

        with patch("custom_components.adaptive_floor_heating.runtime.asyncio.timeout",
                   side_effect=lambda seconds: original_timeout(0.01)), patch.object(
                       self.runtime, "async_stop", side_effect=stall,
                   ), patch.object(self.runtime, "_persist", side_effect=stall) as persist, patch.object(
                       self.runtime, "_close", new_callable=AsyncMock,
                   ) as close, self.assertLogs(level="ERROR") as logs:
            await self.runtime._shutdown(None)
        persist.assert_awaited_once()
        close.assert_awaited_once()
        self.assertTrue(any("final state was persisted" in message for message in logs.output))

    async def test_climate_entity_services_and_entry_reload(self):
        self.hass.saved.pop("adaptive_floor_heating.one.runtime", None)
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.assertEqual(len(self.sensor_entities), 6)
        self.assertEqual(len(self.binary_sensor_entities), 3)
        self.assertEqual(
            {entity.entity_description.key for entity in self.sensor_entities},
            {"prediction_status", "peak_prediction_accuracy", "last_heating_duration",
             "average_heating_duration", "last_peak_error", "mean_absolute_peak_error"},
        )
        entity = self.entities[0]
        self.assertEqual(entity.target_temperature, 23)
        self.assertTrue(entity.available)
        self.write("sensor.room", "18")
        self.assertGreater(self.sensor_entities[0].writes, 0)
        self.assertTrue(entity.available)
        await entity.async_set_temperature(temperature=23)
        await entity.async_turn_on()
        await self.settle()
        self.assertEqual(entity.hvac_mode, "heat")
        self.assertEqual(entity.hvac_action, "heating")
        self.assertEqual(entity.target_temperature, 23)
        await entity.async_set_preset_mode("away")
        self.assertEqual(entity.preset_mode, "away")
        self.assertEqual(entity.target_temperature, 18)
        self.assertEqual(entity._attr_unique_id, "one_climate")
        self.assertEqual(entity.entity_id, "climate.adaptive_heating_climate")
        with self.assertRaises(Exception):
            await entity.async_set_temperature(temperature=float("nan"))
        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertFalse(self.hass.data["adaptive_floor_heating"]["owners"])
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.assertEqual(len(self.hass.bus.listeners), 3)
        self.assertEqual(len(self.entities), 1)
        self.assertEqual(entity.preset_mode, "away")

    async def test_retired_sensors_are_removed_without_touching_learning(self):
        """Clean up only retired owned sensors; related: sensor.py, diagnostics.py."""
        removed, added = [], []
        registry = SimpleNamespace(async_remove=removed.append)
        registered = [
            SimpleNamespace(domain="sensor", unique_id="one_initial_learning_status", entity_id="sensor.renamed_initial"),
            SimpleNamespace(domain="sensor", unique_id="one_water_supply", entity_id="sensor.renamed_pipe"),
            SimpleNamespace(domain="sensor", unique_id="one_experimental_status", entity_id="sensor.renamed_experiment"),
            SimpleNamespace(domain="sensor", unique_id="other_water_supply", entity_id="sensor.other_pipe"),
            SimpleNamespace(domain="sensor", unique_id="one_learning_status", entity_id="sensor.learning"),
            SimpleNamespace(domain="sensor", unique_id="one_observation_status", entity_id="sensor.observation"),
            SimpleNamespace(domain="sensor", unique_id="one_prediction_status", entity_id="sensor.renamed_prediction"),
            SimpleNamespace(domain="sensor", unique_id="other_initial_learning_status", entity_id="sensor.other_initial"),
            SimpleNamespace(domain="switch", unique_id="one_initial_learning_status", entity_id="switch.unrelated"),
        ]
        before = self.runtime.snapshot()
        self.entry.runtime_data = self.runtime
        with patch.object(self.sensor.er, "async_get", return_value=registry), \
             patch.object(self.sensor.er, "async_entries_for_config_entry", return_value=registered):
            await self.sensor.async_setup_entry(self.hass, self.entry, added.extend)
        self.assertEqual(removed, ["sensor.renamed_initial", "sensor.renamed_pipe", "sensor.renamed_experiment",
                                   "sensor.learning", "sensor.observation"])
        self.assertEqual({entity.entity_description.key for entity in added},
                         {"prediction_status", *(item.key for item in self.sensor.METRIC_SENSORS)})
        self.assertEqual(self.runtime.snapshot(), before)
        self.assertEqual(self.calls, [])

    def test_state_sensor_metadata_contains_only_phase_enums(self):
        descriptions = self.sensor.STATE_SENSORS
        self.assertEqual(len(descriptions), 1)
        self.assertTrue(all(item.icon for item in descriptions))
        self.assertTrue(all(item.device_class == "enum" for item in descriptions))
        self.assertTrue(all(item.native_unit_of_measurement is None for item in descriptions))
        self.assertTrue(all(item.state_class is None for item in descriptions))
        self.assertEqual(
            {item.key for item in descriptions},
            {"prediction_status"},
        )

    async def test_retired_pipe_options_are_ignored_while_outdoor_is_sampled(self):
        # Legacy pipe options must not add listeners; related: runtime.py, config_flow.py.
        self.entry.options.update({
            "outdoor_temperature_sensor": "sensor.outdoor",
            "supply_temperature_sensor": "sensor.supply",
            "return_temperature_sensor": "sensor.return",
        })
        for entity_id, temperature in (
            ("sensor.outdoor", "5"), ("sensor.supply", "40"), ("sensor.return", "30"),
        ):
            self.states[entity_id] = SimpleNamespace(
                state=temperature,
                attributes={"device_class": "temperature", "unit_of_measurement": "°C"},
            )
        self.runtime = self.make_runtime()
        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.assertEqual(self.runtime._optional_sensors, {"sensor.outdoor"})
        self.assertEqual(set(self.runtime._sensor_samples), {"sensor.room", "sensor.outdoor"})
        for kind, _, event_filter in self.hass.bus.listeners:
            if kind in ("state_changed", "state_reported"):
                self.assertFalse(event_filter({"entity_id": "sensor.outdoor"}))
                self.assertFalse(event_filter({"entity_id": "sensor.supply"}))
                self.assertFalse(event_filter({"entity_id": "sensor.return"}))
        self.assertFalse(hasattr(self.runtime, "water_observation"))
        self.assertFalse(hasattr(self.runtime, "heat_loss_observation"))
        self.assertFalse(hasattr(self.runtime, "supply_sensor"))
        self.assertFalse(hasattr(self.runtime, "return_sensor"))
        self.assertEqual(self.runtime._optional_temperature("sensor.outdoor", now), 5)

    async def test_exclusive_runtime_ownership(self):
        await self.integration.async_setup_entry(self.hass, self.entry)
        other = self.new_entry("two")
        with self.assertRaisesRegex(Exception, "already owned"):
            await self.integration.async_setup_entry(self.hass, other)
        self.assertEqual(self.hass.data["adaptive_floor_heating"]["owners"], {"switch.heater": "one"})

    async def test_integrated_entry_reserves_every_heater(self):
        self.entry.data = {
            "mode": "multi_zone_integrated", "room_count": 2,
            "zones": [{"zone_id": "1", "heater": "switch.heater"},
                      {"zone_id": "2", "heater": "switch.heater_2"}],
            "temperature_sensor": "sensor.room",
        }
        self.write("switch.heater_2", "off")
        await self.integration.async_setup_entry(self.hass, self.entry)
        owners = self.hass.data["adaptive_floor_heating"]["owners"]
        self.assertEqual(owners, {"switch.heater": "one", "switch.heater_2": "one"})
        other = self.new_entry("two")
        other.data = {"mode": "standalone", "heater": "switch.heater_2", "temperature_sensor": "sensor.room"}
        with self.assertRaisesRegex(Exception, "already owned"):
            await self.integration.async_setup_entry(self.hass, other)
        self.assertEqual(len(self.entities), 1)

    async def test_multi_zone_remains_configuration_only(self):
        self.entry.data = {"mode": "multi_zone", "room_count": 1, "zones": []}
        self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.assertIsNone(self.entry.runtime_data)
        self.assertEqual(self.calls, [])

    async def test_integrated_multi_room_controls_all_switches_as_one_climate(self):
        self.entry.data = {
            "mode": "multi_zone_integrated", "room_count": 2,
            "zones": [{"zone_id": "1", "heater": "switch.heater"},
                      {"zone_id": "2", "heater": "switch.heater_2"}],
            "temperature_sensor": "sensor.room",
        }
        self.write("switch.heater_2", "off")
        runtime = self.make_runtime()
        self.entry.runtime_data = runtime
        await runtime.async_start()
        runtime.set_mode("heat")
        await self.settle()
        self.assertEqual(runtime.heaters, ("switch.heater", "switch.heater_2"))
        self.assertTrue(runtime.actuator.observed)
        self.assertEqual(self.calls[0], ("switch", "turn_on", ["switch.heater", "switch.heater_2"]))
        self.assertEqual(self.states["switch.heater"].state, "on")
        self.assertEqual(self.states["switch.heater_2"].state, "on")
        runtime.set_mode("off")
        await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertEqual(self.states["switch.heater"].state, "off")
        self.assertEqual(self.states["switch.heater_2"].state, "off")

    async def test_integrated_mixed_startup_locks_and_requests_group_off(self):
        self.entry.data = {
            "mode": "multi_zone_integrated", "room_count": 2,
            "zones": [{"zone_id": "1", "heater": "switch.heater"},
                      {"zone_id": "2", "heater": "switch.heater_2"}],
            "temperature_sensor": "sensor.room",
        }
        self.write("switch.heater_2", "on")
        runtime = self.make_runtime()
        self.entry.runtime_data = runtime
        await runtime.async_start()
        await self.settle()
        self.assertNotIn("heater_unavailable", runtime.controller.faults)
        self.assertEqual(self.calls[0], ("switch", "turn_off", ["switch.heater", "switch.heater_2"]))
        self.assertFalse(runtime.actuator.observed)

    async def test_persistent_startup_heater_unavailable_latches_after_delay(self):
        self.entry.data = {
            "mode": "multi_zone_integrated", "room_count": 2,
            "zones": [{"zone_id": "1", "heater": "switch.heater"},
                      {"zone_id": "2", "heater": "switch.heater_2"}],
            "temperature_sensor": "sensor.room",
        }
        self.write("switch.heater_2", "unavailable")
        self.confirm_commands = False
        runtime = self.make_runtime()
        self.entry.runtime_data = runtime
        await runtime.async_start()
        await asyncio.sleep(10.01)
        runtime.evaluate()
        self.assertNotIn("heater_unavailable", runtime.controller.faults)
        runtime._startup_settle_until = self.hass.loop.time()
        runtime.evaluate()
        self.assertIn("heater_unavailable", runtime.controller.faults)
        self.write("switch.heater_2", "off")
        self.assertNotIn("heater_unavailable", runtime.controller.faults)

    async def test_brief_heater_unavailable_does_not_latch_fault(self):
        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.runtime._heater_states["switch.heater"] = None
        self.runtime._mark_heater_unavailable(now)
        self.runtime._heater_states["switch.heater"] = False
        self.runtime.evaluate()
        self.assertNotIn("heater_unavailable", self.runtime.controller.faults)

    async def test_maximum_runtime_limit_stops_and_keeps_coast_learning(self):
        # Exercise a capped run and its normal Peak observer; related: runtime.py.
        self.runtime = self.make_runtime(Settings(initial_maximum_on_minutes=180, minimum_on_time=0))
        await self.start_heating()
        runtime = self.runtime
        cycle = runtime.curve_tracker.cycle
        self.assertAlmostEqual(runtime._maximum_on_deadline - runtime._confirmed_on_since, 10800, places=6)
        runtime._confirmed_on_since = self.hass.loop.time() - 10800
        runtime._maximum_on_deadline = runtime._confirmed_on_since + 10800
        runtime.evaluate()
        self.assertEqual(runtime.decision.state, "MAXIMUM_RUNTIME_LIMIT")
        await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertEqual(cycle.off_reason, "MAXIMUM_RUNTIME_LIMIT")
        self.assertIsNotNone(cycle.off_at)
        self.assertGreater(runtime._minimum_off_deadline() - self.hass.loop.time(), 21599)
        for elapsed, temperature in ((600, 18.6), (660, 18.4), (720, 18.3)):
            with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                       return_value=cycle.off_at + elapsed):
                self.write("sensor.room", str(temperature))
        self.assertEqual(cycle.peak_temperature, 18.6)
        self.assertIsNone(cycle.invalid_reason)

    async def test_maximum_runtime_limit_applies_after_learning(self):
        await self.runtime.async_start()
        runtime = self.runtime
        runtime.curve_store = SimpleNamespace(model=SimpleNamespace(runtime_accepted_cycles=10))
        runtime._record_confirmed_run(True, 100)
        self.assertEqual(runtime._maximum_on_deadline, 3700)
        runtime._record_confirmed_run(None, 110)
        runtime._record_confirmed_run(True, 120)
        self.assertEqual(runtime._maximum_on_deadline, 3700)
        runtime._record_confirmed_run(False, 130)
        self.assertIsNone(runtime._maximum_on_deadline)
        runtime._record_confirmed_run(True, 140)
        self.assertEqual(runtime._maximum_on_deadline, 3740)
        runtime.curve_store = None

    async def test_learning_resumes_after_same_heater_state_recovers(self):
        # Verify replay both before and after OFF; related: runtime.py, curve_learning.py.
        await self.start_heating()
        runtime = self.runtime
        cycle = runtime.curve_tracker.cycle
        self.write("switch.heater", "unavailable")
        self.write("sensor.room", "19.5")
        self.assertNotEqual(runtime.curve_tracker.temperature, 19.5)
        self.write("switch.heater", "on")
        self.assertIs(runtime.curve_tracker.cycle, cycle)
        self.assertEqual(runtime.curve_tracker.temperature, 19.5)
        self.assertIsNone(cycle.invalid_reason)

        self.write("sensor.room", "20.5")
        await self.settle()
        self.assertIs(runtime.actuator.observed, False)
        self.assertIsNotNone(cycle.off_at)
        self.write("switch.heater", "unavailable")
        self.write("sensor.room", "20.6")
        self.write("switch.heater", "off")
        self.assertIs(runtime.curve_tracker.cycle, cycle)
        self.assertEqual(cycle.off_reports[-1][1], 20.6)
        self.assertIsNone(cycle.invalid_reason)

    async def test_learning_rejects_outage_when_heater_state_changes(self):
        await self.start_heating()
        cycle = self.runtime.curve_tracker.cycle
        self.write("switch.heater", "unavailable")
        self.write("switch.heater", "off")
        self.assertEqual(cycle.invalid_reason, "HEATER_UNAVAILABLE")
        self.assertIsNot(self.runtime.curve_tracker.cycle, cycle)

    async def test_learning_rejects_outage_at_grace_deadline(self):
        await self.start_heating()
        runtime = self.runtime
        cycle = runtime.curve_tracker.cycle
        self.write("switch.heater", "unavailable")
        with patch.object(self.hass.loop, "time", return_value=runtime._learning_outage_deadline):
            runtime.evaluate()
        self.assertEqual(cycle.invalid_reason, "HEATER_UNAVAILABLE")
        self.assertIsNone(runtime.curve_tracker.cycle)

    async def test_normal_heater_state_clears_unavailable_fault(self):
        await self.runtime.async_start()
        self.runtime.controller.faults.add("heater_unavailable")
        self.write("switch.heater", "off")
        self.assertNotIn("heater_unavailable", self.runtime.controller.faults)

    async def test_heater_recovery_clears_transient_actuation_fault(self):
        await self.runtime.async_start()
        self.runtime.controller.faults.add("actuation_fault")
        self.runtime._heater_states["switch.heater"] = None
        self.runtime.actuator.observe(None)
        self.write("switch.heater", "off")
        self.assertNotIn("actuation_fault", self.runtime.controller.faults)

    async def test_heater_recovery_after_exhausted_off_retries_off_again(self):
        # Reproduce a switch reboot during bounded OFF retries; related: actuator.py, runtime.py.
        await self.start_heating()
        runtime = self.runtime
        self.confirm_commands = False
        self.write("sensor.room", "24")
        self.assertTrue(runtime.actuator.busy)
        self.write("switch.heater", "unavailable")
        self.assertFalse(await runtime.actuator.wait())
        self.assertIn("actuation_fault", runtime.controller.faults)
        self.assertTrue(runtime.actuator.off_exhausted)
        self.assertEqual([call[1] for call in self.calls], ["turn_on", "turn_off", "turn_off", "turn_off"])
        # A known state clears the transient fault and must re-arm the exhausted OFF retries.
        self.confirm_commands = True
        self.write("switch.heater", "on")
        await self.settle()
        self.assertNotIn("actuation_fault", runtime.controller.faults)
        self.assertFalse(runtime.actuator.off_exhausted)
        self.assertIs(runtime.actuator.observed, False)
        self.assertEqual(self.calls[-1][1], "turn_off")
        self.assertEqual(self.states["switch.heater"].state, "off")

    async def test_persistent_heater_unavailable_latches_after_ten_seconds(self):
        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.runtime._heater_states["switch.heater"] = None
        self.runtime._mark_heater_unavailable(now)
        await asyncio.sleep(10.01)
        self.runtime.evaluate()
        self.assertIn("heater_unavailable", self.runtime.controller.faults)

    async def test_integrated_external_room_change_turns_every_switch_off(self):
        self.entry.data = {
            "mode": "multi_zone_integrated", "room_count": 2,
            "zones": [{"zone_id": "1", "heater": "switch.heater"},
                      {"zone_id": "2", "heater": "switch.heater_2"}],
            "temperature_sensor": "sensor.room",
        }
        self.write("switch.heater_2", "off")
        runtime = self.make_runtime()
        self.entry.runtime_data = runtime
        await runtime.async_start()
        runtime.set_mode("heat")
        await self.settle()
        self.write("switch.heater_2", "off")
        await self.settle()
        self.assertIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.controller.mode, "off")
        self.assertFalse(runtime.actuator.observed)
        self.assertEqual(self.states["switch.heater"].state, "off")
        self.assertEqual(self.states["switch.heater_2"].state, "off")
        self.assertEqual(self.calls[-1], ("switch", "turn_off", ["switch.heater", "switch.heater_2"]))

    async def test_off_then_late_on_is_stopped_and_latched(self):
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.confirm_commands = False
        self.runtime.set_mode("heat")
        await asyncio.sleep(0)
        self.runtime.set_mode("off")
        await self.settle()
        self.write("switch.heater", "off")
        self.confirm_commands = True
        self.write("switch.heater", "on")
        await asyncio.sleep(0.02)
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertIn("external_override", self.runtime.controller.faults)
        self.assertEqual(self.runtime.controller.mode, "off")

    async def test_off_state_changed_during_storage_prevents_detachment(self):
        await self.start_heating()
        original_save = self.runtime.store.save
        async def save_with_late_on(data):
            await original_save(data)
            self.confirm_commands = False
            self.write("switch.heater", "on")
        self.runtime.store.save = save_with_late_on
        self.assertFalse(await self.runtime.async_stop())
        self.assertTrue(self.runtime.started)
        self.assertEqual(len(self.hass.bus.listeners), 3)
        self.runtime.store.save = original_save

    async def test_repeated_off_reports_preserve_cancelled_on_protection(self):
        await self.runtime.async_start()
        self.confirm_commands = False
        self.runtime.set_mode("heat")
        await asyncio.sleep(0)
        self.runtime.set_mode("off")
        await self.settle()
        self.write("switch.heater", "off")
        self.runtime.set_mode("off")
        self.write("switch.heater", "unavailable")
        self.confirm_commands = True
        self.write("switch.heater", "on")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertIn("external_override", self.runtime.controller.faults)
        self.assertEqual(self.calls[-1][1], "turn_off")

    async def test_reselecting_auto_does_not_interrupt_heating(self):
        await self.runtime.async_start()
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        started = self.runtime.observation.heating_started
        self.calls.clear()
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.assertEqual(self.runtime.observation.heating_started, started)
        self.assertEqual(self.calls, [])

    # Replan both OFF paths from the original ON edge after target edits; related: runtime.py.
    async def test_target_change_during_heating_replans_both_models(self):
        import time
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards

        self.runtime = self.make_runtime(replace(Settings(), minimum_on_time=0, hot_tolerance=0))
        await self.runtime.async_start()
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        cycle = self.runtime.curve_tracker.cycle
        self.assertIsNotNone(cycle)
        started = self.runtime.observation.heating_started
        now, wall = self.hass.loop.time(), time.time()
        self.runtime.actuator.changed_at = now - 30 * 60
        cycle.started_at = wall - 30 * 60
        self.runtime.controller.temperature = 19
        model = CurveStandards()
        model.load_runtime_samples([(20, .8), (40, 1.6), (60, 2.4)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        with patch.object(self.runtime, "_read_current_temperature"), patch.object(
                self.runtime.actuator, "request"), patch.object(
                self.runtime, "_hybrid_peak", return_value=(None, 0)) as hybrid:
            self.runtime.set_target(20)
            original = self.runtime.runtime_off_plan["planned_minutes"]
            self.runtime.set_target(20.2)
            raised = self.runtime.runtime_off_plan["planned_minutes"]
            self.runtime.set_target(19.6)
            lowered = self.runtime.runtime_off_plan["planned_minutes"]
            self.assertLess(lowered, original)
            self.assertLess(original, raised)
            self.assertIs(self.runtime.curve_tracker.cycle, cycle)
            self.assertIsNone(cycle.invalid_reason)
            self.assertEqual(self.runtime.observation.heating_started, started)
            self.runtime.actuator.changed_at = now - 44 * 60
            hybrid.return_value = ({"predicted_peak": 20.0}, 3)
            self.runtime.set_target(20.2)
            self.assertEqual(self.runtime.hybrid_control_support["reason"], "BELOW_TARGET")
            self.runtime.set_target(19.8)
            self.assertEqual(self.runtime.hybrid_control_support["action"], "early_off")
            self.assertEqual(self.runtime.decision.state, "PREDICTIVE_OFF")
            hybrid.return_value = (None, 0)
            self.runtime.actuator.changed_at = now - 45 * 60
            self.runtime.set_target(19.6)
            self.assertEqual(self.runtime.decision.state, "PREDICTIVE_OFF")
            self.runtime.controller.settings = replace(self.runtime.controller.settings, minimum_on_time=3600)
            self.runtime.set_target(19.5)
            self.assertEqual(self.runtime.decision.state, "HEATING")
        self.runtime.curve_store = None

    # Keep a complete measured heating cycle eligible after repeated target edits.
    # Related: runtime.py and curve_learning.py.
    async def test_target_edits_preserve_completed_heating_learning(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards, CurveTracker

        tracker = CurveTracker()
        tracker.seed(False, 20, 0)
        tracker.switch(True, 10, hold_settings={"target_temperature": 21})
        self.runtime.curve_tracker = tracker
        self.runtime.actuator.observed = True
        tracker.report_temperature(20.1, 310)
        with patch.object(self.runtime, "evaluate"):
            self.runtime.set_target(22)
            self.runtime.set_target(21)
        tracker.report_temperature(20.2, 610)
        tracker.switch(False, 910, response_observed=True, target_peak_temperature=21)
        for at, temperature in ((1210, 20.5), (1510, 20.3), (1810, 20.2)):
            tracker.report_temperature(temperature, at)
        # Keep heating and target-terminated OFF response as separate records.
        # Related: curve_tracker.py, curve_memory.py.
        results = tracker.take_results()
        result, = [item for item in results if item.curve_type == "WARM_HEATING"]
        cooling, = [item for item in results if item.curve_type == "COOLING"]
        self.assertEqual(CurveStandards().assess(result), (True, "ACCEPTED"))
        self.assertEqual(result.target_peak_temperature, 21)
        self.assertEqual(result.off_at - result.started_at, 900)
        self.assertEqual(cooling.end_reason, "TARGET_REACHED")
        self.assertEqual(cooling.ended_at, 1210)

    # Preserve prior faults and reject a run with unknown heater state; related: runtime.py.
    async def test_target_edit_does_not_clear_invalid_or_unknown_observation(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveTracker

        tracker = CurveTracker()
        tracker.seed(False, 20, 0)
        tracker.switch(True, 10)
        self.runtime.curve_tracker = tracker
        tracker.invalidate("SENSOR_UNAVAILABLE")
        self.runtime.actuator.observed = True
        with patch.object(self.runtime, "evaluate"):
            self.runtime.set_target(22)
            self.assertEqual(tracker.cycle.invalid_reason, "SENSOR_UNAVAILABLE")
            self.runtime.actuator.observed = None
            self.runtime.set_target(21)
        self.assertIsNotNone(tracker.cycle.invalid_reason)

    # Keep confirmed OFF forecasts through mode changes. Related: runtime.py, issue #87.
    async def test_mode_change_preserves_confirmed_off_comparison(self):
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertIs(self.runtime.actuator.observed, True)
        self.write("sensor.room", "20.5")
        await self.settle()
        self.assertIs(self.runtime.actuator.observed, False)
        off_at = self.runtime.last_off_prediction["off_at"]
        self.runtime._off_predictions = {"curve": 21.3}
        self.runtime.last_off_prediction.update(
            predictions={"curve": 21.3}, confidences={"curve": .7}, comparison_counts={"curve": 5})
        self.runtime.set_mode("off")
        await self.settle()
        self.runtime._record_peak_comparison(21.0, off_at, off_at + 600, completed_at=off_at + 900)
        comparison = self.runtime.last_peak_comparison
        self.assertEqual(comparison["predictions"], {"curve": 21.3})
        self.assertAlmostEqual(comparison["errors"]["curve"], .3)
        self.assertEqual(comparison["confidences"], {"curve": .7})
        self.assertEqual(comparison["comparison_counts"], {"curve": 5})

    # Verify a new thermostat target keeps valid OFF observations and the original comparison; related: runtime.py.
    async def test_target_change_while_off_keeps_peak_learning(self):
        await self.start_heating()
        # Seed completed ON intervals so this checks target changes on an eligible cycle.
        running = self.runtime.curve_tracker.cycle
        running.started_at -= 600
        running.heating_buckets.update({0: .1, 1: .1})
        self.write("sensor.room", "20.5")
        await self.settle()
        self.assertIs(self.runtime.actuator.observed, False)
        cycle = self.runtime.curve_tracker.cycle
        observed_off_at = self.runtime.observation.off_at
        off_at = self.runtime.last_off_prediction["off_at"]
        self.runtime._off_predictions = {"curve": 21.3}
        self.runtime._off_peak_deadlines = {"curve": self.hass.loop.time() + 600}
        original_deadlines = dict(self.runtime._off_peak_deadlines)
        self.runtime.set_target(19.5)
        self.assertIs(self.runtime.curve_tracker.cycle, cycle)
        self.assertIsNone(cycle.invalid_reason)
        self.assertIsNone(cycle.hold_exclusion)
        self.assertEqual(cycle.hold_settings["target_temperature"], 20)
        self.assertEqual(self.runtime.observation.off_at, observed_off_at)
        self.assertEqual(self.runtime._off_peak_deadlines, original_deadlines)
        for elapsed, temperature in ((610, 21.0), (620, 20.8), (630, 20.7)):
            with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=off_at + elapsed), \
                 patch.object(self.hass.loop, "time", return_value=observed_off_at + elapsed):
                self.write("sensor.room", str(temperature))
        await self.settle()
        self.assertEqual(cycle.peak_temperature, 21.0)
        comparison = self.runtime.last_peak_comparison
        self.assertAlmostEqual(comparison["off_at"], off_at, delta=0.1)
        self.assertEqual(comparison["predictions"], {"curve": 21.3})
        self.assertEqual(comparison["actual_peak"], 21.0)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=off_at + 1800), \
             patch.object(self.hass.loop, "time", return_value=observed_off_at + 1800):
            self.write("sensor.room", "20")
        await self.settle()
        self.assertEqual(cycle.hold_crossing[0], off_at + 1800)
        self.assertIs(self.runtime.actuator.observed, False)

    async def test_reselecting_preset_reapplies_configured_temperature(self):
        await self.runtime.async_start()
        for preset, target in (("home", 23), ("away", 18)):
            self.runtime.set_preset(preset)
            self.runtime.set_target(25)
            self.runtime.set_preset(preset)
            self.assertEqual(self.runtime.controller.target, target)
            self.assertEqual(self.runtime.controller.mode, "off")

    async def test_entry_unload_failure_retains_heater_owner(self):
        await self.integration.async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        runtime.actuator._timeout = 0.01
        runtime.actuator._retry_delays = (0, 0)
        self.write("sensor.room", "18")
        runtime.set_mode("auto")
        await self.settle()
        self.confirm_commands = False
        # An OFF-intent unload must still confirm OFF before releasing the heater.
        runtime.set_mode("off")
        await self.settle()
        self.assertFalse(runtime.keeps_heater_running_on_detach)
        self.assertFalse(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertEqual(self.hass.data["adaptive_floor_heating"]["owners"], {"switch.heater": "one"})
        self.assertEqual(len(self.entities), 1)

    async def test_off_mode_observes_external_heating_without_actuating(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {
            "schema_version": 1, "target": 20, "mode": "off", "faults": [], "preset": "home",
        }
        await self.runtime.async_start()
        self.write("sensor.room", "19")
        self.write("switch.heater", "on")
        await self.settle()
        self.assertTrue(self.runtime.observation.heater_state)
        self.assertFalse(self.runtime.controller.faults)
        self.assertEqual(self.runtime.decision.state, "OFF")
        self.assertEqual(self.calls, [])

    async def test_heat_mode_always_controls_and_off_mode_observes_only(self):
        await self.start_heating()
        self.runtime.set_mode("off")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        call_count = len(self.calls)
        self.write("switch.heater", "on")
        await self.settle()
        self.assertEqual(len(self.calls), call_count)
        self.assertNotIn("external_override", self.runtime.controller.faults)
        self.assertTrue(self.runtime.observation.heater_state)

    async def test_old_scalar_samples_alone_do_not_enable_new_predictive_cutoff(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("auto")
        await self.settle()
        cycle = CompletedCycle(45, 0.5, 35, 0.8)
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(cycle)
        self.write("sensor.room", "20.0")
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual(self.runtime.decision.state, "HEATING")
        self.assertEqual(self.calls[-1][1], "turn_on")
        self.assertTrue(self.runtime.actuator.observed)

    async def test_auto_cutoff_uses_matching_curve_over_aggregate_fallback(self):
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertIs(self.runtime.actuator.observed, True)
        with patch.object(self.runtime, "_apply_curve_prediction", return_value=None), \
             patch.object(self.runtime, "_apply_learned_prediction") as legacy:
            self.runtime.evaluate()
            legacy.assert_not_called()
        self.assertEqual(self.runtime.decision.state, "HEATING")

    async def test_auto_control_waits_for_residual_prediction_before_restart(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        await self.runtime.async_start()
        self.write("sensor.room", "19.9")
        self.runtime.set_mode("auto")
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(45, 1.1, 35, 0.8))
        now = self.hass.loop.time()
        self.runtime.observation.observe_heater(True, now - 900, 19)
        self.runtime.observation.observe_heater(False, now, 19.4)
        self.write("sensor.room", "19.4")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertEqual(self.runtime.decision.state, "PREDICTIVE_WAIT")
        self.assertEqual(self.calls, [])

    async def test_old_learning_does_not_block_start_without_a_coast(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        self.runtime = self.make_runtime(Settings(minimum_on_time=900, minimum_off_time=0))
        await self.runtime.async_start()
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 1, 30, 0.5))
        self.runtime.actuator.changed_at -= 86400
        self.write("sensor.room", "19.5")
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    async def test_residual_wait_expires_without_another_temperature_report(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        self.runtime = self.make_runtime(Settings(minimum_on_time=900, minimum_off_time=0))
        await self.runtime.async_start()
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 1, 0.001, 0.5))
        now = self.hass.loop.time()
        self.runtime.observation.observe_heater(True, now - 900, 19)
        self.runtime.observation.observe_heater(False, now, 19.5)
        self.write("sensor.room", "19.5")
        self.runtime.set_mode("auto")
        self.assertEqual(self.runtime.decision.state, "PREDICTIVE_WAIT")
        await asyncio.sleep(0.08)
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    async def test_residual_wait_does_not_add_already_observed_rise_twice(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        self.runtime = self.make_runtime(Settings(minimum_on_time=900, minimum_off_time=0))
        await self.runtime.async_start()
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 0.6, 30, 0.5))
        now = self.hass.loop.time()
        self.runtime.observation.observe_heater(True, now - 900, 18)
        self.runtime.observation.observe_heater(False, now, 19)
        self.write("sensor.room", "19.5")
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)

    async def test_scalar_learning_without_cooling_curve_uses_basic_start(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        self.runtime = self.make_runtime(Settings(minimum_on_time=900, minimum_off_time=0))
        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.runtime.controller.mode = "auto"
        self.runtime.controller.startup_off_seen = True
        self.states["sensor.room"] = SimpleNamespace(
            state="20.05", attributes={"device_class": "temperature", "unit_of_measurement": "°C"}
        )
        self.runtime._next_sensor_check = now
        self.runtime._read_current_temperature(now, learn=False)
        for elapsed in range(-1200, 1, 300):
            self.runtime.observation.history.add(now + elapsed, 20.05 - elapsed / 3600 * .2)
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 0.1, 20, 0.4))

        base = self.runtime.controller.decide(now, False, self.runtime.actuator.changed_at)
        self.assertEqual(self.runtime._apply_learned_prediction(base, now).state, "IDLE")
        self.runtime.evaluate()
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        self.assertEqual(self.runtime.decision.state, "IDLE")
        self.assertEqual(self.runtime.start_prediction["status"], "insufficient_data")
        self.assertEqual(self.calls, [])

    async def test_predictive_on_never_shortens_minimum_off_time(self):
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        self.runtime = self.make_runtime(Settings(minimum_off_time=60, minimum_on_time=900))
        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.runtime.controller.mode = "auto"
        self.runtime.controller.startup_off_seen = True
        self.states["sensor.room"] = SimpleNamespace(
            state="20.05", attributes={"device_class": "temperature", "unit_of_measurement": "°C"}
        )
        self.runtime._next_sensor_check = now
        self.runtime._read_current_temperature(now, learn=False)
        for elapsed in range(-1200, 1, 300):
            self.runtime.observation.history.add(now + elapsed, 20.05 - elapsed / 3600 * .2)
        self.runtime.actuator.changed_at = now - 30
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 0.1, 20, 0.4))

        self.runtime.evaluate()
        self.assertEqual(self.runtime.decision.state, "IDLE")
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.runtime._timer)
        # A safety wait remains observable without dispatch. Related: runtime.py.
        self.assertEqual(self.runtime._start_trace.last["reason"], "minimum_off")

        self.runtime.actuator.changed_at = now - 61
        base = self.runtime.controller.decide(now, False, self.runtime.actuator.changed_at)
        self.assertEqual(self.runtime._apply_learned_prediction(base, now).state, "IDLE")
        self.runtime.evaluate()
        await self.settle()
        self.assertIn(self.runtime.decision.state, ("HEATING", "IDLE"))
        self.assertEqual(self.calls, [])

    async def test_legacy_prediction_modes_restore_without_inventing_cooling_evidence(self):
        """Legacy scalar learning alone cannot justify a cooling-curve start."""
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.runtime.controller.mode = "auto"
        self.runtime.controller.startup_off_seen = True
        self.states["sensor.room"] = SimpleNamespace(
            state="20.075", attributes={"device_class": "temperature", "unit_of_measurement": "°C"}
        )
        self.runtime._next_sensor_check = now
        self.runtime._read_current_temperature(now, learn=False)
        self.runtime.observation.history.add(now - 1200, 20.1417)
        self.runtime.observation.history.add(now - 600, 20.1083)
        self.runtime.observation.history.add(now, 20.075)
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 0.1, 20, 0.4))
        base = self.runtime.controller.decide(now, False, self.runtime.actuator.changed_at)
        expected = {"eco": "IDLE", "balanced": "IDLE", "comfort": "IDLE"}
        for mode, state in expected.items():
            self.runtime.prediction_mode = mode
            self.assertEqual(self.runtime._apply_learned_prediction(base, now).state, state)
        self.runtime.prediction_mode = "balanced"
        self.assertEqual(self.runtime.snapshot()["prediction_mode"], "balanced")
        from custom_components.adaptive_floor_heating.storage import decode_state
        self.assertEqual(decode_state(self.runtime.snapshot())["prediction_mode"], "balanced")

    async def test_prediction_select_updates_runtime_and_saved_intent(self):
        await self.runtime.async_start()
        selector = self.select.PredictionModeSelect(self.entry, self.runtime)
        selector.hass = self.hass
        await selector.async_added_to_hass()
        self.assertEqual(selector.current_option, "balanced")
        await selector.async_select_option("eco")
        self.assertEqual(selector.current_option, "eco")
        self.assertEqual(self.hass.saved["adaptive_floor_heating.one.runtime"]["prediction_mode"], "eco")
        with self.assertRaises(Exception):
            await selector.async_select_option("invalid")
        await selector.async_will_remove_from_hass()

    async def test_saved_off_model_choice_is_retired(self):
        self.hass.saved["adaptive_floor_heating.one.runtime"] = {
            **self.runtime.snapshot(), "off_model": "additive",
        }
        await self.runtime.async_start()
        self.assertNotIn("off_model", self.runtime.snapshot())
        self.assertFalse(hasattr(self.runtime, "set_off_model"))
        removed, added = [], []
        registry = SimpleNamespace(async_remove=removed.append)
        registered = [
            SimpleNamespace(domain="select", unique_id="one_off_model", entity_id="select.renamed"),
            SimpleNamespace(domain="select", unique_id="other_off_model", entity_id="select.other"),
        ]
        self.entry.runtime_data = self.runtime
        with patch.object(self.select.er, "async_get", return_value=registry), \
             patch.object(self.select.er, "async_entries_for_config_entry", return_value=registered):
            await self.select.async_setup_entry(self.hass, self.entry, added.extend)
        self.assertEqual(removed, ["select.renamed"])
        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], self.select.PredictionModeSelect)

    async def test_prediction_switch_preserves_legacy_state_and_toggles(self):
        """Exercise the replacement entity and persisted intent; related: switch.py, storage.py."""
        from custom_components.adaptive_floor_heating.storage import decode_state
        for mode, expected in (("eco", False), ("balanced", True), ("comfort", True)):
            legacy = {k: v for k, v in self.runtime.snapshot().items() if k != "prediction_on"}
            legacy["prediction_mode"] = mode
            self.assertEqual(decode_state(legacy)["prediction_on"], expected)
        self.hass.saved.pop("adaptive_floor_heating.one.runtime")
        await self.runtime.async_start()
        module = importlib.import_module("custom_components.adaptive_floor_heating.switch")
        switch = module.PredictionOnSwitch(self.entry, self.runtime)
        self.assertFalse(switch.is_on)
        self.assertEqual(self.runtime.prediction_mode, "balanced")
        from homeassistant.exceptions import ServiceValidationError
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        model = CurveStandards()
        with patch.object(self.runtime, "curve_store", SimpleNamespace(model=model)):
            model.load_runtime_samples([(30, .4)] * 9)
            self.assertEqual(switch.extra_state_attributes, {"sample_count": 9, "required_runtime_samples": 10})
            with self.assertRaises(ServiceValidationError):
                await switch.async_turn_on()
            self.assertFalse(switch.is_on)
            model.load_runtime_samples([(30, .4)] * 10)
            await switch.async_turn_on()
        self.assertTrue(self.runtime.snapshot()["prediction_on"])
        self.assertEqual(self.runtime.snapshot()["prediction_mode"], "balanced")
        await switch.async_turn_off()
        self.assertFalse(switch.is_on)
        self.assertFalse(self.runtime.snapshot()["prediction_on"])

    # Exercise renewed cutoff grants with a simulated sensor. Related: predictive_off_control.py, storage.py.
    async def test_common_lag_renews_only_with_fresh_measurements(self):
        import time
        from datetime import datetime, timezone
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22
        self.runtime.controller.settings = Settings(minimum_on_time=0, minimum_off_time=0)
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 33 * 60
        model = CurveStandards()
        model.load_runtime_samples([(25, .7), (28, 1.2), (33, 1.6)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.curve_tracker.cycle = CurveCycle(
            "active", wall - 1980, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22.6, 22, wall, wall + 300,
        )
        self.runtime._runtime_off_started_at = self.runtime.actuator.changed_at
        self.runtime._runtime_off_planned_at = now
        self.runtime._next_sensor_check = now + 300
        self.runtime.runtime_off_plan = {
            "model": "runtime", "planned_minutes": 33, "planned_off_at": wall,
            "off_learning_source": "global", "outdoor_temperature": None,
            "runtime_shutdown_limits": {"mode": "regular", "source": "regular",
                "prediction_source": "regular_runtime", "binding_minimum": "configured_minimum",
                "planned_by": "model", "accepted_cycles": 10, "correction_reduction": .05},
        }
        r = self.runtime
        cycle = r.curve_tracker.cycle
        cycle.heating_buckets = dict.fromkeys(range(6), -.1)
        r.curve_store.common_on_curve = [
            {"index": i, "samples": 3, "observed_mean": 0} for i in range(9)]
        r._maximum_on_deadline = now + 660
        r.temperature_last_reported = datetime.fromtimestamp(wall, timezone.utc)
        r.curve_store.common_on_curve[5]["samples"] = 2
        self.assertIsNone(r._common_lag(cycle, 22))
        r.curve_store.common_on_curve[5]["samples"] = 3
        self.assertIsNone(r._common_lag(cycle, 23))
        self.assertIsNone(r._common_lag(cycle, 22.1))
        with patch.object(r, "_hybrid_peak", return_value=(None, 4)):
            for step, expected in enumerate((5, 10, 11)):
                offset = step * 300
                with patch.object(time, "time", return_value=wall + offset):
                    if step:
                        cycle.heating_buckets[5 + step] = 0
                        self.assertIsNone(r._common_lag(cycle, 22))
                    r.temperature_last_reported = datetime.fromtimestamp(wall + offset, timezone.utc)
                    r._next_sensor_check = now + offset + 300
                    for _ in range(2):
                        r._apply_curve_prediction(Decision(True, "HEATING"), now + offset)
                    plan = r.runtime_off_plan
                    self.assertEqual(plan["common_extension"], expected)
                    self.assertEqual(plan["planned_minutes"], 33 + expected)
                    self.assertEqual(_decode_runtime_off_plan(plan)["original_planned_minutes"], 33)
                    self.assertIsNone(_decode_runtime_off_plan(dict(plan, common_gap=-1)))

        # A 21-minute plan grants 4.2 minutes first, then 5 at the next observed cutoff.
        # Related: predictive_off_control.py, curve_tracker.py.
        r.actuator.changed_at = r._runtime_off_started_at = now - 1260
        r._runtime_off_planned_at = now
        short_plan = {"model": "runtime", "planned_minutes": 21, "planned_off_at": wall,
                      "off_learning_source": "global", "outdoor_temperature": None}
        r.runtime_off_plan = short_plan.copy()
        cycle.started_at = wall - 1260
        cycle.heating_buckets = dict.fromkeys(range(4), -.15)
        r.temperature_last_reported = datetime.fromtimestamp(wall, timezone.utc)
        r._next_sensor_check = now + 300
        with patch.object(r, "_hybrid_peak", return_value=({"predicted_peak": 24}, 4)):
            r._apply_curve_prediction(Decision(True, "HEATING"), now)
            # A measured lag is reviewed even without a forecast deficit (dev.101).
            # Related: predictive_off_control.py, peak_prediction.py.
            self.assertAlmostEqual(r.runtime_off_plan["common_extension"], 4.2)
            self.assertAlmostEqual(r.runtime_off_plan["planned_minutes"], 25.2)
        r._runtime_off_planned_at = now
        r.runtime_off_plan = short_plan.copy()
        with patch.object(r, "_hybrid_peak", return_value=(None, 4)):
            r._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertAlmostEqual(r.runtime_off_plan["common_extension"], 4.2)
            with patch.object(time, "time", return_value=wall + 252):
                cycle.heating_buckets[4] = 0
                r.temperature_last_reported = datetime.fromtimestamp(wall + 252, timezone.utc)
                r._next_sensor_check += 300
                r._apply_curve_prediction(Decision(True, "HEATING"), now + 252)
                self.assertAlmostEqual(r.runtime_off_plan["common_extension"], 9.2)

    # Verify bounded hybrid extensions and duplicate sensor checks; related: predictive_off_control.py, storage.py.
    async def test_hybrid_extension_is_bounded_and_survives_curve_end(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22
        self.runtime.controller.settings = Settings(minimum_on_time=0, minimum_off_time=0)
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 33 * 60
        model = CurveStandards()
        model.load_runtime_samples([(25, .7), (28, 1.2), (33, 1.6)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.curve_tracker.cycle = CurveCycle(
            "active", wall - 1980, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            21, 22, wall, wall + 300,
        )
        self.runtime._runtime_off_started_at = self.runtime.actuator.changed_at
        self.runtime._runtime_off_planned_at = now
        self.runtime._next_sensor_check = now + 300
        self.runtime.runtime_off_plan = {
            "model": "runtime", "planned_minutes": 33, "planned_off_at": wall,
            "off_learning_source": "global", "outdoor_temperature": None,
            "runtime_shutdown_limits": {"mode": "regular", "source": "regular",
                "prediction_source": "regular_runtime", "binding_minimum": "configured_minimum",
                "planned_by": "model", "accepted_cycles": 10, "correction_reduction": .05},
        }
        with patch.object(self.runtime, "_hybrid_peak", return_value=({"predicted_peak": 22.5}, 4)):
            # A saving reprice cannot reopen the extension budget; related: storage.py.
            self.runtime.runtime_off_plan.update(sunrise_anticipated=True, sunrise_no_extension=True,
                                                 sunrise_prior_extension=2.0)
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertAlmostEqual(self.runtime.runtime_off_plan["extension_minutes"], 2.95)
            self.assertTrue(_decode_runtime_off_plan(self.runtime.runtime_off_plan)["sunrise_no_extension"])
            self.runtime.runtime_off_plan["planned_minutes"] = 33
            self.runtime.runtime_off_plan["planned_off_at"] = wall
            self.runtime._runtime_off_planned_at = now
            for key in ("original_planned_minutes", "extension_minutes", "extension_check"):
                self.runtime.runtime_off_plan.pop(key, None)
            for key in ("sunrise_anticipated", "sunrise_no_extension", "sunrise_prior_extension"):
                del self.runtime.runtime_off_plan[key]
            result = self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertTrue(result.heating)
            plan = self.runtime.runtime_off_plan
            self.assertAlmostEqual(plan["extension_minutes"], 4.95)
            self.assertAlmostEqual(self.runtime._runtime_off_planned_at - now, 297)
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertAlmostEqual(plan["extension_minutes"], 4.95)
            restored = _decode_runtime_off_plan(plan)
            self.assertAlmostEqual(restored["original_planned_minutes"], 33)
            self.assertAlmostEqual(restored["extension_minutes"], 4.95)
            invalid = dict(plan, extension_minutes=5, planned_minutes=38)
            self.assertIsNone(_decode_runtime_off_plan(invalid))
        # Two distinct sensor checks can consume the fixed cap; repeated calls cannot.
        # Related: runtime.py, predictive_off_control.py.
        self.runtime.actuator.changed_at = now - 45 * 60
        self.runtime._runtime_off_started_at = self.runtime.actuator.changed_at
        self.runtime._runtime_off_planned_at = now + 301
        self.runtime._maximum_on_deadline = None
        self.runtime._next_sensor_check = now + 300
        model.load_runtime_samples([(25, .7), (50, 2), (100, 3)])
        self.runtime.runtime_off_plan = {"model": "runtime", "planned_minutes": 50,
            "planned_off_at": wall + 301, "off_learning_source": "global", "outdoor_temperature": None,
            "runtime_shutdown_limits": {"accepted_cycles": 9}}
        with patch.object(self.runtime, "_hybrid_peak", return_value=({"predicted_peak": 22.5}, 4)), \
             patch("custom_components.adaptive_floor_heating.predictive_off_control.time.time", return_value=wall) as clock:
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertNotIn("extension_minutes", self.runtime.runtime_off_plan)
            # Check both sides of the rounded 300.00 s gate. Related: predictive_off_control.py.
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now + 0.994)
            self.assertNotIn("extension_minutes", self.runtime.runtime_off_plan)
            clock.return_value = wall + 1
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now + 0.996)
            self.assertEqual(self.runtime.runtime_off_plan["extension_minutes"], 5)
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now + 1)
            self.assertEqual(self.runtime.runtime_off_plan["extension_minutes"], 5)
            self.runtime._next_sensor_check = now + 600
            clock.return_value = wall + 301
            self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now + 301)
            self.assertEqual(self.runtime.runtime_off_plan["extension_minutes"], 10)

    # Recompute the workday loss horizon at each cutoff. Related: departure_cooling.py, predictive_off_control.py.
    async def test_workday_dynamic_peak_and_departure(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan, _valid_off_control

        r = self.runtime
        await r.async_start()
        now, wall = self.hass.loop.time(), time.time()
        r.controller.mode = "auto"
        r.controller.target, r.controller.temperature = 23, 22.8
        r.controller.settings = Settings(hot_tolerance=.5, cold_tolerance=.5, minimum_on_time=0, minimum_off_time=0)
        r.automatic_saving = r.actuator.observed = True
        r.actuator.changed_at = r._runtime_off_started_at = now - 46*60
        r._runtime_off_planned_at, r._maximum_on_deadline = now, now + 900
        model = CurveStandards()
        model.load_runtime_samples([(m, m*.03, None, wall-9000-m) for m in range(35, 70, 5)])
        holds = [dict(completed=True, peak_confirmed=True, start=22.6, off=22.8, peak=23.5,
                      lag=20, outdoor=-9, cooling=dict.fromkeys(range(6), -.1), target_temperature=22.8,
                      boiler_on_seconds=m*60, hold_seconds=(m+80)*60) for m in (44, 46, 50, 52)]
        r.curve_store = SimpleNamespace(model=model, morning_holds=holds, common_on_curve=[
            {"index": i, "samples": 10, "observed_mean": .2} for i in range(12)])
        cycle = r.curve_tracker.cycle = CurveCycle("act", wall-46*60, "THRESHOLD_START", "BALANCED",
                                                   "WARM_HEATING", 22.6, 22.8, wall, wall+300)
        cycle.heating_buckets = dict.fromkeys(range(9), 0.)
        cycle.heating_buckets[0] = .2
        plan = r.runtime_off_plan = dict(model="runtime", planned_minutes=46, planned_off_at=wall,
            original_planned_minutes=41, extension_minutes=5, off_learning_source="global", outdoor_temperature=-10,
            runtime_shutdown_limits=dict(mode="regular", source="regular", prediction_source="regular_runtime",
                                         binding_minimum="configured_minimum", planned_by="model", accepted_cycles=12))
        forecast = dict(outdoor_status="untrained", nearby_samples=6, duration_extrapolated=False,
                        predicted_peak=23.)
        with (patch.object(r, "_hybrid_peak", return_value=(forecast, 6)), patch("time.time") as clock,
              patch.object(r, "_optional_temperature", return_value=-10),
              patch.object(r.controller, "start_tolerance", return_value=.5)):
            # A short remaining window caps the grant even when hold coverage is missing.
            initial = plan.copy()
            clock.return_value = wall
            r.morning_plan = dict(kind="workday", status="ready", deadline=wall+90)
            r.temperature_last_reported = datetime.fromtimestamp(wall, UTC)
            r._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertAlmostEqual(plan["planned_minutes"], 47.5)
            self.assertEqual(_decode_runtime_off_plan(plan)["workday_deadline"], wall+90)
            r.morning_plan = dict(status="ended")
            clock.return_value = wall+90
            self.assertFalse(r._apply_curve_prediction(Decision(True, "HEATING"), now+90).heating)
            r.runtime_off_plan = plan = initial
            r._runtime_off_planned_at = now
            for step, offset in enumerate((0, 300, 360)):
                clock.return_value = wall + offset
                r.morning_plan = dict(kind="workday", status="ready", deadline=wall+3000)
                r.temperature_last_reported = datetime.fromtimestamp(wall+offset, UTC)
                if step == 1:
                    cycle.heating_buckets[9] = 0
                    forecast["predicted_peak"] = 23.07
                if step == 2:
                    forecast["predicted_peak"] = 23.2
                result = r._apply_curve_prediction(Decision(True, "HEATING"), now+offset)
                support = r.hybrid_control_support
                self.assertNotIn("workday_target", support)
                self.assertEqual(plan["planned_minutes"], 51)
                self.assertTrue(_valid_off_control(support))
                self.assertIsNotNone(_decode_runtime_off_plan(plan))
                self.assertEqual(result.heating, step == 0)
        r.curve_store = None

    # Exercise fresh inverse grants and bounded fallback. Related: predictive_off_control.py, storage.py.
    async def test_dynamic_cutoff_rechecks_measured_curve(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan, _valid_off_control

        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.controller.target = 23
        r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=0, minimum_off_time=0)
        r.controller.temperature = 22.6
        r.actuator.changed_at = r._runtime_off_started_at = now - 46 * 60
        r._runtime_off_planned_at = now
        r._maximum_on_deadline = now + 900
        model = CurveStandards()
        samples = [(m, m*.03, None, wall-9000-m) for m in (35, 40, 45, 50, 55, 60, 65)]
        model.load_runtime_samples(samples)
        r.curve_store = SimpleNamespace(model=model, common_on_curve=[
            {"index": i, "samples": 10, "observed_mean": .2} for i in range(12)])
        cycle = r.curve_tracker.cycle = CurveCycle("act", wall-46*60, "THRESHOLD_START", "BALANCED",
                                                   "WARM_HEATING", 22.6, 22.6, wall, wall+300)
        cycle.heating_buckets = dict.fromkeys(range(9), 0.)
        plan = r.runtime_off_plan = dict(model="runtime", planned_minutes=46, planned_off_at=wall,
                                       original_planned_minutes=41, extension_minutes=5,
                                       off_learning_source="global", outdoor_temperature=-10)
        forecast = dict(outdoor_status="untrained", nearby_samples=6, duration_extrapolated=False,
                        predicted_peak=23.4, outdoor_correction=.1, reaction_correction=.01)
        r.morning_plan = dict(status="disabled", floor=22.5,
                              candidates=[dict(minutes=35, required_peak=23.1, predicted_peak=23.2)])
        common = dict(report=wall, bucket=9)
        def grant(**changes):
            return r._dynamic_extension(plan, model, dict(forecast, **changes), common, .3, now)
        for changes in (dict(outdoor_status="learned"), dict(outdoor_status="missing"),
                        dict(nearby_samples=2), dict(duration_extrapolated=True)):
            self.assertEqual(grant(**changes), 0)
        self.assertEqual(r._dynamic_extension(plan, model, forecast, None, .3, now), 0)
        self.assertEqual(r._dynamic_extension(plan, model, forecast, common, 2, now), 0)
        model.load_runtime_samples(samples[:2])
        self.assertEqual(grant(), 0)
        model.load_runtime_samples(samples)
        r._maximum_on_deadline = now + 90
        self.assertAlmostEqual(grant(), 1.5)
        r._maximum_on_deadline = now + 900
        r.controller.mode = "auto"
        with patch.object(r, "_hybrid_peak", return_value=(forecast, 6)), patch("time.time") as clock, \
                patch.object(r, "_queue_operation") as queue:
            for step, minutes in enumerate((51, 53, 53)):
                offset = (0, 300, 421)[step]
                clock.return_value = wall + offset
                r.temperature_last_reported = datetime.fromtimestamp(wall + offset, UTC)
                if step == 1:
                    cycle.heating_buckets[9] = 0
                    forecast["predicted_peak"] = 23.64
                result = r._apply_curve_prediction(Decision(True, "HEATING"), now+offset)
                r._record_extension_review(result, now+offset, wall+offset)
                r._record_extension_review(result, now+offset+.01, wall+offset+.01)
                self.assertAlmostEqual(plan["planned_minutes"], minutes)
                self.assertEqual(result.state, "PREDICTIVE_OFF" if step == 2 else "HEATING")
                self.assertTrue(_valid_off_control(r.hybrid_control_support))
                self.assertAlmostEqual(_decode_runtime_off_plan(plan)["dynamic_extension"], minutes-46)
                self.assertIsNone(_decode_runtime_off_plan(dict(plan, dynamic_extension=100)))
            rows = r.hybrid_control_support["extension_history"]["reviews"]
            self.assertEqual(len(rows), 3)
            for key, expected in (("granted_minutes", [5, 2, 0]),
                                  ("dynamic_extension_minutes", [5, 7, 7]), ("planned_minutes", [51, 53, 53])):
                for row, number in zip(rows, expected):
                    self.assertAlmostEqual(row[key], number)
            self.assertEqual([row["reason"] for row in rows], ["DYNAMIC_EXTENSION", "DYNAMIC_EXTENSION", "NO_NEW_INTERVAL"])
            self.assertAlmostEqual(rows[0]["required_rise"], rows[0]["curve_rise"] + rows[0]["deficit"])
            self.assertTrue(rows[0]["curve_points"])
            self.assertAlmostEqual(rows[0]["forecast"]["outdoor_correction"], .1)
            self.assertAlmostEqual(rows[0]["forecast"]["reaction_correction"], .01)
            self.assertAlmostEqual(rows[0]["forecast"]["common_curve_correction"], -.2)
            self.assertEqual(rows[0]["saving"]["candidates"][0]["required_peak"], 23.1)
            self.assertEqual(rows[0]["common"]["reason"], "ELIGIBLE")
            self.assertEqual([call.args[0] for call in queue.call_args_list], ["off_extension_review"] * 3)
            # A restored diagnostic history deduplicates the same review without affecting the reservation.
            from custom_components.adaptive_floor_heating.extension_history import ExtensionHistory
            from custom_components.adaptive_floor_heating.storage import decode_state
            restored = decode_state(r.snapshot())["operating_state"]
            r._extension_history = ExtensionHistory(restored["extension_history"])
            r._record_extension_review(result, now+421, wall+421)
            self.assertEqual(queue.call_count, 3)
            self.assertAlmostEqual(restored["runtime_off_plan"]["dynamic_extension"], 7)
            result = r._apply_curve_prediction(Decision(True, "HEATING"), now+422)
            r._record_extension_review(result, now+422, wall+422)
            blocked = r._extension_history.snapshot()["reviews"][-1]
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["dynamic_reason"], "NO_NEW_INTERVAL")
            self.assertEqual(blocked["granted_minutes"], 0)
        r.curve_store = None

    # Exercise final command freezing and delayed confirmation with virtual switches. Related: runtime.py, storage.py.
    async def test_extension_evidence_final_stop_and_write_failure(self):
        import time
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.storage import decode_state

        await self.start_heating()
        r = self.runtime
        r.controller.mode = "auto"
        with patch.object(r, "_queue_operation", side_effect=OSError("test write failure")), \
                self.assertLogs("custom_components.adaptive_floor_heating.runtime", level="WARNING"):
            # Exercise a real review write, not an intentionally excluded polling row.
            # Related: extension_history.py.
            r._extension_review_context = dict(status="blocked", reason="NO_NEW_REPORT", path="none")
            r._record_extension_review(r.decision, self.hass.loop.time(), time.time())
        self.assertTrue(r.decision.heating)
        self.assertFalse(r.controller.faults)
        self.assertTrue(r.actuator.desired)
        async def failed_write():
            raise OSError("test asynchronous write failure")
        with self.assertLogs("custom_components.adaptive_floor_heating.runtime", level="WARNING"):
            r._track_operation(failed_write())
            await self.settle()
        self.assertTrue(r.decision.heating)
        self.assertFalse(r.controller.faults)
        with patch.object(r._extension_history, "append", side_effect=ValueError("test damaged evidence")), \
                self.assertLogs("custom_components.adaptive_floor_heating.runtime", level="WARNING"):
            r.evaluate()
        self.assertTrue(r.decision.heating)
        self.assertFalse(r.controller.faults)
        self.confirm_commands = False
        r.controller.temperature = r.controller.stop_target() + .1
        r._next_sensor_check = self.hass.loop.time() + 300
        r.evaluate()
        self.assertEqual(r.decision.state, "IDLE")
        frozen = deepcopy(r._predictive_stop.forecast["off_control"]["extension_history"])
        self.assertEqual(frozen["reviews"][-1]["decision"], "IDLE")
        self.assertEqual(frozen["reviews"][-1]["command"], "off")
        self.assertEqual(decode_state(r.snapshot())["operating_state"]["predictive_stop"]
                         ["forecast"]["off_control"]["extension_history"], frozen)
        await self.settle()
        r.evaluate()
        self.assertEqual(r._extension_history.snapshot(), frozen)
        self.write("switch.heater", "off")
        await self.settle()
        self.assertEqual(r.last_off_prediction["off_control"]["extension_history"], frozen)
        self.assertEqual(decode_state(r.snapshot())["last_off_prediction"]["off_control"]["extension_history"], frozen)
        off_at = r.last_off_prediction["off_at"]
        r._record_peak_comparison(23.5, off_at, off_at+300, completed_at=time.time()+600)
        self.assertEqual(r.last_peak_comparison["off_control"]["extension_history"], frozen)

    # Restore evidence independently of startup heater reconciliation. Related: extension_history.py, storage.py.
    async def test_extension_evidence_restarts_and_clears_on_reset(self):
        from test_extension_history import example_history
        from custom_components.adaptive_floor_heating.extension_history import ExtensionHistory

        await self.start_heating()
        history = example_history()
        self.runtime._extension_history = ExtensionHistory(history)
        await self.runtime._persist()
        await self.runtime._close()
        self.runtime = self.make_runtime()
        await self.runtime.async_start()
        self.assertEqual(self.runtime._extension_history.snapshot(), history)
        await self.runtime._finish_learning_reset()
        self.assertIsNone(self.runtime._extension_history.snapshot())

    # Match recorded commands to the final safety gate. Related: runtime.py, extension_history.py.
    async def test_protective_off_evidence_bypasses_target_buffer(self):
        await self.start_heating()
        r = self.runtime
        r.controller.mode = "auto"
        r.climate_targets = (18, 30)
        r._climate_target_timer = self.hass.loop.call_later(3600, lambda: None)
        r._maximum_on_deadline = self.hass.loop.time()-1
        try:
            with patch.object(r, "_queue_operation") as queue, patch.object(r.actuator, "request") as dispatch:
                r.evaluate()
                self.assertEqual(r.decision.state, "MAXIMUM_RUNTIME_LIMIT")
                self.assertFalse(dispatch.call_args.args[0])
            rows = [call.args[2]["review"] for call in queue.call_args_list if call.args[0] == "off_extension_review"]
            self.assertEqual(rows[-1]["command"], "off")
        finally:
            r.climate_targets = None

    # Preserve accepted/rejected reprices without logging discarded trial plans. Related: predictive_off_control.py.
    async def test_reprice_evidence_preserves_original_reservation(self):
        import time
        await self.start_heating()
        r = self.runtime
        r.controller.mode, r.sunrise_enabled = "auto", True
        for rejected in (False, True):
            r._sunrise_anticipated = False
            r._pending_plan_changes = []
            r.runtime_off_plan = dict(model="runtime", planned_minutes=65, planned_off_at=time.time()+3600,
                                     original_planned_minutes=60, extension_minutes=5,
                                     off_learning_source="global", outdoor_temperature=None)
            r._runtime_off_started_at = r.actuator.changed_at
            r._runtime_off_planned_at = self.hass.loop.time()+3600
            def model_forecast(model, decision, now):
                if r.runtime_off_plan is None:
                    if rejected:
                        return None
                    r._runtime_off_started_at = r.actuator.changed_at
                    r._runtime_off_planned_at = now+1800
                    r.runtime_off_plan = dict(model="runtime", planned_minutes=30, planned_off_at=time.time()+1800,
                                              off_learning_source="global", outdoor_temperature=None)
                return decision
            with self.subTest(rejected=rejected), patch.object(r, "_queue_operation") as queue, \
                    patch.object(r, "_safe_model_prediction", side_effect=model_forecast), \
                    patch.object(r, "_saving_window_overlaps", return_value=True), \
                    patch.object(r, "_saving_daylight", return_value=False), \
                    patch.object(r, "_sunrise_ready", return_value=True):
                r.evaluate()
                events = [call.args[2] for call in queue.call_args_list if call.args[0] == "off_plan_change"]
                change, = events[-1]["changes"]
                self.assertEqual(change["before"]["planned_minutes"], 65)
                self.assertEqual(change["after"]["planned_minutes"], 65 if rejected else 30)
                self.assertEqual(change["reason"], "SUNRISE_REPRICE_REJECTED" if rejected else "SUNRISE_REPRICED")
                self.assertFalse(r._pending_plan_changes)

    # Attribute a residual wait and its release to the actual forecast. Related: start_learning.py.
    async def test_residual_wait_evidence_keeps_peak_and_deadline(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.observation.off_at, r.observation._off_temperature = now-300, 22.6
        r.controller.target, r.controller.temperature = 23, 22.6
        r._off_predictions, r._off_peak_deadlines = {"curve": 23.8}, {"curve": now+600}
        r.start_prediction = dict(status="blocked", predicted_minimum=None)
        r._residual_wait_context = None
        with patch.object(r, "_queue_operation") as queue, patch.object(r, "_observe_start_delay"), \
                patch("time.time", return_value=wall):
            decision = r._wait_after_off(now, "curve")
            r._record_start_decision(decision, now, False, False)
            saved = queue.call_args.args[2]["residual_wait"]
            self.assertEqual(saved["selected"], "curve")
            self.assertEqual(saved["attempts"][0]["predicted_peak"], 23.8)
            # Persisted operating timers use whole wall-clock seconds. Related: runtime.py _mono_to_wall.
            self.assertAlmostEqual(saved["attempts"][0]["deadline"], wall+600, delta=1)
        r._residual_wait_context = None
        with patch.object(r, "_queue_operation") as queue, patch.object(r, "_observe_start_delay"), \
                patch("time.time", return_value=wall+601):
            self.assertIsNone(r._wait_after_off(now+601, "curve"))
            r._record_start_decision(Decision(False, "IDLE"), now+601, False, False)
            self.assertEqual(queue.call_args.args[2]["residual_wait"]["attempts"][0]["reason"], "DEADLINE_EXPIRED")

    # Distinguish formerly identical common-evidence failures. Related: predictive_off_control.py.
    async def test_common_exclusion_evidence_distinguishes_guards(self):
        from copy import deepcopy
        r, wall = self.runtime, 100000
        cycle = SimpleNamespace(baseline=22.6, invalid_reason=None, off_at=None, started_at=wall-2400,
                                heating_buckets=dict.fromkeys(range(8), 0.0))
        curve = [dict(index=i, samples=6, observed_mean=.2) for i in range(8)]
        for case, reason in (("stale", "STALE_REPORT"), ("gap", "MISSING_INTERVAL"),
                             ("samples", "TOO_FEW_COMMON_SAMPLES")):
            sample = deepcopy(cycle)
            r.curve_store = SimpleNamespace(common_on_curve=deepcopy(curve))
            r.temperature_last_reported = datetime.fromtimestamp(wall-300 if case == "stale" else wall, UTC)
            if case == "gap":
                sample.heating_buckets.pop(4)
            if case == "samples":
                r.curve_store.common_on_curve[-1]["samples"] = 2
            details = {}
            with self.subTest(case=case), patch("time.time", return_value=wall):
                self.assertIsNone(r._common_curve_evidence(sample, evidence=details))
                self.assertEqual(details["reason"], reason)
        r.curve_store = None

    # Keep the scheduled action while freezing the corrected forecast. Related: predictive_off_control.py, runtime.py.
    async def test_corrected_hybrid_at_runtime_cutoff(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample, valid_forecast

        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.controller.target = 23
        r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=0, minimum_off_time=0)
        r.controller.temperature = 22.6
        r.actuator.changed_at = now - 46 * 60
        model = CurveStandards()
        model.peak_samples = [sample(22.6, 22.6, 23.4, d, None, wall - 8000 - d)
                              for d in (35, 40, 45, 50, 55)]
        model.load_runtime_samples([(35, .7), (45, 1.1), (55, 1.4)])
        r.curve_store = SimpleNamespace(model=model, common_on_curve=[
            {"index": i, "samples": 21, "observed_mean": .205} for i in range(9)])
        cycle = r.curve_tracker.cycle = CurveCycle("act", wall-46*60, "THRESHOLD_START", "BALANCED",
                                                   "WARM_HEATING", 22.6, 22.6, wall, wall+300)
        cycle.heating_buckets = dict.fromkeys(range(9), 0.)
        r._runtime_off_started_at = r.actuator.changed_at
        r._runtime_off_planned_at = now
        r._maximum_on_deadline = now
        r.runtime_off_plan = dict(model="runtime", planned_minutes=46, planned_off_at=wall,
                                  original_planned_minutes=41, extension_minutes=5,
                                  off_learning_source="global", outdoor_temperature=None)
        with patch("time.time", return_value=wall):
            for age in (300, 0):
                r.temperature_last_reported = datetime.fromtimestamp(wall-age, UTC)
                result = r._apply_curve_prediction(Decision(True, "HEATING"), now)
                self.assertEqual(result.state, "PREDICTIVE_OFF")
                live = r.off_prediction
                self.assertEqual(live["off_control"]["action"], "plan_off")
                self.assertEqual(live["off_model"], "runtime" if age else "hybrid")
                # Display selection must not override stale-evidence control admission or runtime evidence.
                # Related: peak_prediction.py primary_peak_snapshot and curve_storage.py accuracy.
                self.assertEqual(live["primary_forecast"]["model"], "hybrid")
                self.assertEqual(live["runtime_forecast"]["model"], "runtime")
                if age:
                    self.assertIn("residual_preview", live)
                    self.assertEqual(live["primary_forecast"]["predicted_peak"], live["residual_preview"]["predicted_peak"])
                    self.assertEqual(live["runtime_forecast"]["predicted_peak"], live["predicted_peak"])
                    continue
                self.assertNotIn("residual_preview", live)
                self.assertTrue(valid_forecast(live["peak_forecast"]))
                self.assertAlmostEqual(live["peak_forecast"]["common_curve_correction"], -.205)
                with patch.object(model, "peak_delay_minutes", return_value=90):
                    self.assertAlmostEqual(r._predict_both_off(now, live_forecast=live)["curve"], 23.195)
                    self.assertNotIn("curve", r._off_peak_deadlines)
        r.curve_store = None

    # Verify final requests across restart and shifting weather; related: runtime.py, storage.py.
    # Freeze runtime-only schedules before delayed OFF, then retain them in saved comparisons.
    # Related: storage.py _valid_off_control and panel.js stopPlans.
    async def test_runtime_stop_schedule_survives_delayed_off_and_comparison(self):
        import time
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.storage import decode_state

        await self.start_heating()
        r = self.runtime
        r.actuator._timeout = 1
        r.controller.mode = "auto"
        now, wall = self.hass.loop.time(), time.time()
        r._next_sensor_check = now + 300
        r.runtime_off_plan = dict(model="runtime", planned_minutes=40, planned_off_at=wall,
                                 original_planned_minutes=35, extension_minutes=5, off_learning_source="global")
        r._runtime_off_started_at = r.actuator.changed_at
        r._runtime_off_planned_at = now
        control = dict(action="plan_off", reason="EXTENSION_LIMIT", comparable_cycles=0,
                       planned_minutes=40, extension_minutes=5, forecast_available=False)
        live = dict(model="curve", off_model="runtime", predicted_peak=24.8, generated_at=wall,
                    off_control=control, advance_minutes=0,
                    residual_preview=dict(kind="weighted_residual_v1", temperature=22.3, base_residual=1.1,
                                          predicted_peak=23.4, sample_count=3, nearby_samples=3, weight_sum=3),
                    primary_forecast=dict(model="hybrid", source="residual_preview", predicted_peak=23.4, generated_at=wall),
                    runtime_forecast=dict(model="runtime", source="prediction", predicted_peak=24.8, generated_at=wall))
        self.confirm_commands = False
        def scheduled_stop(*args):
            r.off_prediction = deepcopy(live)
            return Decision(False, "PREDICTIVE_OFF")
        with patch.object(r, "_apply_curve_prediction", side_effect=scheduled_stop), \
                patch("time.time", return_value=wall):
            r.evaluate()
        frozen = deepcopy(r._predictive_stop.forecast["off_control"])
        self.assertEqual(frozen["initial_off_at"], wall-300)
        self.assertEqual(frozen["planned_off_at"], wall)
        self.assertEqual(frozen["decision_at"], wall)
        persisted = decode_state(r.snapshot())["operating_state"]["predictive_stop"]["forecast"]["off_control"]
        self.assertEqual(persisted, frozen)
        await self.settle()
        with patch("time.time", return_value=wall+60):
            self.write("switch.heater", "off", sample=False)
        await self.settle()
        confirmed = r.last_off_prediction["off_control"]
        self.assertEqual({key: confirmed[key] for key in frozen}, frozen)
        self.assertNotIn("decision_forecast", r.last_off_prediction)
        self.assertEqual(decode_state(r.snapshot())["last_off_prediction"]["off_control"], confirmed)
        off_at = r.last_off_prediction["off_at"]
        r._record_peak_comparison(23.5, off_at, off_at+300, completed_at=wall+600)
        self.assertEqual(r.last_peak_comparison["off_control"], confirmed)
        # Freeze representative and auxiliary forecasts at request time across delayed OFF/restart.
        # Related: storage.py snapshot validation and curve_storage.py representative accuracy.
        for key in ("primary_forecast", "runtime_forecast"):
            self.assertEqual(r.last_off_prediction[key], live[key])
            self.assertEqual(decode_state(r.snapshot())["last_off_prediction"][key], live[key])
            self.assertEqual(r.last_peak_comparison[key], live[key])
        self.assertEqual(r.last_off_prediction["predictions"]["curve"], 24.8)

    # Reproduce a stale cached report at a real cutoff with a fresher HA value and report time.
    # Related: runtime.py evaluate, predictive_off_control.py _common_curve_evidence/_hybrid_peak.
    async def test_latest_sensor_value_reaches_real_hybrid_cutoff(self):
        import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample
        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.controller.mode, r.controller.target, r.controller.temperature = "auto", 22.5, 22.3
        r._next_sensor_check = now+300
        r._curve_cleanup_at = now+86400
        r.actuator.changed_at = now-46*60
        model = CurveStandards()
        model.peak_samples = [sample(22.6, 22.6, 23.4, d, None, wall-8000-d) for d in (35,40,45,50,55)]
        model.load_runtime_samples([(35,.7),(45,1.1),(55,1.4)])
        r.curve_store = SimpleNamespace(model=model, common_on_curve=[
            dict(index=i, samples=21, observed_mean=.205) for i in range(9)])
        cycle = r.curve_tracker.cycle = CurveCycle("fresh-cutoff",wall-46*60,"THRESHOLD_START","BALANCED",
            "WARM_HEATING",22.6,22.6,wall,wall+300)
        cycle.heating_buckets = dict.fromkeys(range(9),0.)
        r.runtime_off_plan = dict(model="runtime",planned_minutes=46,planned_off_at=wall,
            original_planned_minutes=41,extension_minutes=5,off_learning_source="global",outdoor_temperature=None)
        r._runtime_off_started_at, r._runtime_off_planned_at = r.actuator.changed_at, now
        r._maximum_on_deadline = now+3600
        r.temperature_last_reported = datetime.fromtimestamp(wall-2064,UTC)
        self.write("sensor.room","22.6",sample=False)
        self.states["sensor.room"].last_reported = datetime.fromtimestamp(wall-10,UTC)
        try:
            with patch("time.time",return_value=wall), patch.object(r.actuator,"request") as request:
                r.evaluate()
                self.assertFalse(request.call_args.args[0])
            self.assertEqual(r.off_prediction["off_model"],"hybrid")
            self.assertEqual(r.off_prediction["peak_forecast"]["temperature"],22.6)
            self.assertAlmostEqual(r.off_prediction["predicted_peak"],23.195)
            self.assertEqual(r._next_sensor_check,now+300)
        finally:
            r.curve_store = None

    async def test_weather_shift_cannot_reopen_a_completed_extension(self):
        import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample
        from custom_components.adaptive_floor_heating.storage import _valid_off_control

        await self.start_heating()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        r.controller.mode = "auto"
        r.controller.target = 23
        r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=0, minimum_off_time=0)
        r.actuator.changed_at = now - 36 * 60
        model = CurveStandards()
        model.peak_samples = [sample(21, 22.5, 22.8, d, 5, wall - 8000 - d)
                              for d in (25, 26, 34, 35, 44, 45, 52, 54, 60, 65, 70)]
        model.load_runtime_samples([(25, .7), (28, 1.2), (45, 1.6), (70, 2.1)])
        # Cross the measured ±5 C limit at 5.0 C. Related: outdoor_learning.py.
        model.shortfall_samples = [(37, 22.2, 23.5, None, wall-8000), (50, 22.2, 23.5, 10, wall-9000)]
        r.curve_store = SimpleNamespace(model=model)
        r.curve_tracker.cycle = CurveCycle("act", wall-2160, "THRESHOLD_START", "BALANCED",
                                           "WARM_HEATING", 22.2, 22.5, wall, wall+300)
        with (patch.object(r.actuator, "request") as request, patch.object(self.hass.loop, "time") as clock,
              patch("time.time") as wallclock, patch.object(r.curve_tracker, "heating_weather") as weather):
            for minute, expected in ((36, 42), (37, 47), (42, 50.4), (46, 50.4), (50.4, 50.4), (51, 50.4)):
                clock.return_value = now + (minute-36)*60
                wallclock.return_value = wall + (minute-36)*60
                r._next_sensor_check = now + (((minute-36)//5)+1)*300
                r._curve_cleanup_at = clock.return_value + 500
                r.controller.report_temperature(22.5, clock.return_value)
                weather.return_value = 4.9 if minute < 42 else 5.1
                if minute == 37:
                    r._restored_runtime_off_plan = True
                r.evaluate()
                control = r.hybrid_control_support
                self.assertTrue(_valid_off_control(control))
                self.assertAlmostEqual(control["planned_minutes"], expected)
                self.assertAlmostEqual(control["original_planned_minutes"], 42)
                self.assertEqual(request.call_args.args[0], minute < 50.4)
                if minute >= 50.4:
                    self.assertEqual(control["action"], "plan_off")
                    self.assertEqual(control["reason"], "EXTENSION_LIMIT")
        r._predictive_stop = r.off_prediction = r.curve_store = None

    # A local curve shorter than the binding floor must fall back; related: predictive_off_control.py.
    async def test_weather_curve_must_cover_average_floor(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards

        await self.start_heating()
        now, wall = self.hass.loop.time(), time.time()
        r = self.runtime
        r.controller.settings = Settings(minimum_on_time=0, minimum_off_time=0)
        r.actuator.changed_at = now - 900
        model = CurveStandards()
        model.load_runtime_samples([(20, .6, 10, 5, wall-10000), (25, 1.1, 10, 5, wall-9000),
                                    (30, 1.6, 10, 5, wall-8000), (55, 2.1, 10, 20, wall-7000)])
        model.runtime_average_samples = [60]*10
        model.runtime_accepted_cycles = 12
        cycle = CurveCycle("act", wall-900, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
                           22.2, 22.5, wall, wall+300)
        with patch.object(r, "_optional_temperature", return_value=5):
            r._apply_runtime_off(Decision(True, "HEATING"), now, False, 23, 22.5, cycle, model)
        self.assertFalse(r.off_prediction["outdoor_conditioned"])
        self.assertAlmostEqual(r.runtime_off_plan["planned_minutes"], 36)

    # Check percentage boundaries independently of the learning floor; related: predictive_off_control.py.
    async def test_extension_deficit_steps(self):
        for count, deficit, expected in ((None, .6, 10), (9, .01, 20), (10, .099, 10),
                                         (10, .1, 11), (11, .3, 13), (12, .8, 15)):
            plan = {"planned_minutes": 105, "original_planned_minutes": 100, "extension_minutes": 5,
                    "runtime_shutdown_limits": {"accepted_cycles": count, "correction_reduction": .05}}
            cap, remaining = self.runtime._extension_budget(plan, deficit)
            self.assertAlmostEqual(cap, expected)
            self.assertAlmostEqual(remaining, expected - 5)

    # Exercise advisory morning targets through real decisions and virtual commands.
    # Related: runtime.py, predictive_off_control.py, actuator.py.
    async def _run_morning_review_validation(self, forecast=None, validation="normal", planned=None,
                                             temperature=23.2, elapsed=30, minimum_on=0, expected="HEATING"):
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards

        r = self.runtime
        wall = datetime(2026, 12, 18, 5, tzinfo=UTC).timestamp()
        self.write("sensor.room", "22.5")
        self.write("binary_sensor.today", "on")
        await r.async_start()
        r.controller.settings = Settings(hot_tolerance=.5, cold_tolerance=.5,
                                         minimum_on_time=minimum_on, minimum_off_time=0)
        r.set_target(23)
        r.set_mode("auto")
        await self.settle()
        r.workday_sensor, r.departure_time = "binary_sensor.today", clock(8)
        r.automatic_saving = True
        model = CurveStandards()
        model.peak_delay.update(WARM_HEATING=(20, 4), PREDICTIVE_WARM_HEATING=(20, 4))
        model.buckets["COOLING"].update({i: (-.01, 4) for i in range(60)})
        model.load_runtime_samples([(15, .3), (30, .7), (35, .8)] * 4)
        holds = [dict(completed=True, peak_confirmed=True, start=22.5, off=22.9, peak=23.2,
                      lag=60, outdoor=4, cooling={}, target_temperature=23,
                      boiler_on_seconds=m*60, hold_seconds=(m+180)*60) for m in (29, 30, 31)]
        r.curve_store = SimpleNamespace(model=model, save=AsyncMock(), morning_holds=holds)
        now = self.hass.loop.time()
        r.actuator.changed_at = now - elapsed * 60
        cycle = r.curve_tracker.cycle
        cycle.started_at = wall
        cycle.last_tick, cycle.next_tick = wall + elapsed * 60, wall + (elapsed + 5) * 60
        if planned is not None:
            r._runtime_off_started_at = r.actuator.changed_at
            r._runtime_off_planned_at = r.actuator.changed_at + planned * 60
            r.runtime_off_plan = dict(model="runtime", planned_minutes=planned, off_learning_source="global",
                planned_off_at=wall + planned * 60, runtime_shutdown_limits=dict(
                    mode="regular", prediction_source="regular_runtime", applied_minimum=0))
        try:
            with (patch("time.time", return_value=wall + elapsed * 60),
                  patch.object(self.hass.loop, "time", return_value=now),
                  patch.object(r, "_hybrid_peak", return_value=(forecast, 3)),
                  patch.object(r, "_morning_cutoff", wraps=r._morning_cutoff) as cutoff):
                if validation != "normal":
                    patcher = patch("custom_components.adaptive_floor_heating.morning_live.simulate",
                                    **({"side_effect": ValueError("review unavailable")} if validation == "error"
                                       else {"return_value": None}))
                    with patcher as validation_result:
                        self.write("sensor.room", str(temperature))
                        self.assertGreater(validation_result.call_count, 0)
                else:
                    self.write("sensor.room", str(temperature))
                self.assertNotIn("review", r.morning_plan)
                self.assertEqual(r._predictive_off_target(), 23.5)
                self.assertEqual(r.decision.state, expected)
                if expected == "PREDICTIVE_OFF" and forecast is not None:
                    cutoff.assert_not_called()
                    self.assertEqual(r.morning_plan["status"], "saving_off")
                    self.assertEqual(r._predictive_stop.target, 23)
                    self.confirm_commands = False
                    await self.settle()
                    self.assertIs(r.actuator.pending, False)
                    frozen = r._predictive_stop
                    r.set_automatic_saving(False)
                    await self.settle()
                    self.assertIs(r._predictive_stop, frozen)
                    self.write("switch.heater", "off")
                    await self.settle()
                    self.assertEqual(r.last_off_prediction["decision_target"], 23)
                    self.assertTrue(r.last_off_prediction["off_control"]["automatic_saving"]["saving_off"])
                else:
                    self.assertNotIn("decision_target", r.morning_plan)
                    await self.settle()
                heating = expected in ("HEATING", "WAIT_MIN_ON")
                self.assertEqual(r.actuator.observed, heating)
                self.assertEqual(sum(action == "turn_off" for _, action, _ in self.calls),
                                 0 if heating else 1)
        finally:
            r.curve_store = None

    # Reject candidate-target stops without live approval while preserving ordinary stops.
    # Related: runtime.py, predictive_off_control.py, test_controller.py.
    async def test_morning_review_requires_final_validation(self):
        await self._run_cases(self._run_morning_review_validation, {
            "missing_forecast": {},
            "rejected_cooling": dict(forecast={"predicted_peak": 23.2}, validation="reject"),
            "review_error": dict(forecast={"predicted_peak": 23.2}, validation="error"),
            "before_review": dict(forecast={"predicted_peak": 23.2}, elapsed=10),
            "minimum_on": dict(forecast={"predicted_peak": 23.2}, minimum_on=1801),
            "ordinary_minimum_on": dict(temperature=23.5, minimum_on=1801, expected="WAIT_MIN_ON"),
            "existing_reservation": dict(planned=40),
            "ordinary_cutoff": dict(planned=30, expected="PREDICTIVE_OFF"),
            "ordinary_temperature": dict(temperature=23.5, expected="IDLE"),
            "confirmed_saving": dict(forecast={"predicted_peak": 23.2}, expected="PREDICTIVE_OFF"),
        })

    # Verify a shorter measured run without upper-target support. Related: predictive_off_control.py.
    async def test_morning_inverse_review_without_upper_target(self):
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        r = self.runtime
        wall = datetime(2026, 12, 18, 5, tzinfo=UTC).timestamp()
        self.write("sensor.room", "22.5")
        self.write("binary_sensor.today", "on")
        await r.async_start()
        r.controller.settings = Settings(hot_tolerance=.5, cold_tolerance=.5, minimum_off_time=0)
        r.set_target(23)
        r.set_mode("auto")
        await self.settle()
        r.workday_sensor, r.departure_time = "binary_sensor.today", clock(8)
        r.prediction_mode = "balanced"
        r.sunrise_enabled = True
        r.automatic_saving = True
        model = CurveStandards()
        model.peak_delay.update(WARM_HEATING=(20, 4), PREDICTIVE_WARM_HEATING=(20, 4))
        model.buckets["COOLING"].update({i: (-.01, 4) for i in range(60)})
        model.load_runtime_samples([(15, .3), (30, .7), (35, .8)] * 4)
        holds = [dict(completed=True, peak_confirmed=True, start=22.5, off=22.9, peak=23.2,
                      lag=60, outdoor=4, cooling={}, target_temperature=23,
                      boiler_on_seconds=m*60, hold_seconds=(m+180)*60) for m in (29, 30, 31)]
        r.curve_store = SimpleNamespace(model=model, save=AsyncMock(), morning_holds=holds)
        try:
            cycle = r.curve_tracker.cycle
            cycle.started_at = wall
            cycle.last_tick, cycle.next_tick = wall, wall + 300
            with patch("time.time", return_value=wall) as current:
                r.departure_time = clock(10)
                r.evaluate()
                self.assertEqual(r.morning_plan["status"], "ready")
                self.assertNotIn("review", r.morning_plan)
                r.departure_time = clock(8)
                r.evaluate()
                self.assertEqual(r.morning_plan["priority"], "automatic")
                self.assertNotIn("review", r.morning_plan)
                self.assertNotIn("decision_target", r.morning_plan)
                self.assertEqual(r._predictive_off_target(), 23.5)
                current.return_value += 1800
                cycle.last_tick, cycle.next_tick = wall + 1800, wall + 2100
                r.actuator.changed_at = self.hass.loop.time() - 1800
                self.write("sensor.room", "22.9")
                await self.settle()
                r.evaluate()
                self.assertTrue(r.actuator.observed)
                with patch.object(r, "_hybrid_peak", return_value=({"predicted_peak": 22.7}, 3)):
                    r.evaluate()
                    await self.settle()
                    self.assertTrue(r.actuator.observed)
                with patch.object(r, "_hybrid_peak", return_value=({"predicted_peak": 23.1}, 3)):
                    r.evaluate()
                    self.assertEqual(r.morning_plan["status"], "saving_off")
                    await self.settle()
                    self.assertFalse(r.actuator.observed)
        finally:
            r.curve_store = None

    # Cover a five-hour workday horizon and both caps. Related: runtime.py, departure_cooling.py.
    async def test_morning_priority_over_sunrise(self):
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        r = self.runtime
        wall = datetime(2026, 12, 18, 3, tzinfo=UTC).timestamp()
        self.write("sensor.room", "22.5")
        self.write("binary_sensor.today", "on")
        await r.async_start()
        r.controller.settings = Settings(hot_tolerance=.5, cold_tolerance=.5, minimum_off_time=0)
        r.set_target(23)
        r.set_mode("auto")
        await self.settle()
        r.workday_sensor, r.departure_time = "binary_sensor.today", clock(8)
        r.prediction_mode = "balanced"
        r.sunrise_enabled = True
        r.automatic_saving = True
        model = CurveStandards()
        model.peak_delay.update(WARM_HEATING=(20, 4), PREDICTIVE_WARM_HEATING=(20, 4))
        model.buckets["COOLING"].update({i: (-.01, 4) for i in range(60)})
        model.load_runtime_samples([(20, .5), (40, 1)] * 5)
        holds = [dict(completed=True, peak_confirmed=True, start=22.5, off=22.9, peak=23.5,
                      lag=90, outdoor=4, cooling={}, target_temperature=23,
                      boiler_on_seconds=m*60, hold_seconds=(m+300)*60) for m in (39, 40, 41)]
        r.curve_store = SimpleNamespace(model=model, save=AsyncMock(), morning_holds=holds)
        try:
            with patch("time.time", return_value=wall):
                holds[-1]["hold_seconds"] = 180*60
                r.evaluate()
                self.assertEqual(r.morning_plan["status"], "ready")
                self.assertEqual(r._predictive_off_target(), 23.5)
                holds[-1]["hold_seconds"] = 341*60
                r.evaluate()
                self.assertEqual(r.morning_plan["priority"], "automatic")
                self.assertEqual(r._predictive_off_target(), 23.5)
                self.assertEqual(r.runtime_off_plan["planned_minutes"], 40)
                self.runtime.controller.settings = replace(self.runtime.controller.settings, sunrise_delay_minutes=0, sunset_advance_minutes=0)
                self.write("sun.sun", "above_horizon")
                r.evaluate()
                self.assertTrue(r.sunrise_saving_active)
                holds[-1]["possible_solar_gain"] = True
                r.evaluate()
                self.assertTrue(r.sunrise_saving_active)
                self.assertEqual(r.runtime_off_plan["runtime_shutdown_limits"]["mode"], "sunrise_saving")
        finally:
            r.curve_store = None

    # Exercise a real reservation, extension review and actuator gate. Related: predictive_off_control.py.
    # Compare identical inputs through confirmed switch commands. Related: runtime.py,
    # departure_cooling.py, predictive_off_control.py and actuator.py.
    async def _run_morning_scenario(self, day, weather="sunny", planned=True, overlap=False):
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample
        r = self.runtime
        wall = datetime(2026, 12, 18, 7, 15, tzinfo=UTC).timestamp()
        r.workday_sensor = "binary_sensor.today" if planned else None
        self.write("binary_sensor.today", day)
        self.write("sensor.room", "22")
        await r.async_start()
        r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=600, minimum_off_time=0)
        r.set_target(23)
        r.set_mode("auto")
        await self.settle()
        self.assertTrue(r.actuator.observed)
        self.assertEqual(self.calls[-1][1], "turn_on")
        r.automatic_saving = True
        r.departure_time = clock(8)
        r.prediction_mode = "balanced"
        r.sunrise_weather_entity = "weather.test"
        self.write("weather.test", weather)
        r.outdoor_sensor = "sensor.outdoor"
        self.write("sensor.outdoor", "4", {"device_class": "temperature", "unit_of_measurement": "°C"})
        r._sensor_samples[r.outdoor_sensor] = self.states[r.outdoor_sensor]
        r._solar_sunrise = wall - 2700
        days = [r._solar_sunrise-i*86400 for i in range(1, 4)]
        model = CurveStandards()
        model.peak_delay.update(WARM_HEATING=(20, 4), PREDICTIVE_WARM_HEATING=(20, 4))
        model.buckets["COOLING"].update({i: (-.01, 4) for i in range(60)})
        model.load_runtime_samples([(25, .9), (30, 1.2), (35, 1.6)] * 4)
        model.peak_samples = [sample(22, 22.8, 23.2, m, 4, wall-86400-i)
                              for i, m in enumerate((25, 27, 33, 35))]
        r.curve_store = SimpleNamespace(model=model, save=AsyncMock(), solar_history=[
            dict(solar_observation=dict(sunrise_at=d, rise_started_at=d+5400),
                 solar_samples=[dict(at=d+5400, outdoor_temperature=4, sunny=1)]) for d in days],
            morning_holds=[dict(completed=True, peak_confirmed=True, start=22, off=22.8,
                                peak=23.3, lag=20, outdoor=4, cooling={}, target_temperature=23,
                                boiler_on_seconds=m*60, hold_seconds=(m+60)*60) for m in (29, 30, 31)])
        try:
            r.actuator.changed_at = self.hass.loop.time() - 1800
            cycle = r.curve_tracker.cycle
            cycle.started_at = wall - 1800
            cycle.last_tick, cycle.next_tick = wall, wall + 300
            with patch("time.time", return_value=wall):
                if overlap:
                    r.sunrise_enabled = True
                self.write("sensor.room", "22.8")
                await self.settle()
                r.evaluate()
                await self.settle()
            actions = [action for _, action, _ in self.calls]
            if planned and weather == "sunny":
                self.assertEqual(actions[-2:], ["turn_on", "turn_off"])
                self.assertFalse(r.actuator.observed)
                # Cross-check the frozen decision and persisted comparison. Related: runtime.py, storage.py.
                from custom_components.adaptive_floor_heating.storage import _valid_off_control
                control = r.last_off_prediction["off_control"]
                saving = control["automatic_saving"]
                self.assertTrue(_valid_off_control(control))
                self.assertTrue(saving["applied"] and saving["saving_off"])
                self.assertEqual(saving["saving_target"], r.last_off_prediction["decision_target"])
                self.assertEqual(saving["kind"], "workday" if day == "on" else "holiday")
                self.assertEqual(saving["normal_target"], r.controller.stop_target("auto"))
                self.assertFalse(saving["start_deferred"])
                off_at = r.last_off_prediction["off_at"]
                r._record_peak_comparison(23, off_at, off_at+600, completed_at=off_at+900)
                self.assertEqual(r.last_peak_comparison["off_control"]["automatic_saving"], saving)
                self.assertEqual(r.last_off_prediction["decision_target"], 23.0)
                self.assertEqual(r.controller.target, 23)
                self.assertEqual(r.preset, "home")
            else:
                self.assertTrue(r.actuator.observed)
                self.assertEqual(actions[-1], "turn_on")
                self.assertGreater(r.runtime_off_plan["extension_minutes"], 0)
                # 33.75 minutes from the measured segment plus the first five-minute extension.
                self.assertAlmostEqual(r.runtime_off_plan["original_planned_minutes"], 33.75)
                self.assertAlmostEqual(r.runtime_off_plan["planned_minutes"], 38.75)
        finally:
            r.curve_store = None

    # Cover scheduling and sunrise overlap with isolated room state. Related: runtime.py.
    async def test_morning_integration_scenarios(self):
        await self._run_cases(self._run_morning_scenario, {
            "observation_only": dict(day="on", planned=False),
            "workday": dict(day="on"),
            "holiday": dict(day="off"),
            "holiday_sunrise_overlap": dict(day="off", overlap=True),
            "cloudy_holiday": dict(day="off", weather="cloudy"),
        })

    async def test_morning_off_overrides_ordinary_extension_with_live_cooling(self):
        import time
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        r = self.runtime
        await r.async_start()
        now, wall = self.hass.loop.time(), time.time()
        r.controller.target, r.controller.temperature = 23, 22.8
        r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=0, minimum_off_time=0)
        r.actuator.observed = True
        r.actuator.changed_at = now - 1800
        model = CurveStandards()
        model.peak_delay.update(WARM_HEATING=(20, 4), PREDICTIVE_WARM_HEATING=(20, 4))
        model.buckets["COOLING"].update({i: (-.01, 4) for i in range(60)})
        model.load_runtime_samples([(25, .9), (30, 1.2), (35, 1.6)] * 4)
        r.curve_store = SimpleNamespace(model=model, morning_holds=[])
        r.prediction_mode = "balanced"
        r.controller.mode = "auto"
        r.curve_tracker.cycle = CurveCycle("active", wall-1800, "THRESHOLD_START", "BALANCED",
                                          "WARM_HEATING", 22, 22.8, wall, wall+300)
        heating = Decision(True, "HEATING")
        forecast = {"predicted_peak": 23.2}
        morning = {"kind": "workday", "status": "ready", "deadline": wall+2700}
        r.automatic_saving = True
        r.departure_time = clock(8)
        with patch.object(r, "_hybrid_peak", return_value=(forecast, 4)), \
                patch.object(r, "_morning_plan", return_value=morning), \
                patch.object(r.controller, "decide", return_value=heating), \
                patch.object(r.actuator, "request") as request, patch.object(self.hass.loop, "time", return_value=now):
            self.assertTrue(r._apply_curve_prediction(heating, now).heating)
            r.curve_store.morning_holds = [
                dict(completed=True, peak_confirmed=True, start=22, off=22.8, peak=23.3, lag=20,
                     outdoor=4, cooling={}, target_temperature=23, boiler_on_seconds=m*60,
                     hold_seconds=(m+60)*60) for m in (29, 30, 31)]
            r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=2000, minimum_off_time=0)
            r.morning_plan = morning
            self.assertIsNone(r._morning_cutoff(now, r.curve_tracker.cycle, r.runtime_off_plan, forecast, 22.8))
            r.controller.settings = Settings(hot_tolerance=.5, minimum_on_time=0, minimum_off_time=0)
            r.evaluate()
            self.assertEqual(r.decision.state, "PREDICTIVE_OFF")
            self.assertFalse(request.call_args.args[0])
            self.assertEqual(r.morning_plan["status"], "saving_off")
            self.assertEqual(r._predictive_stop.target, 23.0)
            self.assertEqual(r.runtime_off_plan["extension_minutes"], 5)
            self.assertEqual(r.morning_plan["simulation"]["reason"], "covered")
        r.curve_store = None

    async def test_hybrid_can_advance_supported_plan_at_auto_peak_target(self):
        """Use the hybrid forecast for an earlier stop within the active reservation."""
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22.5
        self.runtime.controller.settings = Settings(
            hot_tolerance=0.5, minimum_on_time=0, minimum_off_time=0
        )
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 1800
        model = CurveStandards()
        self.runtime.outdoor_sensor = "sensor.outdoor"
        self.write("sensor.outdoor", "5", {"unit_of_measurement": "°C", "device_class": "temperature"})
        self.runtime._sensor_samples["sensor.outdoor"] = self.states["sensor.outdoor"]
        model.peak_samples = [sample(21, 22.5, 23.5, minutes, 5, wall-3600-i)
                              for i, minutes in enumerate((25, 26, 34, 35))]
        model.load_runtime_samples([(25, .7), (28, 1.2), (45, 1.6)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.curve_tracker.cycle = CurveCycle(
            "active", wall-1800, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22.2, 22.5, wall, wall+300,
        )
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
            self.runtime.controller.temperature = 22.5
            self.runtime.outdoor_sensor = None
            uninstalled, _ = self.runtime._hybrid_peak(now)
            self.assertEqual(uninstalled["outdoor_status"], "missing")
            self.runtime.outdoor_sensor = "sensor.outdoor"
            with patch.object(self.runtime, "_optional_temperature", return_value=None):
                missing, _ = self.runtime._hybrid_peak(now)
                self.assertEqual(missing["outdoor_status"], "missing")
                self.assertEqual(missing["outdoor_correction"], 0)
            restored_weather, _ = self.runtime._hybrid_peak(now)
            self.assertEqual(restored_weather["outdoor_status"], "learned")
            for bias in (-.5, 0, .5):
                self.runtime.hybrid_feedback = {"bias": bias, "errors": [.2]}
                self.assertEqual(self.runtime._hybrid_peak(now)[0], restored_weather)
            self.runtime.hybrid_feedback = {"bias": 0., "errors": []}
            decision = self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertEqual(decision.state, "PREDICTIVE_OFF")
            self.assertEqual(self.runtime.off_prediction["off_model"], "hybrid")
            forecast = self.runtime.off_prediction["peak_forecast"]
            control = self.runtime.off_prediction["off_control"]
            self.assertEqual(forecast["kind"], "hybrid_v1")
            self.assertEqual(control["action"], "early_off")
            self.assertGreater(self.runtime._runtime_off_planned_at, now)
            self.runtime.controller.temperature = 22.4
            decision = self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertEqual(decision.state, "HEATING")
            self.assertEqual(self.runtime.hybrid_control_support["reason"], "BELOW_TARGET")
        # Verify the shortfall extension remains reserved while residual control can recover half; related: runtime.py.
        self.runtime._clear_runtime_off_schedule()
        with patch.object(model, "shortfall_minimum", return_value=42), patch.object(
            self.runtime, "_hybrid_peak", return_value=(forecast, 4)
        ):
            heating = Decision(True, "HEATING")
            self.assertEqual(self.runtime._apply_curve_prediction(heating, now).state, "HEATING")
            plan = self.runtime.runtime_off_plan
            self.assertEqual(plan["planned_minutes"], 42)
            base = plan["runtime_shutdown_limits"]["model_minutes"]
            midpoint = (base + 42) / 2
            eligible = self.runtime.actuator.changed_at + midpoint * 60
            self.assertEqual(self.runtime._apply_curve_prediction(heating, eligible - 1).state, "HEATING")
            self.assertAlmostEqual(self.runtime.hybrid_control_support["early_minimum_minutes"], midpoint)
            self.assertEqual(self.runtime._apply_curve_prediction(heating, eligible + 1).state, "PREDICTIVE_OFF")
            self.assertEqual(self.runtime.hybrid_control_support["action"], "early_off")
            self.assertEqual(self.runtime.runtime_off_plan["planned_minutes"], 42)
            # Exercise the final decision and actuator command at the hybrid midpoint; related: runtime.py.
            self.runtime.controller.mode = "auto"
            with patch.object(self.hass.loop, "time", return_value=eligible - 1) as clock, \
                    patch.object(self.runtime.controller, "decide", return_value=heating), \
                    patch.object(self.runtime.actuator, "request") as request:
                self.runtime.evaluate()
                self.assertEqual(self.runtime.decision.state, "HEATING")
                self.assertEqual(self.runtime.hybrid_control_support["reason"], "BELOW_MEASURED_RUNTIME")
                request.assert_called_with(True, predictive_start=False)
                clock.return_value = eligible + 1
                self.runtime.evaluate()
                self.assertEqual(self.runtime.decision.state, "PREDICTIVE_OFF")
                self.assertEqual(self.runtime.hybrid_control_support["action"], "early_off")
                request.assert_called_with(False, predictive_start=False)
            with patch.object(self.runtime, "_hybrid_peak", return_value=(None, 0)):
                self.assertEqual(self.runtime._apply_curve_prediction(heating, eligible + 1).state, "HEATING")
                self.assertEqual(self.runtime.hybrid_control_support["action"], "keep_plan")
                cutoff = self.runtime.actuator.changed_at + 42 * 60
                self.assertEqual(self.runtime._apply_curve_prediction(heating, cutoff).state, "PREDICTIVE_OFF")
        self.runtime.last_off_prediction = {"off_at": wall, "predictions": {"curve": forecast["predicted_peak"]},
                                            "off_model": "hybrid", "peak_forecast": forecast,
                                            "off_control": control,
                                            "selected_model": "curve", "confidences": {"curve": None}}
        self.runtime._record_peak_comparison(forecast["predicted_peak"]-.2, wall, wall + 600)
        self.assertAlmostEqual(self.runtime.hybrid_feedback["bias"], 0)
        self.assertEqual(self.runtime.additive_feedback["errors"], [])
        self.assertEqual(self.runtime.last_peak_comparison["off_model"], "hybrid")
        restored = await self.runtime.store.load()
        self.assertAlmostEqual(restored["hybrid_feedback"]["bias"], 0)
        self.assertEqual(restored["last_off_prediction"]["off_model"], "hybrid")
        self.assertEqual(restored["last_off_prediction"]["peak_forecast"], forecast)
        self.assertEqual(restored["last_peak_comparison"]["off_control"], control)
        self.runtime.curve_store = None

    def test_control_feedback_replays_only_hybrid_forecasts(self):
        self.runtime.curve_store = SimpleNamespace(control_feedback=[
            {"off_model": "hybrid", "forecast_kind": "weighted_residual_v1", "errors": {"curve": 1}},
            {"off_model": "hybrid", "errors": {"curve": 1}},
            {"off_model": "hybrid", "forecast_kind": "hybrid_v1", "errors": {"curve": -.2}},
            {"off_model": "runtime", "errors": {"curve": .3}},
        ])
        self.runtime._restore_control_feedback()
        self.assertEqual(self.runtime.hybrid_feedback["errors"], [-.2])
        self.assertAlmostEqual(self.runtime.hybrid_feedback["bias"], 0)
        self.assertEqual(self.runtime.prediction_errors["curve"], [.3])
        self.runtime.curve_store = None

    # Snapshot before tasks run so later sensor reports cannot rewrite historical forecasts; related: curve_storage.py.
    async def test_curve_result_captures_its_matching_comparison_before_async_save(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveResult

        result = CurveResult("history", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
                             "PEAK_CONFIRMED", "BALANCED", 100, 700, 1000, 1500,
                             {0: 0, 1: .2}, .2, None, peak_temperature=23.2)
        save = AsyncMock()
        self.runtime.curve_store = SimpleNamespace(save=save)
        self.runtime.last_peak_comparison = {"off_at": 700, "actual_peak": 23.2,
                                             "predictions": {"curve": 23.5}}
        with patch.object(self.runtime.curve_tracker, "take_results", return_value=[result]), \
                patch.object(self.runtime, "_record_peak_comparison"):
            self.runtime._queue_curve_results()
        tasks = list(self.runtime._curve_tasks)
        self.runtime.last_peak_comparison["predictions"]["curve"] = 99
        await asyncio.gather(*tasks)
        save.assert_awaited_once_with(result, {"off_at": 700, "actual_peak": 23.2,
                                             "predictions": {"curve": 23.5}})
        self.runtime.curve_store = None

    # Capture only the matching OFF snapshot before the next run. Related: curve_storage.py.
    async def test_unconfirmed_off_history_snapshot(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveResult
        result = CurveResult("history", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                             "NEXT_ON_BEFORE_PEAK", "COMFORT", 100, 700, None, 1500,
                             {0: 0, 1: -.2}, None, "INCOMPLETE_PEAK")
        save = AsyncMock()
        self.runtime.curve_store = SimpleNamespace(save=save)
        for off in (700, 100):
            self.runtime.last_off_prediction = {"off_at": off, "predictions": {"curve": 23.05}}
            with patch.object(self.runtime.curve_tracker, "take_results", return_value=[result]):
                self.runtime._queue_curve_results()
            self.runtime.last_off_prediction["predictions"]["curve"] = 99
            await asyncio.gather(*list(self.runtime._curve_tasks))
            if off == 700:
                save.assert_awaited_once_with(result, {"off_at": off, "off_snapshot": {
                    "off_at": off, "predictions": {"curve": 23.05}}})
            else:
                save.assert_awaited_once_with(result)
            save.reset_mock()
        self.runtime.curve_store = None

    async def test_curve_storage_error_uses_existing_auto_estimator(self):
        """An SQLite error does not change heater safety or availability."""
        from custom_components.adaptive_floor_heating.curve_learning import CurveResult, CurveStandards

        await self.runtime.async_start()
        class BrokenCurveStore:
            model = CurveStandards()

            async def save(self, result):
                raise OSError("disk unavailable")

        self.runtime.curve_store = BrokenCurveStore()
        result = CurveResult(
            "failed", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 0, 600, 900, 1500,
            {0: 0.0, 1: 0.2}, 0.2, None,
        )
        await self.runtime._save_curve_result(result)
        self.assertTrue(self.runtime._curve_storage_failed)
        self.runtime.controller.mode = "auto"
        self.runtime.evaluate()
        self.assertEqual(self.runtime.curve_fallback_reason, "CURVE_STORAGE_ERROR")
        self.runtime.curve_store = None

    async def test_unified_curve_model_learns_completed_reports(self):
        import tempfile
        import time
        from pathlib import Path
        from custom_components.adaptive_floor_heating.curve_storage import CurveStore

        await self.runtime.async_start()
        for selected in ("curve",):
            with self.subTest(selected=selected), tempfile.TemporaryDirectory() as folder:
                store = CurveStore(SimpleNamespace(config=SimpleNamespace(
                    path=lambda *parts: str(Path(folder).joinpath(*parts)))), "dual")
                await store.open()
                self.runtime.curve_store = store
                now, wall = self.hass.loop.time(), time.time()
                observation, tracker = self.runtime.observation, self.runtime.curve_tracker
                observation.history.clear()
                tracker.close_incomplete(wall, "TEST_BOUNDARY")
                tracker.take_results()
                observation.seed_heater(False)
                tracker.seed(False, 20, wall - 3600)
                observation.observe_heater(True, now - 3600, 20)
                tracker.switch(True, wall - 3600)
                for elapsed, temperature in ((600, 20.1), (1200, 20.2), (1800, 20.3)):
                    observation.report_temperature(temperature, now - 3600 + elapsed)
                    tracker.report_temperature(temperature, wall - 3600 + elapsed)
                observation.observe_heater(False, now - 1800, 20.3)
                tracker.switch(False, wall - 1800)
                for elapsed in (2100, 2300):
                    observation.report_temperature(20.5, now - 3600 + elapsed)
                    tracker.report_temperature(20.5, wall - 3600 + elapsed)
                observation.report_temperature(20.2, now - 600)
                tracker.report_temperature(20.2, wall - 600)
                before = self.runtime.thermal_model.accepted_cycles
                with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
                    self.write("sensor.room", "20.1")
                await self.settle()
                if self.runtime._curve_tasks:
                    await asyncio.gather(*tuple(self.runtime._curve_tasks))
                self.assertEqual(self.runtime.thermal_model.accepted_cycles, before + 1)
                self.assertEqual(store.model.accepted["WARM_HEATING"], 1)
                self.assertEqual(len(store.model.off_profiles["WARM_HEATING"]), 1)
                self.assertEqual(self.calls, [])
                tracker.close_incomplete(wall + 1, "TEST_BOUNDARY")
                tracker.take_results()
                self.runtime.curve_store = None

    async def test_prediction_failures_preserve_base_and_safety_decisions(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        await self.runtime.async_start()
        base = Decision(True, "HEATING")
        with patch.object(self.runtime, "_apply_learned_prediction", side_effect=ValueError("bad model")):
            self.assertIsNone(self.runtime._safe_model_prediction("existing", base, self.hass.loop.time()))
        self.runtime.controller.faults.add("actuation_fault")
        self.runtime.evaluate()
        self.assertEqual(self.runtime.decision.state, "FAULT")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)

    async def test_predictive_on_origin_survives_delayed_confirmation(self):
        from custom_components.adaptive_floor_heating.controller import Decision

        await self.runtime.async_start()
        self.runtime.actuator._timeout = 0.5
        self.confirm_commands = False
        # The initial request survives re-evaluation before confirmation. Related: runtime.py.
        def predictive(*args):
            self.runtime.start_prediction = {"predicted_minimum": 22.35, "status": "start"}
            return Decision(True, "PREDICTIVE_ON")
        with patch.object(self.runtime, "_safe_model_prediction", side_effect=predictive):
            self.runtime.set_mode("auto")
            self.runtime.evaluate()
            await self.settle()
        self.assertIs(self.runtime.actuator.pending, True)
        with patch.object(self.runtime, "_safe_model_prediction", return_value=Decision(True, "HEATING")):
            self.runtime.evaluate()
            self.assertEqual(self.runtime.decision.state, "HEATING")
            self.write("switch.heater", "on")
        self.assertEqual(self.runtime.curve_tracker.cycle.start_reason, "PREDICTIVE_START")
        self.assertEqual(self.runtime.curve_tracker.cycle.curve_type, "PREDICTIVE_WARM_HEATING")
        self.assertFalse(self.runtime.actuator.predictive_start_requested)
        self.assertEqual(self.runtime.curve_tracker.cycle.start_request["predicted_minimum"], 22.35)
        self.assertEqual(self.runtime.curve_tracker.cycle.start_request["command"], "requested")
        # A pending command must not overwrite the original forecast. Related: runtime.py, start_learning.py.
        trace = self.runtime.curve_tracker.cycle.start_trace
        self.assertEqual(trace["request"]["predicted_minimum"], 22.35)
        self.assertEqual(trace["decisions"][-1]["command"], "pending")
        self.confirm_commands = True

    # Verify preset transitions through actual command confirmation, not just a model return value.
    # Related: runtime.py _predictive_start, actuator.py and curve_learning.py start attribution.
    async def _check_home_start_classification(self, temperature, predictive):
        import time
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards

        self.runtime = self.make_runtime(Settings(
            home_temperature=23, away_temperature=21, minimum_on_time=0, minimum_off_time=0))
        self.write("sensor.room", str(temperature))
        await self.runtime.async_start()
        self.runtime.set_preset("away")
        self.runtime.set_mode("auto")
        await self.settle()
        self.assertFalse(self.runtime.actuator.observed)
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.buckets["PREDICTIVE_WARM_HEATING"] = {0: (0, 3), 1: (.1, 3)}
        model.buckets["COOLING"] = {i: (-.1, 3) for i in range(6)}
        if predictive:
            model.load_runtime_samples([(30, .4, 10)] * 10)
        self.runtime.curve_store = SimpleNamespace(model=model, save=AsyncMock())
        self.runtime.prediction_on = True
        self.runtime.prediction_mode = "eco"
        self.runtime.controller.prediction_on = True
        self.runtime.controller.prediction_mode = "eco"
        self.runtime.actuator.changed_at = now - 1800
        self.runtime.curve_tracker.cycle = CurveCycle(
            "previous-home-cooling", wall - 2000, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22, temperature, wall, wall + 300, off_at=wall - 1000,
            peak_at=wall - 300, peak_temperature=23.4, heating_saved=True)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
            self.runtime.set_preset("home")
            self.assertEqual(self.runtime.decision.state, "PREDICTIVE_ON" if predictive else "HEATING")
            await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.assertEqual(self.runtime.curve_tracker.cycle.start_reason,
                         "PREDICTIVE_START" if predictive else "THRESHOLD_START")
        self.assertEqual(self.runtime.curve_tracker.cycle.curve_type,
                         "PREDICTIVE_WARM_HEATING" if predictive else "WARM_HEATING")
        # Both start types carry evidence across reload. Related: curve_tracker.py, runtime.py.
        tracker = self.runtime.curve_tracker
        trace = tracker.cycle.start_trace
        self.assertEqual(trace["cycle_id"], tracker.cycle.id)
        self.assertEqual(trace["request"]["threshold"], 22.5)
        # Shadow delay stays off the actuator request. Related: start_learning.py, runtime.py.
        estimate = trace["request"]["delay_estimate"]
        self.assertEqual(estimate["mode"], "shadow")
        self.assertEqual(estimate["context"]["group"], "maintenance")
        self.assertEqual(estimate["source"], "fallback")
        self.assertNotIn("delay_estimate", tracker.cycle.start_request or {})
        self.assertEqual(trace["request"]["command"], "requested")
        if not predictive:
            self.assertIsNone(tracker.cycle.start_request)
            self.assertEqual(trace["request"]["reason"], "threshold")
        restored = tracker._restore_cycle(tracker._dump_cycle(tracker.cycle))
        self.assertEqual(restored.start_trace, trace)
        self.runtime.curve_store = None

    # Distinguish thermostat starts from predictive starts. Related: runtime.py, controller.py.
    async def test_home_preset_start_threshold(self):
        await self._run_cases(self._check_home_start_classification, {
            "below": dict(temperature=22.4, predictive=False),
            "at_threshold": dict(temperature=22.5, predictive=False),
            "above": dict(temperature=22.6, predictive=True),
        })

    # Full below-target coverage wins over the old peak path. Related: start_learning.py.
    # Verify actual actuator dispatch and fallback. Related: runtime.py, departure_cooling.py.
    # Exercise deferral expiry with a real mock switch and no manual actuator overrides.
    # Related: runtime.py, departure_cooling.py, actuator.py.
    async def test_morning_integration_deadline_restores_start(self):
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        from custom_components.adaptive_floor_heating.curve_types import BelowTargetCooling
        r = self.runtime
        r.workday_sensor = "binary_sensor.today"
        self.write(r.workday_sensor, "on")
        self.write("sensor.room", "22.68")
        await r.async_start()
        r.automatic_saving = True
        r.set_target(23)
        r.set_mode("auto")
        await self.settle()
        wall = datetime(2026, 12, 18, 7, 55, tzinfo=UTC).timestamp()
        model = CurveStandards()
        model.load_runtime_samples([(30, .4, 10)] * 10)
        r.curve_store = SimpleNamespace(model=model, save=AsyncMock(), save_below_target_cooling=AsyncMock(),
            start_records=[(wall-i, {"delay_minutes": 10}) for i in range(3)],
            below_bins={i: [(-.1, None)]*3 for i in range(4)})
        r.prediction_on = True
        r.prediction_mode = "eco"
        r.controller.prediction_on = True
        r.controller.prediction_mode = "eco"
        r.actuator.changed_at = self.hass.loop.time() - 3600
        r.curve_tracker._below_target_cooling = BelowTargetCooling(
            "current", wall, 22.5, 22.68, [{"seconds": 0, "temperature": 22.68}])
        try:
            with patch("time.time", return_value=wall) as current:
                r.set_departure_time(clock(8))
                await self.settle()
                self.assertEqual(r.morning_plan["status"], "deferred")
                # Cover below-target evidence independently of heating holds. Related: runtime.py.
                r.sunrise_enabled = True
                r.evaluate()
                self.assertEqual(r.morning_plan["priority"], "automatic")
                self.assertEqual(r.morning_plan["status"], "deferred")
                self.assertFalse(r.actuator.observed)
                current.return_value += 300
                r.evaluate()
                await self.settle()
                self.assertTrue(r.actuator.observed)
                self.assertEqual(r.curve_tracker.cycle.start_reason, "PREDICTIVE_START")
                # Distinguish a saving delay from an actuator delay. Related: runtime.py.
                trace = r.curve_tracker.cycle.start_trace
                self.assertTrue(any(row["reason"] == "morning_saving" for row in trace["decisions"]))
                # Count only the deferred interval. Related: runtime.py, departure_cooling.py.
                saved = r._saving_evidence(False)
                self.assertTrue(saved["start_deferred"])
                self.assertAlmostEqual(saved["start_delay_minutes"], 5, places=2)
                self.assertFalse(saved["saving_off"])
                self.assertEqual(sum(action == "turn_on" for _, action, _ in self.calls), 1)
        finally:
            r.curve_store = None

    async def test_workday_defers_only_predictive_start(self):
        from datetime import time as clock
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        from custom_components.adaptive_floor_heating.curve_types import BelowTargetCooling
        r = self.runtime
        r.workday_sensor = "binary_sensor.workday"
        self.states[r.workday_sensor] = SimpleNamespace(state="on")
        self.write("sensor.room", "22.68")
        await r.async_start()
        r.set_target(23)
        r.set_mode("auto")
        await self.settle()
        wall = datetime(2026, 12, 18, 7, 55, tzinfo=UTC).timestamp()
        model = CurveStandards()
        model.load_runtime_samples([(30, .4, 10)] * 10)
        r.curve_store = SimpleNamespace(model=model, save=AsyncMock(),
            start_records=[(wall-i, {"delay_minutes": 10}) for i in range(3)],
            below_bins={i: [(-.1, None)]*3 for i in range(3)})
        r.automatic_saving = True
        r.prediction_on = True
        r.prediction_mode = "eco"
        r.controller.prediction_on = True
        r.controller.prediction_mode = "eco"
        r.actuator.changed_at = self.hass.loop.time() - 3600
        r.curve_tracker._below_target_cooling = BelowTargetCooling(
            "cool", wall, 22.5, 22.68, [{"seconds": 0, "temperature": 22.68}])
        with patch("time.time", return_value=wall), patch.object(r.actuator, "request") as request:
            r.set_departure_time(clock(8))
            self.assertEqual(r.morning_plan["status"], "deferred")
            self.assertFalse(r.decision.heating)
            self.assertFalse(any(call.args[0] for call in request.call_args_list))
            self.states[r.workday_sensor].state = "unavailable"
            r.evaluate()
            self.assertEqual(r.decision.state, "PREDICTIVE_ON")
            self.assertTrue(request.call_args.args[0])
            self.states[r.workday_sensor].state = "on"
            r.controller.temperature = 22.5
            r.evaluate()
            self.assertEqual(r.decision.state, "HEATING")
        r.curve_store = None

    async def test_local_day_and_learned_solar_deadline(self):
        from datetime import time as clock
        r = self.runtime
        r.workday_sensor = "binary_sensor.today"
        r.tomorrow_workday_sensor = "binary_sensor.tomorrow"
        r.automatic_saving = True
        r.departure_time = clock(8)
        self.states[r.workday_sensor] = SimpleNamespace(state="on")
        self.states[r.tomorrow_workday_sensor] = SimpleNamespace(state="off")
        sunrise = datetime(2026, 12, 18, 6, tzinfo=UTC).timestamp()
        self.assertEqual(r._morning_plan(sunrise-7*3600)["status"], "ended")
        self.states[r.workday_sensor].state = "off"
        r._solar_sunrise = sunrise
        r.sunrise_weather_entity = "weather.test"
        weather = self.states[r.sunrise_weather_entity] = SimpleNamespace(state="sunny")
        days = [sunrise-i*86400 for i in range(1, 4)]
        r.curve_store = SimpleNamespace(solar_history=[
            dict(solar_observation=dict(sunrise_at=d, rise_started_at=d+7200),
                 solar_samples=[dict(at=d+7200, outdoor_temperature=2, sunny=1)]) for d in days])
        with patch.object(r, "_optional_temperature", return_value=1):
            self.assertEqual(r._morning_plan(sunrise+6000)["deadline"], sunrise+7200)
            weather.state = "clear-night"
            self.assertEqual(r._morning_plan(sunrise-600).get("deadline"), sunrise+7200)
            weather.state = "cloudy"
            self.assertEqual(r._morning_plan(sunrise+6000)["status"], "solar_unavailable")
        r.curve_store = None

    # Compare a distinct candidate without moving the ON threshold. Related: runtime.py, start_learning.py.
    async def test_start_delay_shadow_never_changes_command(self):
        import time
        from custom_components.adaptive_floor_heating.start_learning import delay_context
        from custom_components.adaptive_floor_heating.controller import Decision
        await self.runtime.async_start()
        r = self.runtime
        r.controller.target, r.controller.temperature = 23, 22.6
        r.prediction_mode = "balanced"
        now, wall = self.hass.loop.time(), time.time()
        records = [(wall - 60, {"delay_minutes": minutes,
                                "delay_context": delay_context(23, temp, 22.5)})
                   for temp, minutes in ((22.6, 20), (22.6, 25), (22.6, 30), (21, 0))]
        r.curve_store = SimpleNamespace(start_records=records)
        r.start_prediction = {"status": "waiting", "predicted_minimum": 22.55}
        decision = Decision(False, "IDLE")
        r._record_start_decision(decision, now, False, False)
        estimate = r._start_trace.last["delay_estimate"]
        self.assertAlmostEqual(estimate["baseline_minutes"], 18.75)
        self.assertEqual(estimate["estimated_minutes"], 25)
        self.assertNotIn("delay_estimate", r.start_prediction)
        self.assertEqual(r._start_trace.last["command"], "none")
        with patch.object(r, "_observe_start_delay", side_effect=ValueError("bad input")):
            r._record_start_decision(Decision(True, "HEATING"), now, False, False)
        self.assertEqual(r._start_trace.request["command"], "requested")
        self.assertNotIn("delay_estimate", r._start_trace.request)
        r.curve_store = None

    async def test_predictive_start_below_target_delay_and_fallback(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        from custom_components.adaptive_floor_heating.curve_types import BelowTargetCooling

        await self.runtime.async_start()
        r = self.runtime
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.load_runtime_samples([(30, .4, 60)] * 10)
        r.curve_store = SimpleNamespace(model=model, start_records=[(wall-i, {"delay_minutes": 10}) for i in range(3)],
                                        below_bins={i: [(-.1, None)]*3 for i in (0, 1)})
        r.controller.target, r.controller.temperature = 23, 22.65
        r.actuator.changed_at = now - 3600
        r.prediction_mode = "balanced"
        r.curve_tracker._below_target_cooling = BelowTargetCooling("cycle", wall, 22.5, 22.65)
        with patch("time.time", return_value=wall):
            base = Decision(False, "IDLE")
            self.assertEqual(r._apply_curve_prediction(base, now).state, "PREDICTIVE_ON")
            self.assertEqual(r.start_prediction["cooling_basis"], "below_target")
            self.assertAlmostEqual(r.start_prediction["predicted_minimum"], 22.45)
            # Hybrid diagnostics must use the same OFF and leave control intact. Related: start_minimum.py.
            r.curve_tracker.last_off_at = wall - 1800
            r.last_peak_comparison = {"off_at": wall - 1800, "peak_at": wall - 300}
            model.buckets["COOLING"] = {i: (-.05, 3) for i in (1, 2)}
            r.observation.history.clear()
            for i in range(3):
                r.observation.history.add(now-600+i*300, 22.85-i*.1)
            r._record_start_decision(Decision(True, "PREDICTIVE_ON"), now, False, False)
            estimate = r._start_trace.request["minimum_estimate"]
            self.assertEqual(estimate["status"], "hybrid")
            self.assertEqual(set(estimate["deltas"]), {"below_target", "peak", "trend"})
            self.assertAlmostEqual(estimate["predicted_minimum"], 22.475)
            # Repeat confirmed misses without changing the actual ON model. Related: start_feedback.py.
            context = r._start_trace.request["delay_estimate"]["context"]
            r.curve_store.start_records = [(wall-i, {"delay_minutes": 10, "delay_context": context,
                "start_feedback": {"status": "eligible", "minimum_error": -.2,
                                   "shortfall": .3, "delay_error": 10}}) for i in range(1, 4)]
            r._record_start_decision(Decision(True, "PREDICTIVE_ON"), now, False, False)
            feedback = r._start_trace.request["feedback"]
            self.assertEqual(feedback["corrected_minimum"], 22.325)
            self.assertEqual(feedback["corrected_minutes"], 15)
            self.assertNotIn("feedback", r.start_prediction)
            self.assertNotIn("minimum_estimate", r.start_prediction)
            self.assertAlmostEqual(r.start_prediction["predicted_minimum"], 22.45)
            r.last_peak_comparison["off_at"] -= 100
            r._record_start_decision(Decision(True, "PREDICTIVE_ON"), now, False, False)
            self.assertNotIn("peak", r._start_trace.request["minimum_estimate"]["deltas"])
            self.assertEqual(model.response_delay_minutes("PREDICTIVE_WARM_HEATING"), 60)
            r.curve_store.start_records.pop()
            r._apply_curve_prediction(base, now)
            self.assertEqual(r.start_prediction["delay_source"], "legacy")
            self.assertEqual(r.start_prediction["below_fallback"], "incomplete_coverage")
        r.curve_store = None

    async def test_curve_predictive_on_uses_cooling_coverage_and_policy(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.buckets["PREDICTIVE_WARM_HEATING"] = {0: (0, 3), 1: (0.1, 3)}
        model.buckets["COOLING"] = {i: (-0.1, 3) for i in range(6)}
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22.65
        self.runtime.actuator.changed_at = now - 1800
        self.runtime.curve_tracker.cycle = CurveCycle(
            "cooling", wall - 2000, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22, 23.15, wall, wall + 300, off_at=wall - 1000,
            peak_at=wall - 300, peak_temperature=23.4,
        )
        base = Decision(False, "IDLE")
        self.runtime.prediction_on = True
        self.runtime.prediction_mode = "eco"
        self.runtime.controller.prediction_on = True
        self.runtime.controller.prediction_mode = "eco"
        model.load_runtime_samples([(30, .4, 10)] * 9)
        self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "IDLE")
        self.assertEqual(self.runtime.start_prediction["reason"], "insufficient_regular_samples")
        model.load_runtime_samples([(30, .4, 10)] * 10)
        for on, expected in ((False, "IDLE"), (True, "PREDICTIVE_ON")):
            self.runtime.prediction_on = on
            result = self.runtime._apply_curve_prediction(base, now)
            self.assertEqual(result.state, expected)
        # Full ten-minute loss is 0.2 C: 22.7 C reaches the 22.5 C start threshold.
        for temperature, expected in ((22.71, "IDLE"), (22.70, "PREDICTIVE_ON"), (22.69, "PREDICTIVE_ON")):
            self.runtime.controller.temperature = temperature
            with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
                for path in (self.runtime._apply_curve_prediction, self.runtime._apply_learned_prediction):
                    self.assertEqual(path(base, now).state, expected)
            self.assertAlmostEqual(self.runtime.start_prediction["predicted_minimum"], temperature - .2)
        # A rebound can erase the net loss, but the earlier dip still crosses the threshold.
        self.runtime.controller.temperature = 22.7
        model.buckets["COOLING"] = {1: (-.3, 3), 2: (.35, 3)}
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
            self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "PREDICTIVE_ON")
            self.assertAlmostEqual(self.runtime.start_prediction["predicted_minimum"], 22.4)
            self.assertAlmostEqual(self.runtime.start_prediction["cooling_delta"], -.3)
            self.assertAlmostEqual(model.predict_cooling_delta(5, 10), .05)
            del model.buckets["COOLING"][2]
            self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "IDLE")
            self.assertEqual(self.runtime.start_prediction["reason"], "slope_unavailable")
        model.buckets["COOLING"] = {i: (-0.1, 3) for i in range(6)}
        self.runtime._minimum_off_until = now + 60
        self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "IDLE")
        self.assertEqual(self.runtime.start_prediction["status"], "blocked")
        self.runtime._minimum_off_until = None
        # Only a measured Peak from this confirmed OFF period may drive predictive ON.
        self.runtime.last_peak_comparison = {"off_at": wall-1000, "peak_at": wall-300}
        self.runtime.curve_tracker.cycle.peak_at = None
        model.load_runtime_samples([(30, .4, 20), (40, .8, 20), (50, 1.2, 20)] * 4)
        self.runtime.controller.temperature = 22.8
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
            self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "IDLE")
            self.assertEqual(self.runtime.start_prediction["reason"], "slope_unavailable")
            self.runtime.curve_tracker.cycle = None
            self.runtime.curve_tracker.last_off_at = wall-600
            self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "IDLE")
            self.runtime.curve_tracker.seed(False, 22.8, wall, confirmed_off_at=wall-1000)
            self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "PREDICTIVE_ON")
        self.assertEqual(self.runtime.start_prediction["response_delay_minutes"], 20)
        self.assertAlmostEqual(self.runtime.start_prediction["predicted_minimum"], 22.4)
        model.buckets["COOLING"].clear()
        self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "IDLE")
        self.assertEqual(self.runtime.start_prediction["status"], "insufficient_data")
        self.assertEqual(self.runtime.start_prediction["reason"], "slope_unavailable")
        self.assertEqual(self.runtime.start_prediction["response_delay_minutes"], 20)
        self.assertNotIn("cooling_layers", self.runtime.start_prediction)
        self.runtime.curve_store = None

    # Guard both prediction sources at the target; related: runtime.py, controller.py.
    async def test_predictive_on_requires_temperature_below_target(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.load_runtime_samples([(30, .4, 20)] * 10)
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.prediction_mode = "comfort"
        self.runtime.controller.target = 23
        self.runtime.actuator.changed_at = now - 7200
        base = Decision(False, "IDLE")
        cycle = CurveCycle(
            "cooling", wall - 2000, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22, 23.15, wall, wall + 300, off_at=wall - 1000,
            peak_at=wall - 300, peak_temperature=23.4,
        )
        with patch.object(model, "predict_cooling", return_value=(-.5, ("test",))):
            with patch.object(type(self.runtime.observation), "temperature_slope", new_callable=PropertyMock, return_value=-3):
                for source in ("curve", "slope"):
                    self.runtime.curve_tracker.cycle = cycle if source == "curve" else None
                    self.runtime.curve_tracker.last_off_at = None
                    for temperature, expected in ((23.2, "IDLE"), (23.0, "IDLE"), (22.9, "PREDICTIVE_ON")):
                        with self.subTest(source=source, temperature=temperature):
                            self.runtime.controller.temperature = temperature
                            self.assertEqual(self.runtime._predictive_start(base, now).state, expected)
                            if expected == "IDLE":
                                self.assertEqual(self.runtime.start_prediction["reason"], "target_not_reached")
                            else:
                                self.assertEqual(self.runtime.start_prediction["cooling_source"], "global" if source == "curve" else "slope")
        self.runtime.curve_store = None

    # Use recent cooling when the current OFF period has no usable curve; related: runtime.py, history.py.
    async def test_predictive_start_falls_back_to_recent_slope(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        await self.runtime.async_start()
        now = self.hass.loop.time()
        model = CurveStandards()
        model.load_runtime_samples([(30, .4, 20)] * 10)
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.prediction_mode = "comfort"
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22.6
        self.runtime.actuator.changed_at = now - 7200
        self.runtime.curve_tracker.cycle = None
        base = Decision(False, "IDLE")
        with patch.object(type(self.runtime.observation), "temperature_slope", new_callable=PropertyMock) as slope:
            for value, expected in ((-.4, "PREDICTIVE_ON"), (-.1, "IDLE"), (0, "IDLE"), (.2, "IDLE")):
                slope.return_value = value
                result = self.runtime._predictive_start(base, now)
                self.assertEqual(result.state, expected)
                self.assertEqual(self.runtime.start_prediction["cooling_source"], "slope")
            slope.return_value = None
            self.assertEqual(self.runtime._predictive_start(base, now), base)
            self.assertEqual(self.runtime.start_prediction["reason"], "slope_unavailable")
        # Exercise real five-minute observations after startup without a Peak anchor.
        self.runtime.observation.history.clear()
        for at, temperature in ((now - 600, 22.8), (now - 300, 22.7), (now, 22.6)):
            self.runtime.observation.report_temperature(temperature, at)
        self.assertEqual(self.runtime._predictive_start(base, now).state, "PREDICTIVE_ON")
        self.assertAlmostEqual(self.runtime.start_prediction["temperature_slope"], -1.2)
        self.runtime.curve_store = None

    async def test_matched_off_response_does_not_control_runtime_model(self):
        """Use the thermostat when the selected runtime model lacks support."""
        import time
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.load_runtime_samples([(20, 0.8), (40, 1.6), (60, 2.4)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.settings = replace(
            Settings.from_options({"minimum_on_time": 1200, "minimum_off_time": 2400}), hot_tolerance=0
        )
        self.runtime.controller.temperature = 19
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 1800
        self.runtime.curve_tracker.cycle = CurveCycle(
            "response", wall - 1800, "THRESHOLD_START", "BALANCED",
            "WARM_HEATING", 18, 19, wall, wall + 300,
        )
        with patch.object(self.runtime.observation, "heating_profile", return_value=(30, 0)), \
             patch.object(model, "predict_off_response", return_value=SimpleNamespace(rise=2.1)):
            base = Decision(True, "HEATING")
            self.runtime.controller.target = 20
            planned = self.runtime._apply_curve_prediction(base, now)
            self.assertEqual(planned.deadline, now + 1200)
            self.assertEqual(self.runtime._apply_curve_prediction(base, planned.deadline - 300), planned)
            self.runtime._clear_runtime_off_schedule()
            self.runtime.controller.target = 21
            self.assertEqual(self.runtime._apply_curve_prediction(base, now), base)
            self.assertIsNone(self.runtime._runtime_off_planned_at)
            self.runtime.actuator.changed_at = now - 60
            self.runtime.controller.target = 20
            result = self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
            self.assertEqual(result.state, "HEATING")
        self.runtime.curve_store = None

    async def test_runtime_curve_predictive_off_uses_required_heater_minutes(self):
        import time
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.load_runtime_samples([(20, 0.8), (40, 1.6), (60, 2.4)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.settings = replace(self.runtime.controller.settings, hot_tolerance=0)
        self.runtime.controller.target = 20
        self.runtime.controller.temperature = 19
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 49 * 60
        self.runtime.curve_tracker.cycle = CurveCycle(
            "active-runtime-curve", wall - 49 * 60, "THRESHOLD_START", "BALANCED",
            "WARM_HEATING", 18, 19, wall, wall + 300,
        )
        base = Decision(True, "HEATING")
        with patch.object(model, "_runtime_curve", wraps=model._runtime_curve) as fitted:
            self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "HEATING")
            self.assertEqual(fitted.call_count, 1)
        self.runtime.actuator.changed_at = now - 51 * 60
        result = self.runtime._apply_curve_prediction(base, now)
        self.assertEqual(result.state, "PREDICTIVE_OFF")
        self.assertAlmostEqual(self.runtime.off_prediction["predicted_peak"], 20.04)
        # Simulate the explicit target change handled by runtime.py.
        self.runtime._clear_runtime_off_schedule()
        self.runtime.controller.target = 20.4
        planned = self.runtime._apply_curve_prediction(base, now)
        self.assertTrue(planned.heating)
        self.assertEqual(self.runtime._apply_curve_prediction(base, planned.deadline + 0.01).state, "PREDICTIVE_OFF")
        self.runtime.curve_store = None

    # Exercise the actual reservation path, including the independent hard minimum.
    # Related: curve_learning.py runtime_shutdown_limits and controller.py minimum ON.
    async def test_relaxed_runtime_floor_reserves_learned_time_and_keeps_minimum_on(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), datetime.now(UTC).timestamp()
        model = CurveStandards()
        model.load_runtime_samples([(40, 1), (60, 2), (80, 3)])
        model.runtime_average_samples = [60] * 10
        model.runtime_accepted_cycles = 9
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.actuator.changed_at = now - 20 * 60
        cycle = CurveCycle("relaxed", wall - 1200, "THRESHOLD_START", "BALANCED",
                           "WARM_HEATING", 20, 20.2, wall, wall + 300)
        base = Decision(True, "HEATING")
        result = self.runtime._apply_runtime_off(base, now, False, 20.8, 20.2, cycle, model)
        self.assertTrue(result.heating)
        self.assertAlmostEqual(self.runtime.runtime_off_plan["planned_minutes"], 48)
        self.runtime._clear_runtime_off_schedule()
        model.runtime_accepted_cycles = 10
        self.runtime._apply_runtime_off(base, now, False, 20.8, 20.2, cycle, model)
        self.assertAlmostEqual(self.runtime.runtime_off_plan["planned_minutes"], 54)
        self.runtime._clear_runtime_off_schedule()
        from dataclasses import replace
        self.runtime.controller.settings = replace(self.runtime.controller.settings, minimum_on_time=55 * 60)
        self.runtime._apply_runtime_off(base, now, False, 20.8, 20.2, cycle, model)
        self.assertAlmostEqual(self.runtime.runtime_off_plan["planned_minutes"], 55)
        self.runtime.curve_store = None

    # Exercise the saving-only cutoff and its persisted control evidence; related: runtime.py.
    async def test_sunrise_off_uses_scaled_or_dedicated_floor_and_keeps_configured_minimum(self):
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards

        now, wall = self.hass.loop.time(), datetime.now(UTC).timestamp()
        regular, sunrise = CurveStandards(), CurveStandards()
        regular.load_runtime_samples([(40, 1), (60, 2), (80, 3)])
        regular.runtime_average_samples = [60] * 10
        self.runtime.controller.mode = "auto"
        self.runtime.controller.target = 20.5
        self.runtime.controller.settings = replace(
            self.runtime.controller.settings, hot_tolerance=.5, minimum_on_time=25 * 60,
        )
        self.runtime._sunrise_daylight = True
        self.runtime.actuator.changed_at = now - 10 * 60
        cycle = CurveCycle("saving-floor", wall - 600, "THRESHOLD_START", "BALANCED",
                           "WARM_HEATING", 20, 20.1, wall, wall + 300)
        decision = Decision(True, "HEATING")
        with patch.object(self.runtime, "curve_store", SimpleNamespace(model=regular, sunrise_runtime_model=sunrise)):
            self.runtime._apply_runtime_off(decision, now, True, 20.5, 20.1, cycle, regular)
            plan = self.runtime.runtime_off_plan
            self.assertAlmostEqual(plan["planned_minutes"], 25)
            limits = plan["runtime_shutdown_limits"]
            self.assertEqual(limits["source"], "scaled_regular_average")
            self.assertEqual(limits["average_floor"], 18)
            self.assertEqual(limits["model_minutes"], 20)
            self.assertEqual(limits["planned_by"], "configured_minimum")

            self.runtime._clear_runtime_off_schedule()
            sunrise.load_runtime_samples([(20, .3), (30, .6), (40, .9)])
            sunrise.runtime_average_samples = [20, 30, 40]
            self.runtime._apply_runtime_off(decision, now, True, 20.5, 20.1, cycle, regular)
            limits = self.runtime.runtime_off_plan["runtime_shutdown_limits"]
            self.assertEqual(limits["source"], "sunrise_saving")
            self.assertEqual(limits["measured_minimum"], 30)
            self.assertAlmostEqual(limits["model_minutes"], 26.66666667)

    async def test_off_models_can_use_stable_long_term_after_recent_samples_expire(self):
        import time
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.curve_memory import CURRENT_MAX_AGE

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.settings = replace(self.runtime.controller.settings, hot_tolerance=0, minimum_on_time=0)
        self.runtime.controller.target = 23.49
        self.runtime.controller.temperature = 22.5
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 37.5 * 60
        self.runtime.curve_tracker.cycle = CurveCycle(
            "seasonal", wall - 37.5 * 60, "THRESHOLD_START", "BALANCED",
            "WARM_HEATING", 22, 22.5, wall, wall + 300, outdoor_temperature=-2,
        )
        for index in range(8):
            for minutes, peak in ((35, 23.25), (40, 23.75)):
                sample = {"start": 22, "off": 22.5, "peak": peak, "minutes": minutes,
                          "outdoor": -2, "completed": wall - 2 * CURRENT_MAX_AGE + index}
                model.learn_hybrid_residual(sample)
                model.learn_runtime_rise(sample)
        base = Decision(True, "HEATING")
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
            for preset, invalid_reason in (
                ("home", None),
                ("away", "AWAY_CYCLE"),
            ):
                self.runtime._clear_runtime_off_schedule()
                self.runtime.curve_tracker.cycle.preset = preset
                self.runtime.curve_tracker.cycle.invalid_reason = invalid_reason
                self.runtime.controller.settings = replace(self.runtime.controller.settings, minimum_on_time=39*60)
                self.assertTrue(self.runtime._apply_curve_prediction(base, now).heating)
                self.assertAlmostEqual(self.runtime.runtime_off_plan["planned_minutes"], 39)
                self.runtime._clear_runtime_off_schedule()
                self.runtime.controller.settings = replace(self.runtime.controller.settings, minimum_on_time=0)
                self.assertEqual(self.runtime._apply_curve_prediction(base, now).state, "PREDICTIVE_OFF")
                self.assertEqual(self.runtime.off_prediction["off_learning_source"], "long_term")
                self.assertEqual(self.runtime.off_prediction["off_model"], "runtime")
                fault = Decision(False, "FAULT")
                self.assertEqual(self.runtime._apply_curve_prediction(fault, now), fault)
            self.runtime._clear_runtime_off_schedule()
            self.runtime.controller.target = 24
            self.assertIsNone(self.runtime._apply_curve_prediction(base, now))
        self.runtime.curve_store = None

    # Extend a low hybrid forecast at the reservation; related: predictive_off_control.py.
    async def test_runtime_off_plan_extends_for_residual_shortfall(self):
        """Use current residual evidence with different weather histories."""
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveStandards
        from custom_components.adaptive_floor_heating.peak_prediction import sample

        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        model = CurveStandards()
        model.load_runtime_samples([(60, 1), (90, 2), (110, 3)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.mode = "auto"
        self.runtime.controller.settings = Settings(minimum_on_time=900, hot_tolerance=.5, sensor_timeout=3600)
        self.runtime.controller.temperature = 22.1
        self.runtime.controller.target = 23
        self.runtime.actuator.observed = True
        self.runtime.outdoor_sensor = "sensor.outdoor"
        self.write("sensor.outdoor", "1", {"unit_of_measurement": "°C", "device_class": "temperature"})
        base = Decision(True, "HEATING")
        try:
            for past_outdoor, comparable in ((8, True), (1, True)):
                with self.subTest(past_outdoor=past_outdoor):
                    self.runtime._clear_runtime_off_schedule()
                    model.peak_samples = [sample(22.5, 22.5, 23.5, minutes, past_outdoor, wall-86400-i)
                                          for i, minutes in enumerate((95, 100, 105))]
                    self.runtime.actuator.changed_at = now
                    self.runtime._sensor_samples["sensor.outdoor"] = self.states["sensor.outdoor"]
                    self.runtime.curve_tracker.cycle = CurveCycle(
                        "cold-long", wall, "THRESHOLD_START", "ECO", "WARM_HEATING",
                        21, 22.1, wall, wall+300)
                    with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=wall):
                        planned = self.runtime._apply_curve_prediction(base, now)
                    self.assertTrue(planned.heating)
                    self.assertAlmostEqual(self.runtime.runtime_off_plan["planned_minutes"], 100)
                    cutoff_wall = wall + planned.deadline - now
                    with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=cutoff_wall):
                        result = self.runtime._apply_curve_prediction(base, planned.deadline)
                    self.assertTrue(result.heating)
                    self.assertAlmostEqual(result.deadline - planned.deadline, 300)
                    extended_deadline = result.deadline
                    with patch.object(self.runtime, "_hybrid_peak", return_value=(None, 0)):
                        result = self.runtime._apply_curve_prediction(base, extended_deadline)
                        captured = self.runtime._predict_both_off(extended_deadline, live_forecast=self.runtime.off_prediction)
                    self.assertEqual(result.state, "PREDICTIVE_OFF")
                    self.assertEqual(self.runtime.active_off_model, "runtime")
                    support = self.runtime.hybrid_control_support
                    self.assertEqual(support["action"], "plan_off")
                    self.assertFalse(support["forecast_available"])
                    self.assertIn("curve", captured)
                    self.assertNotIn("curve", self.runtime._off_peak_deadlines)
        finally:
            self.runtime.curve_store = None

    async def test_runtime_reservation_stops_once_at_its_deadline_if_supported(self):
        """Schedule one cutoff and cancel stale or unsupported plans; related: runtime.py, panel.js."""
        from custom_components.adaptive_floor_heating.controller import Decision
        await self.runtime.async_start()
        now = self.hass.loop.time()
        self.runtime.actuator.changed_at = now
        base = Decision(True, "HEATING")
        def decide(at, *, required=30, minimum=25, extrapolated=False):
            return self.runtime._runtime_cutoff_decision(base, at, required, minimum, extrapolated)
        planned = decide(now)
        self.assertEqual(planned.deadline, now + 30*60)
        self.assertEqual(decide(now+25*60, required=40), planned)
        self.assertEqual(decide(planned.deadline).state, "PREDICTIVE_OFF")
        self.assertEqual(self.runtime.heating_prediction_info["planned_minutes"], 30)
        decide(now)
        self.assertEqual(decide(planned.deadline, extrapolated=True), base)
        self.assertIsNone(self.runtime._runtime_off_planned_at)
        decide(now)
        self.assertEqual(decide(planned.deadline, minimum=35), base)
        self.assertIsNone(self.runtime._runtime_off_planned_at)

    async def test_confirmed_peak_freezes_contiguous_cooling_and_restores(self):
        """Persist the exact confirmation-time curve, with gaps and malformed data isolated; related: storage.py."""
        import time
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
        from custom_components.adaptive_floor_heating.curve_memory import Bucket
        from custom_components.adaptive_floor_heating.storage import decode_state
        await self.runtime.async_start()
        wall = time.time()
        model = CurveStandards()
        memory = model.memory["COOLING"]
        memory.current = {0: Bucket(-.1, 0, 8, wall), 1: Bucket(-.2, 0, 8, wall),
                          3: Bucket(-.5, 0, 8, wall)}
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.last_off_prediction = {"off_at": wall-1800, "predictions": {"curve": 23.3},
                                             "confidences": {"curve": None}, "selected_model": "curve"}
        self.assertIsNone(self.runtime.last_cooling_prediction)
        self.runtime._record_peak_comparison(23.4, wall-1800, wall-600, completed_at=wall)
        saved = deepcopy(self.runtime.last_cooling_prediction)
        self.assertEqual(saved["peak_at"], wall-600)
        self.assertEqual(saved["temperature"], 23.4)
        self.assertEqual(saved["status"], "ready")
        self.assertEqual(len(saved["trajectory"]), 3)
        self.assertAlmostEqual(saved["trajectory"][-1][1], -.3)
        memory.current[0].mean = -1
        self.runtime._record_peak_comparison(23.4, wall-1800, wall-600, completed_at=wall+60)
        self.assertEqual(self.runtime.last_cooling_prediction, saved)
        decoded = decode_state(self.runtime.snapshot())
        self.assertEqual(decoded["last_cooling_prediction"], saved)
        self.runtime.curve_store = None
        restarted = self.make_runtime()
        await restarted.async_start()
        self.assertEqual(restarted.last_cooling_prediction, saved)
        await restarted.async_stop()
        bad = self.runtime.snapshot()
        bad["last_cooling_prediction"] = {**saved, "trajectory": [[0, 0], [10, -.1]]}
        self.assertIsNone(decode_state(bad)["last_cooling_prediction"])
        self.assertEqual(decode_state(bad)["target"], self.runtime.controller.target)

    async def test_confirmed_peak_without_cooling_evidence_is_explicit(self):
        import time
        await self.runtime.async_start()
        wall = time.time()
        self.runtime._record_peak_comparison(23, wall-1000, wall-300, completed_at=wall)
        self.assertEqual(self.runtime.last_cooling_prediction["status"], "insufficient_data")
        self.assertEqual(self.runtime.last_cooling_prediction["trajectory"], [[0, 0]])

    async def test_long_term_response_alone_cannot_substitute_for_selected_runtime_model(self):
        import time
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveResult, CurveStandards
        from custom_components.adaptive_floor_heating.curve_memory import CURRENT_MAX_AGE
        from dataclasses import replace
        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        old = wall - 4 * CURRENT_MAX_AGE
        model = CurveStandards()
        result = CurveResult(
            "lt-off", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", old-3600, old-1800, old, old,
            {i: 0.1 for i in range(6)}, 1, None,
            off_profile={"duration": 30, "slope": 1, "rise": 1,
                         "points": [[0, 0], [5, 0.1], [30, 1]]},
        )
        for i in range(8):
            self.assertTrue(model.apply(replace(result, cycle_id=f"lt-{i}", ended_at=old+i))[0])
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22.5
        self.runtime.actuator.observed = True
        self.runtime.actuator.changed_at = now - 1800
        self.seed_off_response(now, 22.5)
        self.runtime.curve_tracker.cycle = CurveCycle(
            "active", wall-1800, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22.2, 22.5, wall, wall+300, heating_buckets={0: 0.1, 1: 0.1, 2: 0.1},
        )
        decision = self.runtime._apply_curve_prediction(Decision(True, "HEATING"), now)
        self.assertIsNone(decision)
        self.assertIsNone(self.runtime.off_prediction)
        self.assertGreater(model.accepted["WARM_HEATING"], 0)
        self.runtime.curve_store = None

    async def test_curve_on_uses_long_term_heating_delay_and_cooling(self):
        import time
        from dataclasses import replace
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_learning import CurveCycle, CurveResult, CurveStandards
        from custom_components.adaptive_floor_heating.curve_memory import CURRENT_MAX_AGE
        await self.runtime.async_start()
        now, wall = self.hass.loop.time(), time.time()
        old = wall - 4 * CURRENT_MAX_AGE
        model = CurveStandards()
        heating = CurveResult(
            "lt-on", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", old-1800, old-900, old, old,
            {0: 0, 1: 0.1, 2: 0.1}, 0.5, None,
        )
        cooling = replace(heating, curve_type="COOLING", residual_rise=None,
                          buckets={i: -0.1 for i in range(6)})
        for i in range(8):
            model.apply(replace(heating, cycle_id=f"heat-{i}", ended_at=old+i))
            model.apply(replace(cooling, cycle_id=f"cool-{i}", ended_at=old+i))
        model.load_runtime_samples([(30, .4)] * 10)
        self.runtime.curve_store = SimpleNamespace(model=model)
        self.runtime.prediction_mode = "comfort"
        self.runtime.controller.target = 23
        self.runtime.controller.temperature = 22.65
        self.runtime.actuator.changed_at = now - 1800
        self.runtime.curve_tracker.cycle = CurveCycle(
            "active-cooling", wall-2000, "THRESHOLD_START", "BALANCED", "WARM_HEATING",
            22, 23.15, wall, wall+300, off_at=wall-1000, peak_at=wall-300,
        )
        decision = self.runtime._apply_curve_prediction(Decision(False, "IDLE"), now)
        self.assertEqual(decision.state, "PREDICTIVE_ON")
        self.assertEqual(model.memory["COOLING"].last_source, "long_term")
        self.assertEqual(self.runtime.start_prediction["cooling_source"], "global")
        self.assertEqual(self.runtime.start_prediction["cooling_layers"], ["long_term"])
        model.outdoor_cooling = {("COLD", i): (-0.02, 3) for i in range(6)}
        with patch.object(self.runtime, "_optional_temperature", return_value=-2):
            decision = self.runtime._apply_curve_prediction(Decision(False, "IDLE"), now)
            self.assertEqual(decision.state, "IDLE")
            self.assertEqual(self.runtime.start_prediction["cooling_source"], "outdoor")
            self.assertEqual(self.runtime.start_prediction["cooling_layers"], ["legacy"])
            model.outdoor_cooling.pop(("COLD", 1))
            decision = self.runtime._apply_curve_prediction(Decision(False, "IDLE"), now)
            self.assertEqual(decision.state, "PREDICTIVE_ON")
            self.assertEqual(self.runtime.start_prediction["cooling_source"], "global")
            self.assertEqual(self.runtime.start_prediction["cooling_layers"], ["long_term"])
            for index in range(6):
                for count in range(8):
                    model.outdoor_cooling_memory["COLD"].learn_conditioned_bucket(index, .02, wall-10+count)
            decision = self.runtime._apply_curve_prediction(Decision(False, "IDLE"), now)
            self.assertEqual(decision.state, "IDLE")
            self.assertEqual(self.runtime.start_prediction["cooling_source"], "outdoor")
            self.assertEqual(self.runtime.start_prediction["cooling_layers"], ["blended"])
            self.assertEqual(self.runtime.start_prediction["status"], "no_cooling")
            # Measured neighborhoods supersede fixed groups and require complete coverage.
            # Related: curve_storage.py, start_learning.py.
            self.runtime.curve_store.peak_bins = {i: [(-.02, -1.5)]*5 for i in range(6)}
            result = self.runtime._apply_curve_prediction(Decision(False, "IDLE"), now)
            self.assertEqual(result.state, "IDLE")
            self.assertEqual(self.runtime.start_prediction["outdoor_radius"], 1)
            self.runtime.curve_store.peak_bins[1] = [(-.02, 3.1)]*5
            result = self.runtime._apply_curve_prediction(Decision(False, "IDLE"), now)
            self.assertEqual(result.state, "PREDICTIVE_ON")
            self.assertEqual(self.runtime.start_prediction["cooling_source"], "global")
        self.runtime.curve_store = None

    async def test_occupancy_and_peak_comparison_survive_restart(self):
        import time
        from custom_components.adaptive_floor_heating.storage import decode_state
        await self.runtime.async_start()
        self.runtime.set_preset("away")
        self.runtime.set_preset("home")
        self.runtime.last_peak_comparison = {
            "actual_peak": 23.4, "predictions": {"existing": 23.5, "curve": 23.3},
            "errors": {"existing": 0.1, "curve": -0.1},
        }
        self.runtime.last_off_prediction = {
            "off_at": time.time(), "selected_model": "curve",
            "predictions": {"existing": 23.5, "curve": 23.3},
            "confidences": {"existing": 0.75, "curve": 0.5},
            "comparison_counts": {"existing": 5, "curve": 5},
            # Keep the measured ON baseline across restarts. Related: runtime.py, storage.py.
            "heating_start_temperature": 21.8,
        }
        saved = self.runtime.snapshot()
        # Preserve missing legacy baselines and reject invalid optional temperatures. Related: storage.py.
        legacy = {key: value for key, value in saved["last_off_prediction"].items()
                  if key != "heating_start_temperature"}
        self.assertNotIn("heating_start_temperature", decode_state({**saved, "last_off_prediction": legacy})["last_off_prediction"])
        for value in (0, -10, 21.8):
            prediction = {**legacy, "heating_start_temperature": value}
            self.assertEqual(decode_state({**saved, "last_off_prediction": prediction})["last_off_prediction"]["heating_start_temperature"], value)
        for value in (None, True, "21.8", float("nan"), float("inf"), 101):
            prediction = {**legacy, "heating_start_temperature": value}
            self.assertIsNone(decode_state({**saved, "last_off_prediction": prediction})["last_off_prediction"])
        await self.runtime.async_stop()
        self.runtime = self.make_runtime()
        await self.runtime.async_start()
        self.assertEqual(self.runtime.last_peak_comparison, saved["last_peak_comparison"])
        self.assertEqual(self.runtime.last_off_prediction, saved["last_off_prediction"])
        self.assertEqual(self.runtime._off_predictions, {})
        self.assertIsNone(self.runtime.observation.off_at)

    async def test_completed_peak_records_both_errors_without_unselected_commands(self):
        import time
        await self.runtime.async_start()
        now = self.hass.loop.time()
        observation = self.runtime.observation
        observation.seed_heater(False)
        observation.observe_heater(True, now - 2700, 22)
        for elapsed, temperature in ((600, 22.1), (1200, 22.2), (1500, 22.3)):
            observation.report_temperature(temperature, now - 2700 + elapsed)
        observation.observe_heater(False, now - 1200, 22.3)
        observation.report_temperature(22.6, now - 900)
        observation.report_temperature(22.3, now - 600)
        self.runtime._off_predictions = {"existing": 22.7, "curve": 22.5}
        self.runtime._off_diagnostic_at = confirmed_off_at = time.time() - 1200
        self.runtime.last_off_prediction = {
            "off_at": confirmed_off_at, "predictions": dict(self.runtime._off_predictions),
            "confidences": {"existing": None, "curve": None},
            "comparison_counts": {"existing": 0, "curve": 0},
        }
        self.write("sensor.room", "22.2")
        comparison = self.runtime.last_peak_comparison
        self.assertEqual(comparison["actual_peak"], 22.6)
        self.assertAlmostEqual(comparison["errors"]["existing"], 0.1)
        self.assertAlmostEqual(comparison["errors"]["curve"], -0.1)
        self.assertEqual(comparison["off_at"], confirmed_off_at)
        self.assertAlmostEqual(comparison["peak_at"] - comparison["off_at"], 300)
        self.assertAlmostEqual(comparison["completed_at"] - comparison["off_at"], 1200, delta=0.01)
        self.assertEqual(comparison["confidences"], {"existing": None, "curve": None})
        self.assertEqual(comparison["comparison_counts"], {"existing": 0, "curve": 0})
        self.assertEqual(len(self.runtime.prediction_errors["curve"]), 1)
        self.assertEqual(self.calls, [])

    async def test_state_sensors_only_expose_phases_and_never_run_predictors_or_commands(self):
        from custom_components.adaptive_floor_heating.diagnostics import DIAGNOSTIC_KEYS, diagnostic_snapshot
        await self.runtime.async_start()
        entities = {
            d.key: self.sensor.LearningStateSensor(self.entry, self.runtime, d)
            for d in self.sensor.STATE_SENSORS
        }
        snapshot_before, calls_before = self.runtime.snapshot(), list(self.calls)
        with patch.object(self.runtime.thermal_model, "predict_off_response", side_effect=AssertionError("prediction called")):
            sensor = entities["prediction_status"]
            reading = sensor.native_value
            attrs = sensor.extra_state_attributes
        self.assertNotIn("initial_learning_status", attrs)
        self.assertEqual(attrs["learning_status"], "idle")
        self.assertEqual({key: attrs[key] for key in DIAGNOSTIC_KEYS}, diagnostic_snapshot(self.runtime))
        self.assertIn(reading, sensor.entity_description.options)
        self.assertEqual(attrs["control_state"], self.runtime.decision.state)
        self.assertEqual(self.runtime.snapshot(), snapshot_before)
        self.assertEqual(self.calls, calls_before)
        self.assertEqual(len(entities), 1)
        self.assertEqual(sensor._attr_unique_id, "one_prediction_status")
        self.assertIsNone(sensor.entity_description.state_class)
        self.assertIsNone(sensor.entity_description.native_unit_of_measurement)

    async def test_actual_peak_without_forecast_does_not_reuse_old_predictions(self):
        await self.runtime.async_start()
        self.runtime.last_off_prediction = {
            "off_at": 1790982000, "selected_model": "existing",
            "predictions": {"existing": 24.7}, "confidences": {"existing": 0.8},
        }
        now = self.hass.loop.time()
        observation = self.runtime.observation
        observation.seed_heater(False)
        observation.observe_heater(True, now - 2700, 22)
        for elapsed, temperature in ((600, 22.1), (1200, 22.2), (1500, 22.3)):
            observation.report_temperature(temperature, now - 2700 + elapsed)
        observation.observe_heater(False, now - 1200, 22.3)
        observation.report_temperature(22.6, now - 900)
        observation.report_temperature(22.3, now - 600)
        self.write("sensor.room", "22.2")
        self.assertEqual(self.runtime.last_peak_comparison["actual_peak"], 22.6)
        self.assertEqual(self.runtime.last_peak_comparison["errors"], {})
        self.assertEqual(self.runtime.last_peak_comparison["predictions"], {})
        self.assertEqual(self.calls, [])

    def test_device_naming_preserves_registered_name_and_ignores_entry_count_for_new_ids(self):
        from custom_components.adaptive_floor_heating.entity_naming import device_name, entity_id

        second = self.new_entry("two")
        second.data["device_name"] = "Kitchen Heating"
        self.assertEqual(device_name(self.hass, self.entry), self.entry.title)
        self.assertEqual(
            self.hass.registered_device_lookup,
            ((DOMAIN, self.entry.entry_id), self.entry.entry_id),
        )
        self.assertEqual(device_name(self.hass, second), "Kitchen Heating")
        self.hass.registered_device = SimpleNamespace(name="Original name", name_by_user="My heating")
        self.assertEqual(device_name(self.hass, self.entry), "Original name")
        self.hass.config_entries.async_entries = lambda domain: [self.entry, second]
        self.assertEqual(
            entity_id(self.hass, second, "climate", ""),
            "climate.kitchen_heating",
        )
        self.hass.config_entries.async_entries = lambda domain: [second]
        self.assertEqual(
            entity_id(self.hass, second, "sensor", "learning_status"),
            "sensor.kitchen_heating_learning_status",
        )

    async def test_predictive_off_waits_for_minimum_on_time(self):
        from custom_components.adaptive_floor_heating.curve_learning import CurveStandards

        self.runtime = self.make_runtime(Settings(minimum_on_time=60, minimum_off_time=0))
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("auto")
        await self.settle()
        model = CurveStandards()
        model.load_runtime_samples([(20, 1), (30, 2.5), (40, 3)])
        self.runtime.curve_store = SimpleNamespace(model=model)
        now = self.hass.loop.time()
        self.write("sensor.room", "20.0")

        self.runtime.evaluate()
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.assertNotEqual(self.runtime.decision.state, "PREDICTIVE_OFF")

        self.runtime.actuator.changed_at = now - 31 * 60
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual(self.calls[-1][1], "turn_off")
        self.assertFalse(self.runtime.actuator.observed)
        self.runtime.curve_store = None

    async def test_home_away_presets_apply_configured_setpoints(self):
        self.runtime.controller.settings = Settings(home_temperature=23, away_temperature=18)
        await self.runtime.async_start()
        self.runtime.set_preset("away")
        self.assertEqual(self.runtime.controller.target, 18)
        self.runtime.set_preset("home")
        self.assertEqual(self.runtime.controller.target, 23)
        with self.assertRaises(ValueError):
            self.runtime.set_preset("comfort")

    # Follow the same OFF interval through preset edits and the next observed ON; related: history.py.
    async def test_off_preset_changes_preserve_peak_comparison_and_off_duration(self):
        from time import time

        await self.runtime.async_start()
        for presets in ((), ("away",), ("away", "home")):
            with self.subTest(presets=presets):
                fresh = self.make_runtime()
                self.runtime.observation = fresh.observation
                self.runtime.curve_tracker = fresh.curve_tracker
                self.runtime.set_preset("home")
                now = self.hass.loop.time()
                off_at = now - 1800
                wall_off = time() - 1800
                observation = self.runtime.observation
                observation.seed_heater(False)
                observation.observe_heater(True, off_at - 600, 22)
                observation.observe_heater(False, off_at, 23.2)
                self.runtime.last_peak_comparison = None
                self.runtime._off_diagnostic_at = wall_off
                predictions = {"curve": 23.5}
                self.runtime._off_predictions = dict(predictions)
                self.runtime.last_off_prediction = {"off_at": wall_off, "predictions": predictions}

                with patch.object(self.runtime, "evaluate"):
                    self.runtime.actuator.pending = True
                    for preset in presets:
                        self.runtime.set_preset(preset)
                    self.assertEqual(observation.off_at, off_at)
                    self.assertEqual(self.runtime._off_predictions, predictions)

                    for elapsed, temperature in ((300, 23.6), (600, 23.3), (900, 23.2)):
                        self.runtime._report_learning_temperature(
                            temperature, off_at + elapsed, wall_off + elapsed, None)
                    self.assertEqual(observation.completed_cycles, 1)
                    self.assertEqual(observation.last_cycle.peak_temperature, 23.6)
                    comparison = self.runtime.last_peak_comparison
                    self.assertEqual(comparison["predictions"], predictions)
                    self.assertAlmostEqual(comparison["errors"]["curve"], -.1)
                    self.assertEqual(self.runtime._off_predictions, {})

                    self.write("switch.heater", "on")
                    self.assertTrue(self.runtime.actuator.observed)
                    self.assertAlmostEqual(observation.off_context(self.hass.loop.time())["off_minutes"],
                                           30.0, places=2)
                    self.runtime.actuator.pending = False
                    self.write("switch.heater", "off")
                self.runtime.actuator.pending = None

    # Exercise the confirmed ON boundary and outage protection; related: runtime.py, curve_learning.py.
    async def test_preset_change_keeps_live_forecast_until_confirmed_on(self):
        from time import time

        await self.runtime.async_start()
        now = self.hass.loop.time()
        observation = self.runtime.observation
        observation.observe_heater(True, now - 600, 22)
        observation.observe_heater(False, now - 300, 23)
        wall_off = time() - 300
        saved = {"off_at": wall_off, "predictions": {"curve": 23.5}}
        self.runtime.last_off_prediction = saved
        self.runtime._off_predictions = dict(saved["predictions"])
        self.runtime._off_diagnostic_at = wall_off

        with patch.object(self.runtime, "evaluate"):
            self.runtime.actuator.pending = True
            self.runtime.set_preset("away")
            self.assertEqual(self.runtime._off_predictions, saved["predictions"])
            self.assertEqual(self.runtime._off_diagnostic_at, wall_off)
            self.write("switch.heater", "on")
            self.assertTrue(self.runtime.actuator.observed)
            self.assertEqual(self.runtime._off_predictions, {})
            self.assertIsNone(self.runtime._off_diagnostic_at)
            self.assertEqual(self.runtime.last_off_prediction, saved)
            self.runtime.set_preset("home")
            self.assertIsNone(observation.heating_started)
        self.runtime.actuator.pending = None

    async def test_preset_change_during_unknown_heater_state_invalidates_stale_off_curve(self):
        from time import time

        await self.runtime.async_start()
        tracker = self.runtime.curve_tracker
        wall = time()
        tracker.seed(False, 22, wall - 601)
        tracker.switch(True, wall - 600, hold_settings={"target_temperature": 23})
        tracker.switch(False, wall - 300)
        now = self.hass.loop.time()
        observation = self.runtime.observation
        observation.observe_heater(True, now - 600, 22)
        observation.observe_heater(False, now - 300, 23)

        with patch.object(self.runtime, "evaluate"):
            self.write("switch.heater", "unavailable")
            self.assertIsNone(self.runtime.actuator.observed)
            self.assertIs(tracker.heater, False)
            self.runtime.set_preset("away")
        self.assertEqual(tracker.cycle.invalid_reason, "MANUAL_PRESET_CHANGE")
        self.assertIsNone(observation.off_at)

    async def test_residual_target_tracks_auto_stop_offset_for_wait(self):
        # Check upper-target boundaries for residual waiting; related: runtime.py.
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.history import CompletedCycle

        await self.runtime.async_start()
        self.runtime.controller.target = 23
        for _ in range(10):
            self.runtime.thermal_model.add_cycle(CompletedCycle(30, 1, 60, 0.4))
        now = self.hass.loop.time()
        for offset in (0.5, 1.0):
            self.runtime.controller.settings = Settings(
                hot_tolerance=offset, minimum_on_time=0, minimum_off_time=0
            )
            for on in (True, False):
                self.runtime.actuator.observed = on
                self.runtime.actuator.changed_at = now - 1200
                for below in (True, False):
                    temperature = 23 + offset - 1 - (0.01 if below else 0)
                    self.runtime.controller.temperature = temperature
                    self.runtime.observation.seed_heater(False)
                    self.runtime.observation.observe_heater(True, now - 1800, temperature)
                    self.runtime.observation.observe_heater(False, now - 1200, temperature)
                    if not on:
                        # Reuse the condition-matched forecast captured at OFF, not an unrelated global mean.
                        self.runtime._off_predictions = {"existing": temperature + 1}
                        self.runtime._off_peak_deadlines = {"existing": now + 600}
                    result = self.runtime._apply_learned_prediction(
                        Decision(True, "HEATING"), now
                    )
                    expected = "HEATING" if below or on else "PREDICTIVE_WAIT"
                    self.assertEqual(result.state, expected, (offset, on, below))

    async def test_heat_and_auto_are_distinct_control_modes(self):
        await self.runtime.async_start()
        self.write("sensor.room", "18")
        self.runtime.set_mode("heat")
        await self.settle()
        self.assertTrue(self.runtime.actuator.observed)
        self.runtime.set_mode("off")
        await self.settle()
        self.runtime.set_mode("auto")
        self.runtime._minimum_off_until = self.hass.loop.time()
        self.runtime.evaluate()
        await self.settle()
        self.assertEqual(self.runtime.controller.mode, "auto")
        self.assertTrue(self.runtime.actuator.observed)

    async def test_mode_resume_clears_off_retry_exhaustion_with_fault(self):
        # A Climate heater can report idle before its OFF setpoint echo is confirmed.
        await self.runtime.async_start()
        runtime = self.runtime
        self.write("sensor.room", "18")
        runtime.controller.faults.add("actuation_fault")
        runtime.actuator.off_exhausted = True
        runtime.set_mode("heat")
        await self.settle()
        self.assertNotIn("actuation_fault", runtime.controller.faults)
        self.assertFalse(runtime.actuator.off_exhausted)
        self.assertTrue(runtime.actuator.observed)
