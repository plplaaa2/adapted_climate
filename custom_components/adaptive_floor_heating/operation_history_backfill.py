"""Backfill operation history; related: runtime.py, curve_storage.py, operation_history_storage.py."""

from datetime import UTC, datetime, timedelta
from functools import partial

from .curve_storage import CYCLE_RETENTION_DAYS, FORECAST_HISTORY_BACKFILL, HEATER_HISTORY_BACKFILL


# Migrate restored forecasts independently of Recorder availability. Related: curve_storage.py.
async def backfill_forecast_history(store, last_off, last_cooling):
    if await store.operation_backfilled(FORECAST_HISTORY_BACKFILL):
        return
    events = [
        (kind, value[key], value)
        for kind, value, key in (
            ("off_prediction", last_off, "off_at"),
            ("cooling_prediction", last_cooling, "generated_at"),
        )
        if value and value.get(key) is not None
    ]
    await store.save_operation_history(events, migration=FORECAST_HISTORY_BACKFILL)


# Preserve unanimous heater states and unknown gaps; related: runtime.py, operation_history_storage.py.
async def backfill_heater_history(hass, heaters, heater_state, store, until):
    if await store.operation_backfilled(HEATER_HISTORY_BACKFILL):
        return
    try:
        from homeassistant.components.recorder import get_instance, history
        recorder = get_instance(hass)
    except (ImportError, KeyError, RuntimeError):
        return
    end = datetime.fromtimestamp(until, UTC)
    rows = await recorder.async_add_executor_job(partial(
        history.get_significant_states, hass, end - timedelta(days=CYCLE_RETENTION_DAYS),
        end, list(heaters), include_start_time_state=True,
        significant_changes_only=False, minimal_response=False, no_attributes=False,
    ))
    edges = sorted(
        ((row.last_updated.timestamp(), entity_id, heater_state(row))
         for entity_id in heaters for row in rows.get(entity_id, ())
         if row.last_updated.timestamp() < until),
        key=lambda edge: edge[0],
    )
    members = dict.fromkeys(heaters)
    events = []
    previous = None
    for stamp, entity_id, value in edges:
        members[entity_id] = value
        aggregate = next(iter(members.values()))
        if any(member is not aggregate for member in members.values()):
            aggregate = None
        if aggregate is not previous:
            events.append(("heater", stamp, {"on": aggregate}))
            previous = aggregate
    await store.save_operation_history(events, migration=HEATER_HISTORY_BACKFILL)
