"""Expose the saving schedule's local times; related: runtime.py, switch.py, storage.py."""

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.helpers import entity_registry as er
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN
from .entity_naming import device_name, entity_id


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    # Retire only this entry's old schedule entities. Related: runtime.py, switch.py.
    registry = er.async_get(hass)
    retired = {f"{entry.entry_id}_sunrise_start", f"{entry.entry_id}_sunrise_end"}
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.domain == "time" and registered.unique_id in retired:
            registry.async_remove(registered.entity_id)
    async_add_entities([DepartureTime(entry, entry.runtime_data)])


class DepartureTime(TimeEntity):
    """Edit the local workday deadline."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry, runtime) -> None:
        self._runtime = runtime
        key = "departure_time"
        self._attr_translation_key = key
        self._attr_icon = "mdi:clock-end"
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self.entity_id = entity_id(runtime.hass, entry, "time", key)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=device_name(runtime.hass, entry),
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.subscribe(self.async_write_ha_state))
        await self._runtime.async_start()

    @property
    def native_value(self) -> time:
        return self._runtime.departure_time

    async def async_set_value(self, value: time) -> None:
        self._runtime.set_departure_time(value)
