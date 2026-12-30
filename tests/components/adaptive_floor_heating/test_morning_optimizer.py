"""V19 shadow isolation tests. Related: morning_optimizer.py, curve_storage.py, runtime.py."""
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from custom_components.adaptive_floor_heating.curve_storage import CurveStore
from dataclasses import replace
from custom_components.adaptive_floor_heating import morning_optimizer as mo


class OptimizerTests(unittest.TestCase):
    def setUp(self):
        self.q = mo.Review(100, 22.6, 23., 22.5, -9., 57., 360., 25., 23.68, {57.: 22.7})

    def test_december_27(self):
        choices = [dict(extra=i/10, minutes=57.233+i*4.28479, low=23., margin=.23,
                        risk=(5-i)/14, reason="peak_cap" if i == 5 else "ok")
                   for i in (0, 2, 3, 4, 5)]
        self.assertEqual(mo.select(self.q, choices, 51.28)["extra"], .4)
        self.assertEqual(mo.select(self.q, choices, 41.28)["extra"], 0)

    def test_prior_only(self):
        holds = [dict(cycle_id=i, target_temperature=23, preset="home", start_reason="PREDICTIVE_START",
                      off_at=90, outdoor_start=-9, boiler_on_seconds=3000) for i in range(3)]
        warm = {i: dict(accepted=True, off_reason="PREDICTIVE_STOP", start_temperature=22.6,
                        ended_at=99) for i in range(3)}
        self.assertEqual(mo.restart_minutes(self.q, holds, warm), 50)
        warm[1]["ended_at"] = 100
        self.assertIsNone(mo.restart_minutes(self.q, holds, warm))

    def test_unknown_is_not_success(self):
        for q in [self.q, replace(self.q, outdoor=float('nan')), replace(self.q, horizon=50)]:
            result = mo.compare(q, ([], [], []), stopping=True)
            self.assertFalse(result["applied"])
            self.assertEqual(result["action"], "abstain")

    def test_cutoff_and_filter(self):
        self.assertEqual(mo.outliers([0]*10+[1], .2), {10})
        self.assertEqual(mo.frozen([dict(kind="cooling_prediction", at=100)], 100), {})


# Use only a temporary database. Related: curve_storage.py, operation_history_storage.py.
class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    # Verify the dispatch boundary without calling HA services. Related: runtime.py, test_runtime.py.
    async def test_live_workday(self):
        import asyncio
        import time
        from unittest.mock import patch
        from tests.components.adaptive_floor_heating.test_runtime import RuntimeTests
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_types import CurveCycle

        RuntimeTests.setUpClass()
        self.addCleanup(RuntimeTests.tearDownClass)
        fixture = RuntimeTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        r = fixture.runtime
        await r.async_start()
        now, wall = fixture.hass.loop.time(), time.time()
        r.controller.mode = "auto"
        r.controller.settings = replace(r.controller.settings, minimum_on_time=1200)
        r.controller.target, r.controller.temperature = 23., 22.8
        r.automatic_saving = r.actuator.observed = True
        r._runtime_off_started_at = r.actuator.changed_at = now-1800
        r._maximum_on_deadline = now+1800
        r.curve_store = self.store
        cycle = r.curve_tracker.cycle = CurveCycle("active", wall-1800, "THRESHOLD_START", "BALANCED",
                                                  "WARM_HEATING", 22.5, 22.8, wall, wall+300,
                                                  outdoor_temperature=-9.)
        r.morning_plan = dict(kind="workday", status="ready", deadline=wall+7200)
        r.runtime_off_plan = dict(planned_minutes=30, off_learning_source="global",
                                  runtime_shutdown_limits={"prediction_source": "regular_runtime"})
        r._runtime_off_planned_at = now
        run, stop = Decision(True, "HEATING"), Decision(False, "PREDICTIVE_OFF")

        def predict(*args):
            r.off_prediction = {"predicted_peak": 23.5}
            r.hybrid_control_support = {"early_minimum_minutes": 25}
            return stop

        predict()
        identity = r._v19_review(stop, now, wall, cycle)[3]
        r._v19_ready = identity, self.store.morning_holds, object()
        apply = lambda: r._apply_v19(run, stop, now, wall, cycle)[0]
        with patch.object(mo, "compare", return_value=dict(action="extend", extra=.4, minutes=40)) as compare:
            self.assertEqual(apply(), stop)  # inherited ON
            r._v19_boot = wall-1900
            r.morning_plan["kind"] = "holiday"
            self.assertEqual(apply(), stop)
            r.morning_plan["kind"] = "workday"
            r._sensor_misses[r.sensor] = 1
            self.assertEqual(apply(), stop)
            r._sensor_misses.clear()
            self.assertFalse(compare.called)
            r._maximum_on_deadline = now+60
            self.assertEqual(apply(), stop)
            r._maximum_on_deadline = now+1800
            compare.return_value = dict(action="shorten")
            self.assertEqual(r._apply_v19(run, run, now, wall, cycle)[0], stop)
            compare.return_value = dict(action="extend", extra=.4, minutes=40)
            with patch.object(r, "_morning_plan", return_value=r.morning_plan), \
                 patch.object(r, "_safe_model_prediction", side_effect=predict), \
                 patch.object(r.controller, "decide", return_value=run), \
                 patch.object(r.actuator, "request") as request:
                r.evaluate()
                self.assertTrue(request.call_args.args[0])
                until = r.decision.deadline
                self.assertAlmostEqual(until, now+600)
                self.assertEqual(apply().deadline, until)
                self.assertEqual(r._apply_v19(run, stop, until, wall+600, cycle)[0], stop)
                self.assertEqual(apply(), stop)
                r.evaluate()
                self.assertFalse(request.call_args.args[0])
                await asyncio.gather(*tuple(r._curve_tasks))
        events = await self.store.read_operation_history(wall-1, wall+60)
        self.assertTrue(any(e["kind"] == "morning_v19" and e["data"]["applied"] for e in events))

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = SimpleNamespace(path=Path(folder.name).joinpath)
        self.store = CurveStore(SimpleNamespace(config=config), "shadow")
        await self.store.open()

    async def test_as_of_and_cache(self):
        event = dict(generated_at=100, status="ready", trajectory=[[0, 0], [5, -.1]])
        await self.store.save_operation_history([("cooling_prediction", 100, event)])
        self.assertEqual(await self.store.v19_snapshot(100), ([], [], []))
        snapshot = await self.store.v19_snapshot(101)
        self.assertEqual(mo.frozen(snapshot[2], 101), {0: -.1})
        self.assertIs(await self.store.v19_snapshot(101), snapshot)
        self.store.morning_holds = []
        self.assertIsNot(await self.store.v19_snapshot(101), snapshot)

    # Exercise the same dispatch boundary as the active runtime, with fake HA and real SQLite.
    # Related: test_runtime.py, runtime.py, operation_history_storage.py.
    async def test_shadow_after_dispatch(self):
        import asyncio
        import time
        from unittest.mock import patch
        from tests.components.adaptive_floor_heating.test_runtime import RuntimeTests
        from custom_components.adaptive_floor_heating.controller import Decision
        from custom_components.adaptive_floor_heating.curve_types import CurveCycle

        RuntimeTests.setUpClass()
        self.addCleanup(RuntimeTests.tearDownClass)
        fixture = RuntimeTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        r = fixture.runtime
        await r.async_start()
        now, wall = fixture.hass.loop.time(), time.time()
        r.controller.mode = "auto"
        r.controller.target, r.controller.temperature = 23., 22.8
        r.automatic_saving = True
        r.actuator.observed = True
        r.actuator.changed_at = now-1800
        r.curve_store = self.store
        r.curve_tracker.cycle = CurveCycle("active", wall-1800, "THRESHOLD_START", "BALANCED",
                                          "WARM_HEATING", 22.5, 22.8, wall, wall+300,
                                          outdoor_temperature=-9.)
        plan = dict(kind="workday", status="ready", deadline=wall+7200)
        with patch.object(r, "_morning_plan", return_value=plan), \
             patch.object(r, "_morning_supported", return_value=False), \
             patch.object(r.controller, "decide", return_value=Decision(True, "HEATING")), \
             patch.object(r.actuator, "request") as request, \
             patch.object(mo, "compare", return_value=dict(action="shorten", extra=0.)) as compare:
            r.evaluate()
            r.evaluate()
            await asyncio.gather(*tuple(r._curve_tasks))
            self.assertEqual(compare.call_count, 1)
            self.assertTrue(r.decision.heating)
            self.assertTrue(all(call.args[0] for call in request.call_args_list))
            self.assertEqual(request.call_count, 2)
            self.assertIsNone(r.runtime_off_plan)
        records = await self.store.read_operation_history(wall-1, wall+60)
        saved = [e["data"] for e in records if e["kind"] == "morning_v19"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["action"], "shorten")
        self.assertTrue(saved[0]["heating"])
        self.assertFalse(saved[0]["applied"])
        with patch.object(mo, "compare", side_effect=ValueError):
            r._record_v19(Decision(False, "PREDICTIVE_OFF"), now+1, wall+1, r.curve_tracker.cycle)
            await asyncio.gather(*tuple(r._curve_tasks))
        records = await self.store.read_operation_history(wall-1, wall+60)
        saved = [e["data"] for e in records if e["kind"] == "morning_v19"]
        self.assertEqual(saved[-1]["reason"], "comparison_error")
        self.assertTrue(r.decision.heating)
