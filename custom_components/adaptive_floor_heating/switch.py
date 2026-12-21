"""Expose predictive ON while retaining legacy intent values; related: runtime.py, storage.py, select.py."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN
from .entity_naming import device_name, entity_id
from .runtime import MIN_PREDICTIVE_ACTIVATION_SAMPLES


# Enforce the same minimum on native switch service calls and in the panel. Related: runtime.py, frontend/panel.js.
def _activation_attributes(runtime):
    return {"sample_count": runtime.predictive_activation_sample_count,
            "required_runtime_samples": MIN_PREDICTIVE_ACTIVATION_SAMPLES}


def _require_activation_samples(runtime):
    count = runtime.predictive_activation_sample_count
    if count < MIN_PREDICTIVE_ACTIVATION_SAMPLES:
        raise ServiceValidationError(
            f"At least {MIN_PREDICTIVE_ACTIVATION_SAMPLES} heating samples are required ({count} available)."
        )


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Register the replacement predictive-start switch; related: __init__.py."""
    async_add_entities([
        PredictionOnSwitch(entry, entry.runtime_data),
        SunriseSavingSwitch(entry, entry.runtime_data),
        TemperatureHoldSwitch(entry, entry.runtime_data),
    ])


class PredictionOnSwitch(SwitchEntity):
    """Map legacy eco to OFF and balanced/comfort to ON without rewriting history."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "예측 ON"
    _attr_icon = "mdi:crystal-ball"

    def __init__(self, entry, runtime) -> None:
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_prediction_on"
        self.entity_id = entity_id(runtime.hass, entry, "switch", "prediction_on")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=device_name(runtime.hass, entry),
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe(self.async_write_ha_state))
        await self._runtime.async_start()

    @property
    def is_on(self) -> bool:
        return self._runtime.prediction_mode != "eco"

    @property
    def extra_state_attributes(self) -> dict:
        return _activation_attributes(self._runtime)

    async def async_turn_on(self, **kwargs) -> None:
        if not self.is_on:
            _require_activation_samples(self._runtime)
        self._runtime.set_prediction_mode("comfort")

    async def async_turn_off(self, **kwargs) -> None:
        self._runtime.set_prediction_mode("eco")


# No forecast training gate for thermostat-only control. Related: runtime.py, frontend/panel.js.
class TemperatureHoldSwitch(SwitchEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "temperature_hold"
    _attr_icon = "mdi:thermometer-lines"

    def __init__(self, entry, runtime) -> None:
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_temperature_hold"
        self.entity_id = entity_id(runtime.hass, entry, "switch", "temperature_hold")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=device_name(runtime.hass, entry),
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe(self.async_write_ha_state))
        await self._runtime.async_start()

    @property
    def is_on(self) -> bool:
        return self._runtime.controller.temperature_hold

    async def async_turn_on(self, **kwargs) -> None:
        self._runtime.set_temperature_hold(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._runtime.set_temperature_hold(False)


class SunriseSavingSwitch(SwitchEntity):
    """Toggle the daily saving schedule; related: runtime.py, time.py."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "sunrise_saving"
    _attr_icon = "mdi:weather-sunset-up"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry, runtime) -> None:
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_sunrise_saving"
        self.entity_id = entity_id(runtime.hass, entry, "switch", "sunrise_saving")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=device_name(runtime.hass, entry),
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe(self.async_write_ha_state))
        await self._runtime.async_start()

    @property
    def is_on(self) -> bool:
        return self._runtime.sunrise_enabled

    @property
    def extra_state_attributes(self) -> dict:
        return _activation_attributes(self._runtime)

    async def async_turn_on(self, **kwargs) -> None:
        if not self.is_on:
            _require_activation_samples(self._runtime)
        self._runtime.set_sunrise_schedule(enabled=True)

    async def async_turn_off(self, **kwargs) -> None:
        self._runtime.set_sunrise_schedule(enabled=False)
