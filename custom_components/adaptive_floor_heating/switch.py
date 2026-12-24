"""Expose predictive ON while retaining legacy intent values; related: runtime.py, storage.py, select.py."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers import entity_registry as er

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
    # Remove only the retired precision switch. Related: time.py, storage.py.
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.domain == "switch" and registered.unique_id == f"{entry.entry_id}_temperature_hold":
            registry.async_remove(registered.entity_id)
    async_add_entities([
        PredictionOnSwitch(entry, entry.runtime_data),
        SunriseSavingSwitch(entry, entry.runtime_data),
        AutomaticSavingSwitch(entry, entry.runtime_data),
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
        return self._runtime.prediction_on

    @property
    def extra_state_attributes(self) -> dict:
        return _activation_attributes(self._runtime)

    async def async_turn_on(self, **kwargs) -> None:
        if not self.is_on:
            _require_activation_samples(self._runtime)
        self._runtime.set_prediction_on(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._runtime.set_prediction_on(False)


# Keep morning saving independent. Related: runtime.py, frontend/panel.js.
class AutomaticSavingSwitch(SwitchEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "automatic_saving"
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, entry, runtime) -> None:
        self._runtime = runtime
        key = self._attr_translation_key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self.entity_id = entity_id(runtime.hass, entry, "switch", key)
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
        return self._runtime.automatic_saving

    async def async_turn_on(self, **kwargs) -> None:
        self._runtime.set_automatic_saving(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._runtime.set_automatic_saving(False)


class SunriseSavingSwitch(SwitchEntity):
    """Cap AUTO heating during daylight. Related: runtime.py."""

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
