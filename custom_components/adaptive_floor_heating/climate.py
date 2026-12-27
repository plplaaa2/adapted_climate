"""Expose standalone thermostat intent; related: runtime.py and controller.py."""

from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN, MAX_TARGET, MIN_TARGET
from .entity_naming import device_name, entity_id
from .curve_api import heating_curve_preview
from .diagnostics import learning_summary


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Create one thermostat for the standalone runtime assigned to this entry."""
    async_add_entities([AdaptiveFloorHeatingClimate(entry, entry.runtime_data)])


class AdaptiveFloorHeatingClimate(ClimateEntity):
    """A non-polling thermostat driven by validated reports and monotonic timers."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    # Keep large live diagnostics out of Recorder. Related: curve_api.py, frontend/panel.js.
    _unrecorded_attributes = frozenset({
        "control_state", "faults", "startup_status", "startup_waiting_entities",
        "heater_entity_id", "heater_entity_ids",
        "temperature_sensor_entity_id", "heater_confirmed_on", "heater_command_pending",
        "curve_fallback_reason", "hybrid_control_support", "start_prediction", "start_learning",
        "heating_prediction_info", "prediction_on", "sunrise_saving_enabled",
        "automatic_saving_enabled",
        "effective_start_tolerance", "effective_stop_tolerance",
        "sunrise_saving_active", "active_off_model", "runtime_off_plan",
        "last_off_prediction", "last_peak_comparison", "curve_learning_counts",
        "runtime_learning_samples", "curve_rejected_counts", "curve_last_quality_reason",
        "curve_phase", "operation_history_available",
        "heating_curve_preview", "curve_memory", "learning_summary",
        "off_prediction", "last_cooling_prediction",
        "departure_observation_history",
    })
    _attr_name = None
    _attr_icon = "mdi:heating-coil"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.AUTO]
    _attr_preset_modes = ["home", "away"]
    _attr_min_temp = MIN_TARGET
    _attr_max_temp = MAX_TARGET
    _attr_target_temperature_step = 0.1
    _attr_precision = 0.1
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.PRESET_MODE
    )

    def __init__(self, entry, runtime) -> None:
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_climate"
        self.entity_id = entity_id(runtime.hass, entry, "climate", "")
        # Register the software thermostat; related: const.py and config_flow.py.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=device_name(runtime.hass, entry),
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe(self.async_write_ha_state))
        await self._runtime.async_start()

    async def async_will_remove_from_hass(self) -> None:
        # Entity disable/removal also stops control, even without entry unloading.
        await self._runtime.async_stop()
        await super().async_will_remove_from_hass()

    @property
    def available(self) -> bool:
        model = self._runtime.controller
        if not self._runtime.started or model.sensor_fault:
            return False
        if getattr(self._runtime, "startup_waiting", False):
            return True
        return model.temperature is not None and self._runtime.actuator.observed is not None

    # Expose controller temperatures in Celsius; related: controller.py, runtime.py.
    @property
    def native_current_temperature(self) -> float | None:
        return self._runtime.controller.temperature

    @property
    def native_target_temperature(self) -> float:
        return self._runtime.controller.target

    # Expose legacy names only before Home Assistant provided the native API.
    if not hasattr(ClimateEntity, "native_temperature_unit"):
        _attr_temperature_unit = _attr_native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode(self._runtime.controller.mode)

    @property
    def hvac_action(self) -> HVACAction | None:
        observed = self._runtime.actuator.observed
        if not self.available or (self.hvac_mode == HVACMode.OFF and observed):
            return None
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        if observed is None:
            return None
        return HVACAction.HEATING if observed else HVACAction.IDLE

    @property
    def preset_mode(self) -> str:
        return self._runtime.preset

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        runtime = self._runtime
        faults = sorted(runtime.controller.faults)
        if runtime.controller.sensor_fault:
            faults.append("sensor_fault")
        return {
            "operation_history_available": runtime.curve_store is not None,
            "control_state": runtime.decision.state,
            "faults": faults,
            "startup_status": getattr(runtime, "startup_status", None),
            "startup_waiting_entities": list(getattr(runtime, "startup_waiting_entities", ())),
            "heater_entity_id": runtime.heater,
            "heater_entity_ids": list(runtime.heaters),
            "temperature_sensor_entity_id": runtime.sensor,
            "heater_confirmed_on": runtime.actuator.observed,
            "heater_command_pending": runtime.actuator.pending,
            "curve_fallback_reason": runtime.curve_fallback_reason,
            "hybrid_control_support": getattr(runtime, "hybrid_control_support", None),
            # Selected prediction and independent result comparison; related: runtime.py.
            "off_prediction": runtime.off_prediction,
            "start_prediction": runtime.start_prediction,
            "departure_observation": runtime.departure.summary(),
            # Export full observations without multiplying Recorder attribute storage. Related: departure_cooling.py, panel.js.
            "departure_observation_history": runtime.departure.summary(include_history=True),
            "morning_saving": dict(runtime.morning_plan),
            # Completed predictive ON diagnostics. Related: start_learning.py, curve_storage.py.
            "start_learning": getattr(getattr(runtime, "curve_store", None), "start_summary", None),
            "heating_prediction_info": runtime.heating_prediction_info,
            "prediction_on": runtime.prediction_on,
            # Report active limits without changing saved settings. Related: controller.py.
            "effective_start_tolerance": runtime.controller.start_tolerance(),
            "effective_stop_tolerance": runtime.controller.stop_tolerance(),
            "sunrise_saving_enabled": runtime.sunrise_enabled,
            "automatic_saving_enabled": runtime.automatic_saving,
            "sunrise_saving_active": runtime.sunrise_saving_active,
            "active_off_model": runtime.active_off_model,
            # Expose the fallback plan independently of the current model; related: runtime.py, frontend/panel.js.
            "runtime_off_plan": dict(runtime.runtime_off_plan) if runtime.runtime_off_plan else None,
            # Read-only learned reference at the current heating phase; related: curve_api.py, panel.js.
            "heating_curve_preview": heating_curve_preview(runtime),
            "last_off_prediction": runtime.last_off_prediction,
            "last_peak_comparison": runtime.last_peak_comparison,
            "last_cooling_prediction": runtime.last_cooling_prediction,
            # Read-only learning coverage and OFF model validation; related: diagnostics.py, panel.js.
            "learning_summary": learning_summary(runtime),
            "curve_memory": (
                {curve: memory.diagnostics() for curve, memory in runtime.curve_store.model.memory.items()}
                if runtime.curve_store is not None else {}
            ),
            "curve_learning_counts": (
                dict(runtime.curve_store.model.accepted) if runtime.curve_store is not None else {}
            ),
            "runtime_learning_samples": (
                len(runtime.curve_store.model.runtime_samples) if runtime.curve_store is not None else 0
            ),
            "curve_rejected_counts": (
                dict(runtime.curve_store.model.rejected) if runtime.curve_store is not None else {}
            ),
            "curve_last_quality_reason": (
                runtime.curve_store.model.last_reason if runtime.curve_store is not None else None
            ),
            "curve_phase": (
                "idle" if runtime.curve_tracker.cycle is None else
                "cooling" if runtime.curve_tracker.cycle.peak_at is not None else
                "post_heat_rise" if runtime.curve_tracker.cycle.off_at is not None else "heating"
            ),
        }

    async def async_set_temperature(self, **kwargs: Any) -> None:
        try:
            self._runtime.set_target(kwargs.get(ATTR_TEMPERATURE))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        try:
            self._runtime.set_mode(hvac_mode)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        try:
            self._runtime.set_preset(preset_mode)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)
