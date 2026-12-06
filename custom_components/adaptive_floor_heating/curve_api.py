"""Expose committed curve buckets and manual recovery; related: panel.py, curve_memory.py, runtime.py."""

import time
import logging
import sqlite3
from math import isfinite

from .const import DOMAIN
from .curve_learning import CURVE_TYPES
from .curve_memory import blended

_LOGGER = logging.getLogger(__name__)


def cooling_prediction(runtime, peak_at: float, temperature: float, confirmed_at: float) -> dict:
    """Freeze contiguous learned Cooling at measured Peak confirmation; related: runtime.py, storage.py."""
    result = {"model": "cooling", "peak_at": peak_at, "temperature": temperature,
              "generated_at": confirmed_at, "trajectory": [[0.0, 0.0]],
              "status": "insufficient_data"}
    store = runtime.curve_store
    if store is None or getattr(runtime, "_curve_storage_failed", False):
        return result
    memory = store.model.memory["COOLING"]
    delta = 0.0
    # Each stored delta covers exactly five minutes. Stop at the first evidence gap.
    for index in range(300):
        row = blended(memory.current.get(index), memory.long_term.get(index), confirmed_at)
        if row is None and index not in memory.current and index not in memory.long_term:
            legacy = store.model.buckets["COOLING"].get(index)
            row = legacy if legacy is not None and legacy[1] >= 3 else None
        if row is None or not isfinite(row[0]):
            break
        delta += row[0]
        result["trajectory"].append([(index + 1) * 5, delta])
    if len(result["trajectory"]) > 1:
        result["status"] = "ready"
    return result


def heating_curve_preview(runtime, now: float | None = None) -> dict | None:
    """Anchor committed learned deltas without mutating predictors; related: climate.py, panel.js."""
    store = getattr(runtime, "curve_store", None)
    cycle = getattr(getattr(runtime, "curve_tracker", None), "cycle", None)
    temperature = runtime.controller.temperature
    if (not runtime.started or store is None or runtime.actuator.observed is not True
            or cycle is None or cycle.off_at is not None or cycle.invalid_reason
            or cycle.curve_type not in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING")
            or temperature is None or not isfinite(temperature)):
        return None
    now = time.time() if now is None else now
    elapsed = (now - cycle.started_at) / 60
    if not 0 <= elapsed < 1440:
        return None
    position, delta = elapsed, 0.0
    points = [[0.0, 0.0]]
    curve_weights = []
    confidences = []
    sources = set()
    for index in range(int(elapsed / 5), 288):
        kind = cycle.curve_type
        memory = store.model.memory[kind]
        row = blended(memory.current.get(index), memory.long_term.get(index), now)
        if row is None and kind == "PREDICTIVE_WARM_HEATING":
            kind = "WARM_HEATING"
            memory = store.model.memory[kind]
            row = blended(memory.current.get(index), memory.long_term.get(index), now)
        if row is None or not isfinite(row[0]):
            break
        end = (index + 1) * 5
        delta += row[0] * (end - position) / 5
        points.append([end - elapsed, delta])
        position = end
        # Report only bins that contributed to this preview; related: panel.js.
        curve_weights.append({"index": index, "curve_type": kind, "current_weight": row[3]})
        confidences.append(row[1])
        sources.add(kind)
    if len(points) < 2:
        return None
    return {"model": "curve", "generated_at": now, "temperature": temperature,
            "predicted_peak": temperature + max(point[1] for point in points),
            "trajectory": points, "confidence": min(confidences), "curve_weights": curve_weights,
            "accepted_cycles": sum(store.model.accepted.get(kind, 0) for kind in sources),
            "curve_type": cycle.curve_type, "elapsed_minutes": elapsed}


def curve_snapshot(runtime, now: float | None = None) -> dict:
    """Copy in-memory learned deltas without predictions, SQLite access or updates."""
    store = getattr(runtime, "curve_store", None)
    if not getattr(runtime, "started", False) or store is None:
        return {"status": "unavailable", "curves": {}}
    now = time.time() if now is None else now
    curves = {}
    for kind in CURVE_TYPES:
        memory = store.model.memory[kind]
        diagnostics = memory.diagnostics(now)
        layers = {}
        for layer in ("current", "long_term"):
            layers[layer] = [
                {"index": index, "minutes": (index + 1) * 5, "delta": bucket.mean,
                 "samples": bucket.samples, "promotions": bucket.promotions,
                 "confidence": bucket.confidence(now, long_term=layer == "long_term"),
                 "updated_at": bucket.updated_at}
                for index, bucket in sorted(getattr(memory, layer).items())
            ]
        # Export diagnostic evidence separately from prediction accuracy; related: curve_memory.py, panel.js.
        curves[kind] = {**layers,
                        "promotion": memory.promotion_diagnostics(now),
                        "current_confidence": diagnostics["current_confidence"],
                        "long_term_confidence": diagnostics["long_term_confidence"],
                        "accepted": store.model.accepted.get(kind, 0),
                        "rejected": store.model.rejected.get(kind, 0)}
        if kind == "SUNRISE_HEATING":
            residual, count = store.model.residual.get(kind, (None, 0))
            curves[kind]["residual_samples"] = count
            curves[kind]["residual_mean"] = residual
    # Expose each layer's support for the conditional ON curve; related: curve_learning.py, panel.js.
    outdoor = []
    for (group, index), (delta, samples) in sorted(store.model.outdoor_cooling.items()):
        memory = store.model.outdoor_cooling_memory.get(group)
        estimate = memory.conditioned_estimate(index, now) if memory is not None else None
        layer = "legacy"
        support = {}
        if estimate is not None:
            delta, _, layer, _ = estimate
            buckets = memory.long_term if layer == "long_term" else memory.current
            samples = buckets[index].samples
            if layer in ("current", "blended"):
                support["current_samples"] = memory.current[index].samples
            if layer in ("long_term", "blended"):
                support["long_term_samples"] = memory.long_term[index].samples
        outdoor.append({"group": group, "index": index, "delta": delta, "samples": samples, "layer": layer, **support})
    curves["COOLING"]["outdoor"] = outdoor
    return {"status": "ready", "unit": "°C", "bucket_minutes": 5, "curves": curves}


def _read_runtime(hass, connection, msg: dict):
    """Check entity read permission and registry ownership before returning its runtime."""
    from homeassistant.auth.permissions.const import POLICY_READ
    from homeassistant.helpers import entity_registry as er

    entity_id = msg["entity_id"]
    if not connection.user.is_admin and not connection.user.permissions.check_entity(entity_id, POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Entity read permission required")
        return
    registered = er.async_get(hass).async_get(entity_id)
    if (registered is None or registered.platform != DOMAIN or registered.domain != "climate"
            or registered.disabled_by is not None or registered.hidden_by is not None):
        connection.send_error(msg["id"], "not_found", "Heating Climate not found")
        return
    entry = hass.config_entries.async_get_entry(registered.config_entry_id)
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        connection.send_result(msg["id"], {"status": "unavailable", "curves": {}, "cycles": []})
    return runtime


def get_curve_memory(hass, connection, msg: dict) -> None:
    """Return committed bucket memory after shared ownership checks; related: panel.js."""
    runtime = _read_runtime(hass, connection, msg)
    if runtime is None:
        return
    connection.send_result(msg["id"], curve_snapshot(runtime))


async def get_curve_cycles(hass, connection, msg: dict) -> None:
    """Read recent accepted/rejected evidence without running learning or control; related: curve_storage.py."""
    runtime = _read_runtime(hass, connection, msg)
    if runtime is None:
        return
    store = getattr(runtime, "curve_store", None)
    if not getattr(runtime, "started", False) or store is None:
        connection.send_result(msg["id"], {"status": "unavailable", "cycles": []})
        return
    try:
        # Filter heating rounds in storage so Cooling cannot consume the five history slots; related: panel.js.
        if msg.get("heating_holds"):
            result = await store.read_heating_holds(msg.get("limit", 30), msg.get("offset", 0), msg.get("snapshot"))
        else:
            options = {"heating_only": msg["heating_only"]} if "heating_only" in msg else {}
            if "manual_excluded" in msg:
                options["manual_excluded"] = msg["manual_excluded"]
            result = await store.read_cycles(msg.get("limit", 30), msg.get("curve_type"), msg.get("accepted"),
                                             msg.get("offset", 0), msg.get("snapshot"), **options)
    except ValueError:
        connection.send_error(msg["id"], "invalid_format", "Invalid cycle query")
    except (sqlite3.Error, OSError):
        _LOGGER.warning("Cycle diagnostic read unavailable")
        connection.send_error(msg["id"], "unavailable", "Cycle storage unavailable")
    else:
        connection.send_result(msg["id"], result)


# Read timestamped per-entry evidence with the same entity permissions as curves.
# Related: curve_storage.py and frontend/panel.js.
async def get_operation_history(hass, connection, msg: dict) -> None:
    runtime = _read_runtime(hass, connection, msg)
    if runtime is None:
        return
    start, end = msg["start"], msg["end"]
    if not (0 <= start < end and end - start <= 86400):
        connection.send_error(msg["id"], "invalid_format", "Invalid operation history period")
        return
    store = runtime.curve_store
    if not runtime.started or store is None:
        connection.send_result(msg["id"], {"status": "unavailable", "events": []})
        return
    try:
        events = await store.read_operation_history(start, end)
    except (sqlite3.Error, OSError):
        connection.send_error(msg["id"], "unavailable", "Operation history unavailable")
    else:
        connection.send_result(msg["id"], {"status": "ready", "events": events})


# Restrict learning writes to administrators and resolve the selected Climate; related: runtime.py, panel.js.
async def migrate_learning(hass, connection, msg: dict) -> None:
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Administrator permission required")
        return
    runtime = _read_runtime(hass, connection, msg)
    if runtime is not None:
        connection.send_result(msg["id"], await runtime.async_migrate_learning())


async def set_curve_exclusion(hass, connection, msg: dict) -> None:
    """Permanently exclude one cycle for the selected Climate."""
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Administrator permission required")
        return
    if msg["excluded"] is not True:
        connection.send_error(msg["id"], "invalid_format", "Excluded cycles cannot be restored")
        return
    runtime = _read_runtime(hass, connection, msg)
    if runtime is None:
        return
    store = getattr(runtime, "curve_store", None)
    if not getattr(runtime, "started", False) or store is None:
        connection.send_error(msg["id"], "unavailable", "Cycle storage unavailable")
        return
    try:
        changed = await runtime.async_set_curve_exclusion(msg["cycle_id"], msg["curve_type"], msg["excluded"])
    except (sqlite3.Error, OSError, ValueError):
        _LOGGER.exception("Could not update manual cycle exclusion")
        connection.send_error(msg["id"], "unavailable", "Could not update cycle learning")
    else:
        if changed:
            connection.send_result(msg["id"], {"status": "ready"})
        else:
            connection.send_error(msg["id"], "not_found", "Editable cycle not found")


def register_curve_api(hass) -> None:
    """Register an authenticated HA WebSocket command once; related: panel.py."""
    import voluptuous as vol
    from homeassistant.components import websocket_api
    from homeassistant.core import callback
    from homeassistant.helpers import config_validation as cv

    data = hass.data.setdefault(DOMAIN, {})
    if data.get("curve_api_registered"):
        return
    handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/curve_memory",
        vol.Required("entity_id"): cv.entity_id,
    })(callback(get_curve_memory))
    websocket_api.async_register_command(hass, handler)
    cycle_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/curve_cycles",
        vol.Required("entity_id"): cv.entity_id,
        vol.Optional("limit", default=30): vol.All(int, vol.Range(min=1, max=100)),
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
        vol.Optional("snapshot"): vol.All(int, vol.Range(min=0)),
        vol.Optional("curve_type"): vol.In(CURVE_TYPES),
        vol.Optional("accepted"): bool,
        vol.Optional("manual_excluded"): bool,
        vol.Optional("heating_only"): bool,
        vol.Optional("heating_holds"): bool,
    })(websocket_api.async_response(get_curve_cycles))
    websocket_api.async_register_command(hass, cycle_handler)
    operation_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/operation_history",
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("start"): vol.Coerce(float),
        vol.Required("end"): vol.Coerce(float),
    })(websocket_api.async_response(get_operation_history))
    websocket_api.async_register_command(hass, operation_handler)
    migration_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/migrate_learning",
        vol.Required("entity_id"): cv.entity_id,
    })(websocket_api.async_response(migrate_learning))
    websocket_api.async_register_command(hass, migration_handler)
    exclusion_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/set_curve_exclusion",
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("cycle_id"): vol.All(str, vol.Length(min=1, max=255)),
        vol.Required("curve_type"): vol.In(CURVE_TYPES),
        vol.Required("excluded"): bool,
    })(websocket_api.async_response(set_curve_exclusion))
    websocket_api.async_register_command(hass, exclusion_handler)
    data["curve_api_registered"] = True
