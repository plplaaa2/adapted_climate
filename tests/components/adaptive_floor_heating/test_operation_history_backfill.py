"""Verify history backfill semantics; related: operation_history_backfill.py, runtime.py."""

from datetime import UTC, datetime
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.adaptive_floor_heating.curve_storage import (
    FORECAST_HISTORY_BACKFILL, HEATER_HISTORY_BACKFILL,
)
from custom_components.adaptive_floor_heating.operation_history_backfill import (
    backfill_forecast_history, backfill_heater_history,
)


class OperationHistoryBackfillTests(unittest.IsolatedAsyncioTestCase):
    async def test_forecasts_are_saved_once_even_without_both_values(self):
        store = SimpleNamespace(operation_backfilled=AsyncMock(return_value=False),
                                save_operation_history=AsyncMock())
        forecast = {"off_at": 15, "peak": 21}
        await backfill_forecast_history(store, forecast, {"generated_at": None})
        store.save_operation_history.assert_awaited_once_with(
            [("off_prediction", 15, forecast)], migration=FORECAST_HISTORY_BACKFILL,
        )
        store.operation_backfilled.return_value = True
        await backfill_forecast_history(store, forecast, None)
        self.assertEqual(store.save_operation_history.await_count, 1)

    async def test_heaters_require_unanimity_and_keep_unknown_intervals(self):
        def row(stamp, state):
            return SimpleNamespace(last_updated=datetime.fromtimestamp(stamp, UTC), state=state)

        rows = {
            "switch.a": [row(10, True), row(30, False)],
            "switch.b": [row(20, True), row(40, False), row(50, None), row(60, True)],
        }
        history = SimpleNamespace(get_significant_states=Mock(return_value=rows))
        recorder = SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=lambda job: job()))
        module = ModuleType("homeassistant.components.recorder")
        module.get_instance = Mock(return_value=recorder)
        module.history = history
        store = SimpleNamespace(operation_backfilled=AsyncMock(return_value=False),
                                save_operation_history=AsyncMock())
        with patch.dict(sys.modules, {"homeassistant.components.recorder": module}):
            await backfill_heater_history(object(), ["switch.a", "switch.b"],
                                          lambda state: state.state, store, 60)
        store.save_operation_history.assert_awaited_once_with(
            [("heater", 20, {"on": True}), ("heater", 30, {"on": None}),
             ("heater", 40, {"on": False}), ("heater", 50, {"on": None})],
            migration=HEATER_HISTORY_BACKFILL,
        )
        self.assertEqual(history.get_significant_states.call_args.kwargs["significant_changes_only"], False)

    async def test_unavailable_recorder_does_not_mark_backfill_complete(self):
        module = ModuleType("homeassistant.components.recorder")
        module.get_instance = Mock(side_effect=RuntimeError("unavailable"))
        module.history = SimpleNamespace()
        store = SimpleNamespace(operation_backfilled=AsyncMock(return_value=False),
                                save_operation_history=AsyncMock())
        with patch.dict(sys.modules, {"homeassistant.components.recorder": module}):
            await backfill_heater_history(object(), ["switch.a"], lambda state: state, store, 60)
        store.save_operation_history.assert_not_awaited()
