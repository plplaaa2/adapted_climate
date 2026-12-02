"""Build short entity IDs; related: __init__.py, climate.py, sensor.py, select.py."""

from .const import CONF_DEVICE_NAME, DOMAIN, MODE_MULTI_ZONE_INTEGRATED, MODE_STANDALONE, NAME

_PREFIX = "adaptive_heating_climate"
_MODES = (MODE_STANDALONE, MODE_MULTI_ZONE_INTEGRATED)


def device_name(hass, entry) -> str:
    """Preserve the registered name; related: device_registry.py, test_runtime.py."""
    from homeassistant.helpers import device_registry as dr

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    if device is not None and device.name is not None:
        return device.name
    return entry.data.get(CONF_DEVICE_NAME) or entry.title or NAME


def active_entries(hass):
    """Keep room numbering in config entry creation order."""
    return [
        item for item in hass.config_entries.async_entries(DOMAIN)
        if item.data.get("mode") in _MODES
    ]


def entity_id(hass, entry, platform: str, key: str) -> str:
    """Suggest a compact ID without changing the stable unique ID."""
    # HA keeps registered IDs and resolves new collisions. Related: config_flow.py, __init__.py.
    if name := entry.data.get(CONF_DEVICE_NAME):
        from homeassistant.util import slugify

        prefix = slugify(name) or _PREFIX
        return f"{platform}.{prefix}" + (f"_{key}" if key else "")

    entries = active_entries(hass)
    prefix = _PREFIX
    if len(entries) > 1:
        room_number = next(
            (n for n, item in enumerate(entries, 1) if item.entry_id == entry.entry_id),
            len(entries) + 1,
        )
        prefix = f"{prefix}_room_{room_number}"
    return f"{platform}.{prefix}" + (f"_{key}" if key else "")
