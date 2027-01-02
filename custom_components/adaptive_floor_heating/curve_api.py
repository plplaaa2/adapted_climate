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


def _rises_from_buckets(buckets) -> list[float]:
    rises = []
    total = 0.0
    for index in range(len(buckets)):
        delta = buckets.get(index)
        if type(delta) not in (int, float) or not isfinite(delta):
            break
        total += delta
        rises.append(round(total, 3))
    return rises


# Display measured endpoints after restart gaps without summing across missing deltas.
# Related: curve_tracker.py restore_state/on_history, frontend/panel.js drawCommonHeating.
def _heating_rises(cycle):
    buckets = cycle.heating_buckets
    if not buckets:
        return []
    limit = min(max(buckets) + 1, 288)
    if cycle.off_at is not None:
        limit = min(limit, int((cycle.off_at - cycle.started_at) / 300))
    prefix = _rises_from_buckets(buckets)[:limit]
    history = getattr(getattr(cycle, "on_history", None), "samples", ())
    if len(prefix) == limit or not history:
        return prefix
    rises = prefix + [None] * (limit - len(prefix))
    position = 0
    held = None
    for index in range(len(prefix), limit):
        end = cycle.started_at + (index + 1) * 300
        while position < len(history) and history[position].timestamp < end:
            held = history[position]
            position += 1
        if (index in buckets and held is not None and held.timestamp >= end - 300
                and isfinite(held.temperature)):
            rises[index] = round(held.temperature - cycle.baseline, 3)
    return rises


# Keep gaps visible in display-only snapshots; control still requires contiguous buckets.
# Related: predictive_off_control.py _common_curve_evidence, frontend/panel.js.
def _active_heating_curve(runtime):
    cycle = getattr(getattr(runtime, "curve_tracker", None), "cycle", None)
    if (cycle is None or getattr(getattr(runtime, "actuator", None), "observed", None) is not True
            or cycle.invalid_reason or cycle.off_at is not None):
        return None
    return {"baseline": cycle.baseline, "rises": _heating_rises(cycle)}


def _last_heating_curve(runtime):
    cycle = getattr(getattr(runtime, "curve_tracker", None), "cycle", None)
    if cycle is None or cycle.off_at is None or cycle.invalid_reason:
        return None
    rises = _heating_rises(cycle)
    if not rises:
        return None
    return {"baseline": cycle.baseline, "rises": rises}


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
    # Keep live ON evidence separate from historical group means. Related: runtime.py, frontend/panel.js.
    curves["COOLING"]["outdoor"] = outdoor
    start = getattr(runtime, "start_prediction", None) or {}
    if start.get("cooling_source") == "outdoor" and start.get("outdoor_radius") is not None:
        curves["COOLING"]["selection"] = {key: start.get(key) for key in (
            "outdoor_temperature", "outdoor_radius", "minimum_samples")}
    # Publish detached ON-only evidence separately from historical reference; related: curve_storage.py.
    return {"status": "ready", "unit": "°C", "bucket_minutes": 5, "curves": curves,
            "active_heating": _active_heating_curve(runtime),
            "last_heating": _last_heating_curve(runtime),
            "common_on": [dict(point) for point in getattr(store, "common_on_curve", [])]}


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
        if msg.get("natural_cooling"):
            result = await store.read_natural_cooling(msg.get("limit",30), msg.get("offset",0), msg.get("snapshot"))
        elif msg.get("heating_holds"):
            result = await store.read_heating_holds(msg.get("limit", 30), msg.get("offset", 0), msg.get("snapshot"))
        else:
            options = {"heating_only": msg["heating_only"]} if "heating_only" in msg else {}
            result = await store.read_cycles(msg.get("limit", 30), msg.get("curve_type"), msg.get("accepted"),
                                             msg.get("offset", 0), msg.get("snapshot"), **options)
    except ValueError:
        connection.send_error(msg["id"], "invalid_format", "Invalid cycle query")
    except (sqlite3.Error, OSError):
        _LOGGER.warning("Cycle diagnostic read unavailable")
        connection.send_error(msg["id"], "unavailable", "Cycle storage unavailable")
    else:
        connection.send_result(msg["id"], result)


# Compare the learned cooling path with actual post-peak observations.
# Related: curve_tracker.py, curve_storage.py, frontend/panel.js.
async def get_cooling_chart(hass, connection, msg: dict) -> None:
    runtime = _read_runtime(hass, connection, msg)
    if runtime is None:
        return
    store = getattr(runtime, "curve_store", None)
    if not getattr(runtime, "started", False) or store is None:
        connection.send_result(msg["id"], {"status": "unavailable"})
        return
    tracker = getattr(runtime, "curve_tracker", None)
    cycle = getattr(tracker, "cycle", None)
    if cycle is None or getattr(cycle, "peak_at", None) is None:
        cycle = getattr(getattr(tracker, "_cooling_tail", None), "cycle", None)
    current = None
    if (cycle is not None and getattr(cycle, "peak_at", None) is not None
            and not getattr(cycle, "invalid_reason", None)
            and getattr(getattr(runtime, "actuator", None), "observed", None) is False):
        current = {"id": cycle.id, "peak_at": cycle.peak_at,
                   "values": _rises_from_buckets(cycle.cooling_buckets)}
    try:
        data = await store.read_cooling_chart(current["id"] if current else None)
    except (sqlite3.Error, OSError):
        connection.send_error(msg["id"], "unavailable", "Cooling history unavailable")
        return
    common = cooling_prediction(runtime, 0, 0, time.time())["trajectory"]
    connection.send_result(msg["id"], {"status": "ready", "common": common,
                                      "current": current, **data})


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


# Limit settings reads and writes to admins. Related: config_flow.py, frontend/panel.js.
async def handle_panel_options(hass, connection, msg):
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Administrator required")
        return
    from importlib import import_module

    flow = await hass.async_add_executor_job(import_module, f"{__package__}.config_flow")
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN:
        connection.send_error(msg["id"], "not_found", "Unknown heating entry")
        return
    result = flow.panel_options(hass, entry, msg.get("changes"), msg.get("previous"))
    connection.send_result(msg["id"], result)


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
        vol.Optional("heating_only"): bool,
        vol.Optional("heating_holds"): bool,
        vol.Optional("natural_cooling"): bool,
    })(websocket_api.async_response(get_curve_cycles))
    websocket_api.async_register_command(hass, cycle_handler)
    cooling_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/cooling_chart",
        vol.Required("entity_id"): cv.entity_id,
    })(websocket_api.async_response(get_cooling_chart))
    websocket_api.async_register_command(hass, cooling_handler)
    operation_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/operation_history",
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("start"): vol.Coerce(float),
        vol.Required("end"): vol.Coerce(float),
    })(websocket_api.async_response(get_operation_history))
    websocket_api.async_register_command(hass, operation_handler)
    options_handler = websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/panel_options",
        vol.Required("entry_id"): str,
        vol.Optional("changes"): dict,
        vol.Optional("previous"): dict,
    })(websocket_api.async_response(handle_panel_options))
    websocket_api.async_register_command(hass, options_handler)
    data["curve_api_registered"] = True
