"""Own thermostat runtimes and heater claims; related: runtime.py, climate.py and sensor.py."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from math import isfinite

from .const import (
    CONF_CLIMATE_HIGH, CONF_CLIMATE_LOW,
    CONF_HEATER, CONF_MODE, CONF_ROOM_COUNT, CONF_TEMPERATURE_SENSOR, CONF_ZONES,
    CONF_OUTDOOR_TEMPERATURE_SENSOR, CONF_SUNRISE_WEATHER_ENTITY,
    CONF_WORKDAY, CONF_TOMORROW,
    DOMAIN, HEATER_HOLD_GRACE_SECONDS, MODE_MULTI_ZONE, MODE_MULTI_ZONE_INTEGRATED, MODE_STANDALONE,
)

_LOGGER = logging.getLogger(__name__)
# Heaters a runtime left running for its successor; related: runtime.py.
HELD_HEATERS = "held_heaters"

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


# Declare UI-only setup with HA's validator while keeping HA imports lazy; related: config_flow.py, manifest.json.
def _config_entry_only_schema(config: dict) -> dict:
    from homeassistant.helpers import config_validation as cv

    return cv.config_entry_only_config_schema(DOMAIN)(config)


CONFIG_SCHEMA = _config_entry_only_schema


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Load the shared sidebar shell once; related: panel.py, frontend/panel.js."""
    from .panel import async_setup_panel

    await async_setup_panel(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Reserve entry heaters before forwarding controls, settings, and diagnostics."""
    from homeassistant.const import Platform
    from homeassistant.exceptions import ConfigEntryError

    from .controller import Settings
    from .runtime import HeatingRuntime

    if entry.data.get(CONF_MODE) == MODE_MULTI_ZONE:
        # Preserve legacy entries; their per-room sensors cannot imply one shared sensor.
        entry.runtime_data = None
        return True
    mode = entry.data.get(CONF_MODE)
    if mode not in (MODE_STANDALONE, MODE_MULTI_ZONE_INTEGRATED):
        raise ConfigEntryError("Unknown heating control mode")
    if mode == MODE_MULTI_ZONE_INTEGRATED:
        zones = entry.data.get(CONF_ZONES)
        if not isinstance(zones, list) or any(not isinstance(zone, dict) for zone in zones):
            raise ConfigEntryError("Invalid integrated multi-room configuration")
        heaters = [zone.get(CONF_HEATER) for zone in zones]
    else:
        heaters = [entry.data.get(CONF_HEATER)]
    # Resolve the editable sensor before creating the runtime; related: config_flow.py, runtime.py.
    sensor = entry.options.get(CONF_TEMPERATURE_SENSOR, entry.data.get(CONF_TEMPERATURE_SENSOR))
    if mode == MODE_MULTI_ZONE_INTEGRATED and (
        len(heaters) != entry.data.get(CONF_ROOM_COUNT) or len(heaters) < 2
    ):
        raise ConfigEntryError("Invalid integrated multi-room configuration")
    # Standalone Climate targets are stored separately from thermostat settings. See config_flow.py and runtime.py.
    domains = ("switch.", "climate.") if mode == MODE_STANDALONE else ("switch.",)
    if (not heaters
            or any(not isinstance(heater, str) or not heater.startswith(domains) for heater in heaters)
            or len(set(heaters)) != len(heaters)
            or not isinstance(sensor, str) or not sensor.startswith("sensor.")):
        raise ConfigEntryError("Invalid heater or temperature sensor configuration")
    if heaters[0].startswith("climate."):
        low, high = (entry.options.get(key) for key in (CONF_CLIMATE_LOW, CONF_CLIMATE_HIGH))
        if (any(isinstance(value, bool) or not isinstance(value, (int, float))
                or not isfinite(value) for value in (low, high)) or low >= high):
            raise ConfigEntryError("Invalid Climate heating targets")
    owners = hass.data.setdefault(DOMAIN, {}).setdefault("owners", {})
    if any(heater in owners and owners[heater] != entry.entry_id for heater in heaters):
        raise ConfigEntryError("This heater is already owned by another thermostat")
    try:
        settings = Settings.from_options(dict(entry.options))
    except ValueError as err:
        raise ConfigEntryError(f"Invalid control setting: {err}") from err
    previous = getattr(entry, "runtime_data", None)
    if previous is not None and previous.started:
        if not await previous.async_stop_for_reload():
            raise ConfigEntryError("The previous runtime has not confirmed heater OFF")
    for heater in heaters:
        owners[heater] = entry.entry_id
    runtime = entry.runtime_data = HeatingRuntime(hass, entry, settings)
    try:
        await hass.config_entries.async_forward_entry_setups(
            entry, [Platform.CLIMATE, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT, Platform.NUMBER, Platform.SWITCH, Platform.BUTTON, Platform.TIME]
        )
    except BaseException:
        if await runtime.async_stop():
            for heater in heaters:
                owners.pop(heater, None)
        raise
    # A successor now controls the heaters its predecessor kept running; related: runtime.py.
    held = hass.data.setdefault(DOMAIN, {}).setdefault(HELD_HEATERS, {})
    for heater in heaters:
        held.pop(heater, None)
    entry.async_on_unload(entry.add_update_listener(_async_update_options))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Detach control without interrupting a running heat cycle; related: runtime.py."""
    from homeassistant.const import Platform

    runtime = entry.runtime_data
    if runtime is None:
        return True
    keeps_running = runtime.keeps_heater_running_on_detach
    if not await runtime.async_stop_for_reload():
        return False
    unloaded = await hass.config_entries.async_unload_platforms(
        entry, [Platform.CLIMATE, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT, Platform.NUMBER, Platform.SWITCH, Platform.BUTTON, Platform.TIME]
    )
    if unloaded:
        for heater in runtime.heaters:
            hass.data[DOMAIN]["owners"].pop(heater, None)
        if keeps_running:
            _async_guard_held_heaters(hass, runtime.heaters, runtime.climate_targets)
    else:
        await runtime.async_start(clear_idle_reload_wait=False)
    return unloaded


def _async_guard_held_heaters(hass: HomeAssistant, heaters, climate_targets) -> None:
    """Turn a heater OFF if no runtime claims it within the hold grace; related: runtime.py."""
    from homeassistant.core import callback

    held = hass.data.setdefault(DOMAIN, {}).setdefault(HELD_HEATERS, {})
    token = object()
    low = climate_targets[False] if isinstance(climate_targets, dict) else None
    for heater in heaters:
        held[heater] = (token, low)

    async def release(released: list[str]) -> None:
        for heater in released:
            try:
                if heater.startswith("climate.") and low is not None:
                    await hass.services.async_call(
                        "climate", "set_temperature",
                        {"entity_id": heater, "temperature": low}, blocking=False,
                    )
                else:
                    await hass.services.async_call(
                        "switch", "turn_off", {"entity_id": heater}, blocking=False,
                    )
            except Exception as err:
                _LOGGER.error("Held heater %s could not be released (%s)", heater, type(err).__name__)
        _LOGGER.warning(
            "Turned off %s: no thermostat reloaded within %ss",
            ", ".join(released), HEATER_HOLD_GRACE_SECONDS,
        )

    @callback
    def check(_now=None) -> None:
        released = [heater for heater in heaters
                    if (record := held.get(heater)) is not None and record[0] is token]
        for heater in released:
            held.pop(heater, None)
        if released:
            hass.async_create_task(release(released))

    hass.loop.call_later(HEATER_HOLD_GRACE_SECONDS, check)


async def _async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply validated settings through a safe unload/reload boundary."""
    from .controller import Settings

    runtime = entry.runtime_data
    if runtime is not None:
        try:
            optional_sensors_match = all(
                entry.options.get(key) == getattr(runtime, attribute, None)
                for key, attribute in (
                    (CONF_OUTDOOR_TEMPERATURE_SENSOR, "outdoor_sensor"),
                    (CONF_SUNRISE_WEATHER_ENTITY, "sunrise_weather_entity"),
                    (CONF_WORKDAY, "workday_sensor"),
                    (CONF_TOMORROW, "tomorrow_workday_sensor"),
                )
            )
            if (Settings.from_options(dict(entry.options)) == runtime.controller.settings
                    and optional_sensors_match
                    and entry.options.get(CONF_TEMPERATURE_SENSOR, entry.data.get(CONF_TEMPERATURE_SENSOR)) == runtime.sensor
                    and (runtime.climate_targets is None or runtime.climate_targets == {
                        False: entry.options.get(CONF_CLIMATE_LOW),
                        True: entry.options.get(CONF_CLIMATE_HIGH),
                    })):
                return
        except ValueError:
            pass
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove persisted intent only when the user removes the config entry."""
    from .storage import RuntimeStore, ThermalLearningStore
    from .curve_storage import CurveStore

    await RuntimeStore(hass, entry.entry_id).remove()
    await ThermalLearningStore(hass, entry.entry_id).remove()
    if callable(getattr(getattr(hass, "config", None), "path", None)):
        await CurveStore(hass, entry.entry_id).remove()
