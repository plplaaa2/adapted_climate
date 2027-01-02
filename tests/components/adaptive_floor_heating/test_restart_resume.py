"""Restart and reload resilience tests; related: runtime.py, storage.py, curve_learning.py, curve_storage.py."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import importlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.adaptive_floor_heating.const import (
    DOMAIN,
    MAX_PERSISTED_TIMER_FUTURE,
    OVERHEAT_TEMPERATURE,
    STARTUP_RETRY_INTERVAL,
    STARTUP_SETTLE_SECONDS,
)
from custom_components.adaptive_floor_heating.controller import Settings
from custom_components.adaptive_floor_heating.curve_learning import BUCKET_SECONDS, CurveCycle, CurveTracker
from custom_components.adaptive_floor_heating.curve_storage import CurveStore
from custom_components.adaptive_floor_heating.diagnostics import diagnostic_snapshot, heating_diagnostic_status
from custom_components.adaptive_floor_heating.runtime import HeatingRuntime, PredictiveStop
from custom_components.adaptive_floor_heating.storage import decode_state

from tests.components.adaptive_floor_heating.test_runtime import FakeBus, boundary_modules


class RestartResumeTests(unittest.IsolatedAsyncioTestCase):
    # Keep absolute grants across monotonic-clock changes and unresolved entity restoration.
    # Related: runtime.py _restore_operating_state/_morning_limit_snapshot and storage.py.
    def test_morning_grant_round_trip_never_adds_time(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        wall, now = time.time(), self.hass.loop.time()
        grant = dict(cycle_id="grant-cycle", started_at=wall-1800, target=23., lower=22.5,
                     upper=23.7, departure_at=wall+7200, until=wall+118)
        state = dict(actuator_observed=True, actuator_changed_at=wall-1800, confirmed_on_since=wall-1800,
                     maximum_on_deadline=wall+1800, held_on=True, morning_limit=grant)
        primary = dict(model="hybrid", source="residual_preview", predicted_peak=23.4, generated_at=wall-10)
        auxiliary = dict(model="runtime", source="prediction", predicted_peak=24.8, generated_at=wall-10)
        state.update(runtime_off_started_at=wall-1800, runtime_off_planned_at=wall+600,
                     runtime_off_plan=dict(model="runtime", planned_minutes=40, planned_off_at=wall+600,
                         off_learning_source="global", stop_forecast=dict(model="curve", off_model="runtime",
                             predicted_peak=24.8, generated_at=wall-10,
                             primary_forecast=primary, runtime_forecast=auxiliary)))
        deadline = grant["until"]
        for restart in range(4):
            mono, epoch = now+10000*restart, wall+10*restart
            r = self.make_runtime()
            r.controller.mode, r.controller.target = "auto", 23.
            r.actuator.observed = True
            r._wall_clock_offset = epoch-mono
            with patch("time.time", return_value=epoch), patch.object(self.hass.loop, "time", return_value=mono):
                decoded = decode_state(dict(schema_version=1, mode="auto", target=23., preset="home",
                                            faults=[], operating_state=state))["operating_state"]
                r._restore_operating_state(decoded, mono, epoch, True, reset_off_wait=False)
                self.assertEqual(r.off_prediction["primary_forecast"], primary)
                self.assertEqual(r.off_prediction["runtime_forecast"], auxiliary)
                self.assertAlmostEqual(r._morning_limit[1]-mono, deadline-epoch, places=5)
                decision = r._apply_morning_limit(Decision(True, "HEATING", mono+900), mono, None)
                self.assertEqual(decision.deadline, r._morning_limit[1])
                self.assertFalse(r._apply_morning_limit(Decision(True, "HEATING"), r._morning_limit[1], None).heating)
                saved = r.snapshot()["operating_state"]
                self.assertLessEqual(saved["morning_limit"]["until"], deadline)
                self.assertGreater(saved["morning_limit"]["until"], deadline-.2)
                deadline = saved["morning_limit"]["until"]
                state = saved
        waiting = self.make_runtime()
        waiting.controller.mode, waiting.controller.target = "auto", 23.
        waiting._restore_operating_state(state, now, wall, None, reset_off_wait=False)
        self.assertEqual(waiting.snapshot()["operating_state"], state)

    # Corrupt optional grants must not drop a valid reservation, safety timer or AUTO intent.
    # Related: storage.py _decode_morning_limit and runtime.py ON-edge binding.
    def test_morning_grant_corruption_and_other_run_are_isolated(self):
        from custom_components.adaptive_floor_heating.controller import Decision
        wall, now = time.time(), self.hass.loop.time()
        grant = dict(cycle_id="old", started_at=wall-1800, target=23., lower=22.5,
                     upper=23.7, departure_at=wall+7200, until=wall+118)
        for bad in (True, float("nan"), float("inf"), 10**400, -1, "bad"):
            state = decode_state(dict(schema_version=1, mode="auto", target=23, preset="home", faults=[],
                operating_state=dict(morning_limit={**grant, "until": bad}, maximum_on_deadline=wall+1800)))
            self.assertEqual(state["mode"], "auto")
            self.assertIsNone(state["operating_state"]["morning_limit"])
            self.assertEqual(state["operating_state"]["maximum_on_deadline"], wall+1800)
        r = self.make_runtime()
        r.controller.mode, r.controller.target, r.actuator.observed = "auto", 23., True
        r.actuator.changed_at = now
        r._morning_limit = ("old", now-1800, 23., 22.5, 23.7, wall+7200), now-1
        cycle = SimpleNamespace(id="new", off_at=None)
        decision = Decision(True, "HEATING")
        self.assertEqual(r._apply_morning_limit(decision, now, cycle), decision)
        self.assertIsNone(r._morning_limit)
        # Learning may replace a gap-damaged tracker cycle while the physical ON edge is unchanged.
        r.actuator.changed_at = now-1800
        r._morning_limit = ("old", now-1800, 23., 22.5, 23.7, wall+7200), now-1
        self.assertFalse(r._apply_morning_limit(decision, now, cycle).heating)

    # Exercise actual shutdown/startup, display restoration and deadline-driven OFF without fresh forecasts.
    # Related: runtime.py evaluate/startup branches, storage.py and actuator.py dispatch.
    async def test_restart_restores_grant_and_both_forecasts_until_original_deadline(self):
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = dict(
            schema_version=1, mode="auto", target=23., preset="home", faults=[])
        self.write("sensor.room", "18.0", sample=False)
        r = self.make_runtime()
        await r.async_start()
        await self.settle()
        now, wall = self.hass.loop.time(), time.time()
        r.actuator.changed_at = r._confirmed_on_since = now-1800
        cycle = r.curve_tracker.cycle
        cycle.started_at = wall-1800
        r._maximum_on_deadline = now+1800
        r._runtime_off_started_at, r._runtime_off_planned_at = now-1800, now-1
        primary = dict(model="hybrid", source="residual_preview", predicted_peak=23.4, generated_at=wall-10)
        auxiliary = dict(model="runtime", source="prediction", predicted_peak=24.8, generated_at=wall-10)
        forecast = dict(model="curve", off_model="runtime", predicted_peak=24.8, generated_at=wall-10,
                        primary_forecast=primary, runtime_forecast=auxiliary)
        r.off_prediction = forecast
        r.runtime_off_plan = dict(model="runtime", planned_minutes=30, planned_off_at=wall-1,
                                 off_learning_source="global", stop_forecast=forecast)
        r._morning_limit = (cycle.id, r.actuator.changed_at, 23., 22.5, 23.7, wall+7200), now+118
        await r._shutdown(None)
        original = self.hass.saved["adaptive_floor_heating.room2.runtime"]["operating_state"]["morning_limit"]["until"]
        resumed = self.make_runtime()
        await resumed.async_start()
        await self.settle()
        self.assertTrue(resumed.actuator.observed)
        self.assertTrue(resumed.decision.heating)
        for key, expected in (("primary_forecast", primary), ("runtime_forecast", auxiliary)):
            self.assertEqual(resumed.off_prediction[key], expected)
        self.assertEqual(resumed.off_prediction["generated_at"], wall-10)
        cap = resumed._morning_limit[1]
        self.assertAlmostEqual(resumed._mono_to_wall(cap), original, places=1)
        # The HA-started wait must wake at the grant itself, rather than after another retry interval.
        resumed._ha_started = False
        with patch("time.time", return_value=original-.5), patch.object(self.hass.loop, "time", return_value=cap-.5):
            resumed.evaluate()
            self.assertLessEqual(resumed._timer.when(), cap+1e-6)
        with patch("time.time", return_value=original+.1), patch.object(self.hass.loop, "time", return_value=cap+.1):
            resumed.evaluate()
            self.assertEqual(resumed.decision.state, "PREDICTIVE_OFF")
        await self.settle()
        self.assertFalse(resumed.actuator.observed)
        self.assertIn(("switch", "turn_off", {"entity_id": "switch.heater"}), self.calls)
        self.assertEqual(resumed.last_off_prediction["primary_forecast"], primary)
        self.assertEqual(resumed.last_off_prediction["runtime_forecast"], auxiliary)

    # Accept legacy controls and bound optional schedule evidence without resetting valid intent.
    # Related: storage.py _valid_off_control and runtime.py frozen stop schedules.
    def test_frozen_stop_schedule_validation_preserves_thermostat_intent(self):
        from custom_components.adaptive_floor_heating.storage import _valid_off_control
        wall = time.time()
        control = dict(action="plan_off", reason="EXTENSION_LIMIT", comparable_cycles=0,
                       planned_minutes=40, forecast_available=False)
        self.assertTrue(_valid_off_control(control))
        schedule = dict(decision_at=wall, initial_off_at=wall-300, planned_off_at=wall)
        self.assertTrue(_valid_off_control({**control, **schedule}))
        invalid = [{key: value for key, value in schedule.items() if key != missing} for missing in schedule]
        invalid += [{**schedule, "planned_off_at": value} for value in
                    (True, float("nan"), float("inf"), 10**400, -1, wall-600)]
        for bad in invalid:
            with self.subTest(schedule=bad):
                self.assertFalse(_valid_off_control({**control, **bad}))
                saved = decode_state(dict(schema_version=1, mode="auto", target=23, preset="home", faults=[],
                    last_off_prediction=dict(off_at=wall, selected_model="curve", predictions={}, confidences={},
                                             off_control={**control, **bad})))
                self.assertEqual((saved["mode"], saved["target"]), ("auto", 23))
                self.assertIsNone(saved["last_off_prediction"])

    # Validate accumulated extensions before any common/dynamic arithmetic and isolate bad plans.
    # Related: storage.py _decode_runtime_off_plan, decode_state and RuntimeStore.load.
    async def test_invalid_dynamic_extension_total_preserves_intent_and_timers(self):
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan

        wall = time.time()
        dynamic = {"model": "runtime", "planned_minutes": 40, "original_planned_minutes": 35,
                   "extension_minutes": 5, "planned_off_at": wall+600, "off_learning_source": "global",
                   "dynamic_report": wall, "dynamic_bucket": 6, "dynamic_extension": 5}
        combined = {**dynamic, "common_report": wall, "common_bucket": 6, "common_gap": .2,
                    "common_extension": 3, "dynamic_extension": 2}
        invalid = (10**400, -(10**400), -1, float("nan"), float("inf"), float("-inf"),
                   True, False, "bad", [], {}, None)
        runtime = self.make_runtime()
        for plan in (dynamic, combined):
            base = {"schema_version": 1, "mode": "auto", "target": 24, "preset": "home", "faults": [],
                    "operating_state": {"actuator_observed": True, "actuator_changed_at": wall-1800,
                        "confirmed_on_since": wall-1800, "maximum_on_deadline": wall+1800,
                        "minimum_off_until": wall+60, "held_on": True,
                        "runtime_off_started_at": wall-1800, "runtime_off_planned_at": wall+600,
                        "runtime_off_plan": plan}}
            expected = decode_state(base)["operating_state"]
            self.assertIsNotNone(expected["runtime_off_plan"])
            for missing, bad in [(False, value) for value in invalid]+[(True, None)]:
                with self.subTest(combined="common_extension" in plan, missing=missing,
                                  value_type=type(bad).__name__):
                    saved = deepcopy(base)
                    broken = saved["operating_state"]["runtime_off_plan"]
                    if missing:
                        broken.pop("extension_minutes")
                    else:
                        broken["extension_minutes"] = bad
                    self.assertIsNone(_decode_runtime_off_plan(broken))
                    decoded = decode_state(saved)
                    self.hass.saved["adaptive_floor_heating.room2.runtime"] = saved
                    loaded = await runtime.store.load()
                    for restored in (decoded, loaded):
                        self.assertEqual((restored["mode"], restored["target"]), ("auto", 24))
                        self.assertEqual(restored["operating_state"], {**expected, "runtime_off_plan": None})

    # Preserve valid grant totals and legacy omissions while moving the validation gate earlier.
    # Related: storage.py _decode_runtime_off_plan and predictive_off_control.py grant budgets.
    def test_valid_dynamic_common_and_legacy_reservations_remain_compatible(self):
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.storage import _decode_runtime_off_plan

        wall = time.time()
        legacy = {"model": "runtime", "planned_minutes": 40, "planned_off_at": wall+600,
                  "off_learning_source": "global"}
        extended = {**legacy, "original_planned_minutes": 35, "extension_minutes": 5}
        common = {"common_report": wall, "common_bucket": 6, "common_gap": .2, "common_extension": 5}
        dynamic = {"dynamic_report": wall, "dynamic_bucket": 6, "dynamic_extension": 5}
        cases = (legacy, {**legacy, "extension_minutes": None},
                 {**legacy, "original_planned_minutes": 40, "extension_minutes": 0},
                 extended, {**extended, **common}, {**extended, **dynamic},
                 {**extended, **common, **dynamic, "common_extension": 3, "dynamic_extension": 2})
        for plan in cases:
            with self.subTest(fields=tuple(sorted(plan))):
                before = deepcopy(plan)
                restored = _decode_runtime_off_plan(plan)
                self.assertIsNotNone(restored)
                self.assertEqual(plan, before)
                expected = {**legacy, "planned_minutes": 40.0, "outdoor_temperature": None}
                if "original_planned_minutes" in plan:
                    expected.update(original_planned_minutes=float(plan["original_planned_minutes"]),
                                    extension_minutes=float(plan["extension_minutes"]), extension_check=None)
                    for key in (*common, *dynamic):
                        if key in plan:
                            expected[key] = plan[key]
                self.assertEqual(restored, expected)

    # A corrupt reservation must not reset AUTO or erase the active run's maximum-ON guard.
    # Related: storage.py RuntimeStore, runtime.py startup restore and actuator.py.
    async def test_corrupt_dynamic_plan_startup_preserves_maximum_runtime_protection(self):
        wall = time.time()
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 24, "preset": "home", "faults": [],
            "operating_state": {"actuator_observed": True, "actuator_changed_at": wall-600,
                "confirmed_on_since": wall-600, "maximum_on_deadline": wall+900, "held_on": True,
                "runtime_off_started_at": wall-600, "runtime_off_planned_at": wall+600,
                "runtime_off_plan": {"model": "runtime", "planned_minutes": 20,
                    "original_planned_minutes": 15, "extension_minutes": 10**400,
                    "planned_off_at": wall+600, "off_learning_source": "global",
                    "dynamic_report": wall, "dynamic_bucket": 3, "dynamic_extension": 5}},
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=600))
        await runtime.async_start()
        await self.settle()
        self.assertEqual((runtime.controller.mode, runtime.controller.target), ("auto", 24))
        self.assertIsNone(runtime.runtime_off_plan)
        self.assertTrue(runtime.actuator.observed)
        self.assertAlmostEqual(runtime._maximum_on_deadline-self.hass.loop.time(), 900, delta=5)
        self.assertAlmostEqual(self.hass.loop.time()-runtime._confirmed_on_since, 600, delta=5)
        with patch.object(self.hass.loop, "time", return_value=runtime._maximum_on_deadline+1):
            runtime.evaluate()
            self.assertEqual(runtime.decision.state, "MAXIMUM_RUNTIME_LIMIT")
        await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertEqual([(domain, action) for domain, action, _ in self.calls], [("switch", "turn_off")])

    # Isolate damaged prediction evidence from valid intent, safety timers and reservations.
    # Related: storage.py _finite_number/_decode_peak_comparison and peak_prediction.py.
    async def test_corrupt_prediction_diagnostics_preserve_intent_timers_and_plan(self):
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.peak_prediction import forecast, sample

        wall = time.time()
        peak = forecast([sample(22, 23, 23.5, minutes, 0, wall-(i+1)*86400)
                         for i, minutes in enumerate((20, 30, 40))],
                        start=22, temperature=23, minutes=30, outdoor=0, now=wall)
        off = {"off_at": wall-600, "selected_model": "curve", "predictions": {"curve": 23.5},
               "confidences": {"curve": .5}, "comparison_counts": {"curve": 3}, "off_model": "hybrid",
               "peak_forecast": peak, "residual_preview": peak, "advance_minutes": 3,
               "decision_target": 23.3, "heating_start_temperature": 22,
               "decision_forecast": {"cycle_id": "restore-review", "generated_at": wall-601, "forecast": peak},
               "diagnostic_forecast": {"predicted_peak": 23.5, "generated_at": wall-600, "target": 23.3,
                                       "source": "stop_decision"}}
        comparison = {"actual_peak": 23.4, "predictions": {"curve": 23.5}, "errors": {"curve": .1}}
        control = {"actuator_observed": True, "actuator_changed_at": wall-1800,
                   "confirmed_on_since": wall-1800, "maximum_on_deadline": wall+1800,
                   "minimum_off_until": wall+60, "held_on": True,
                   "runtime_off_started_at": wall-1800, "runtime_off_planned_at": wall+600,
                   "runtime_off_plan": {"model": "runtime", "planned_minutes": 40,
                                        "planned_off_at": wall+600, "off_learning_source": "global"}}
        base = {"schema_version": 1, "mode": "auto", "target": 24, "preset": "home", "faults": [],
                "last_off_prediction": off, "last_peak_comparison": comparison, "operating_state": control}
        paths = (("last_off_prediction", "predictions", "curve"),
                 ("last_off_prediction", "confidences", "curve"), ("last_off_prediction", "off_at"),
                 ("last_off_prediction", "advance_minutes"), ("last_off_prediction", "decision_target"),
                 ("last_off_prediction", "heating_start_temperature"),
                 ("last_off_prediction", "peak_forecast", "predicted_peak"),
                 ("last_off_prediction", "residual_preview", "temperature"),
                 ("last_off_prediction", "decision_forecast", "forecast", "temperature"),
                 ("last_off_prediction", "diagnostic_forecast", "predicted_peak"),
                 ("last_peak_comparison", "actual_peak"), ("last_peak_comparison", "predictions", "curve"),
                 ("last_peak_comparison", "errors", "curve"))
        runtime = self.make_runtime()
        expected = decode_state(base)["operating_state"]
        for path in paths:
            for bad in (10**400, -(10**400), float("nan"), float("inf"), True, "bad"):
                with self.subTest(path=path, value_type=type(bad).__name__):
                    saved = deepcopy(base)
                    item = saved
                    for key in path[:-1]:
                        item = item[key]
                    item[path[-1]] = bad
                    self.hass.saved["adaptive_floor_heating.room2.runtime"] = saved
                    restored = await runtime.store.load()
                    self.assertEqual((restored["mode"], restored["target"]), ("auto", 24))
                    self.assertEqual(restored["operating_state"], expected)
                    self.assertIsNone(restored[path[0]])
        saved = deepcopy(base)
        saved["last_peak_comparison"] = {"unexpected": "invalid"}
        self.assertIsNone(decode_state(saved)["last_peak_comparison"])
        for key, value in (("mode", "invalid"), ("target", True), ("target", 100)):
            with self.subTest(invalid_intent=key, value=value):
                saved = {**base, key: value}
                with self.assertRaises(ValueError):
                    decode_state(saved)

    # Verify startup consumes valid AUTO intent even when the last OFF forecast is corrupt.
    # Related: runtime.py async_start, storage.py RuntimeStore and actuator.py.
    async def test_startup_discards_corrupt_forecast_without_resetting_auto(self):
        wall = time.time()
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 24, "preset": "home", "faults": [],
            "last_off_prediction": {"off_at": wall-60, "selected_model": "curve",
                                    "predictions": {"curve": 10**400}, "confidences": {"curve": None}},
            "operating_state": {"actuator_observed": False, "actuator_changed_at": wall-60,
                                "minimum_off_until": wall+600},
        }
        runtime = self.make_runtime()
        await runtime.async_start()
        await self.settle()
        self.assertEqual((runtime.controller.mode, runtime.controller.target), ("auto", 24))
        self.assertIsNone(runtime.last_off_prediction)
        self.assertGreater(runtime._minimum_off_deadline(), self.hass.loop.time()+500)
        self.assertNotIn(("switch", "turn_on", "switch.heater"), self.calls)

    @classmethod
    def setUpClass(cls):
        cls.module_patch = patch.dict(sys.modules, boundary_modules())
        cls.module_patch.start()
        cls.integration = importlib.import_module("custom_components.adaptive_floor_heating")
        cls.climate = importlib.import_module("custom_components.adaptive_floor_heating.climate")
        cls.sensor = importlib.import_module("custom_components.adaptive_floor_heating.sensor")

    @classmethod
    def tearDownClass(cls):
        cls.module_patch.stop()

    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.states = {}
        self.calls = []
        self.entities = []
        self.sensor_entities = []
        self.report_time = datetime(2026, 12, 5, 16, 0, tzinfo=UTC)
        self.confirm_commands = True
        self.hass = SimpleNamespace(
            loop=asyncio.get_running_loop(),
            bus=FakeBus(),
            saved={},
            data={},
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(async_call=self.call),
            config=SimpleNamespace(
                path=lambda *parts: str(Path(self.tmpdir.name).joinpath(*parts)),
                units=SimpleNamespace(temperature_unit="°C"),
                time_zone="UTC",
            ),
            entity_registry={},
            async_create_task=lambda coro, *args, **kwargs: asyncio.ensure_future(coro),
        )
        self.hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=self.forward,
            async_unload_platforms=self.unload,
            async_entries=lambda domain: [self.entry],
        )
        self.entry = self.new_entry("room2")
        self.write("switch.heater", "off", sample=False)
        self.write(
            "sensor.room", "20.0",
            {"device_class": "temperature", "unit_of_measurement": "°C"},
            sample=False,
        )
        self.runtimes: list[HeatingRuntime] = []

    async def asyncTearDown(self):
        self.confirm_commands = True
        if self.entry.runtime_data is not None:
            self.runtimes.append(self.entry.runtime_data)
        seen = set()
        for runtime in self.runtimes:
            if id(runtime) in seen:
                continue
            seen.add(id(runtime))
            # Stop timer-driven evidence before draining SQLite writes on Windows. Related: runtime.py, extension_history.py.
            await runtime._close()
            if runtime._curve_tasks:
                await asyncio.gather(*tuple(runtime._curve_tasks), return_exceptions=True)
        self.tmpdir.cleanup()

    def new_entry(self, entry_id: str, *, options: dict | None = None, data: dict | None = None):
        return SimpleNamespace(
            entry_id=entry_id,
            title="Room 2",
            options=dict(options or {"minimum_on_time": 0, "minimum_off_time": 0}),
            data=dict(data or {
                "mode": "standalone",
                "heater": "switch.heater",
                "temperature_sensor": "sensor.room",
            }),
            runtime_data=None,
            async_on_unload=lambda fn: None,
            add_update_listener=lambda fn: (lambda: None),
        )

    def make_runtime(self, settings: Settings | None = None) -> HeatingRuntime:
        runtime = HeatingRuntime(
            self.hass, self.entry, settings or Settings(minimum_on_time=0, minimum_off_time=0)
        )
        runtime.actuator._timeout = 0.05
        runtime.actuator._retry_delays = (0.01,)
        self.runtimes.append(runtime)
        return runtime

    # Wait for HA started before measuring the recovery window; related: runtime.py, const.py.
    async def test_startup_grace_starts_after_home_assistant_started(self):
        callbacks = []
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "unavailable", sample=False)
        with patch("homeassistant.helpers.start.async_at_started",
                   side_effect=lambda _hass, callback: (callbacks.append(callback), lambda: None)[1]):
            runtime = self.make_runtime(Settings(sensor_timeout=900))
            await runtime.async_start()
        self.assertFalse(runtime._ha_started)
        self.assertEqual(self.calls, [])
        self.assertEqual(runtime._startup_settle_until, float("inf"))
        callbacks[0](self.hass)
        self.assertTrue(runtime._ha_started)
        self.assertAlmostEqual(runtime._startup_settle_until - runtime._startup_started_at, 60.0)
        self.assertFalse(runtime.controller.sensor_fault)
        self.assertEqual(self.calls, [])
        with patch.object(self.hass.loop, "time", return_value=runtime._startup_settle_until + 1):
            runtime.evaluate()
            await self.settle()
        self.assertTrue(runtime.controller.sensor_fault)
        self.assertIn("heater_unavailable", runtime.controller.faults)

    # Successful startup recovery must not produce a warning after the deadline.
    # Related: runtime.py, test_runtime.py.
    async def test_ready_startup_does_not_create_persistent_notice(self):
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=0))
        await runtime.async_start()
        await self.settle()
        with patch.object(self.hass.loop, "time", return_value=runtime._startup_settle_until + 1):
            runtime.evaluate()
            await self.settle()
        self.assertEqual(getattr(self.hass, "notifications", {}), {})

    # Identify an unavailable heater separately from a working indoor sensor.
    # Related: runtime.py, test_runtime.py.
    async def test_unavailable_heater_creates_room_notice_in_english(self):
        wall_now = time.time()
        self.hass.config.language = "en"
        self.write("switch.heater", "unavailable", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": {
                "actuator_observed": True, "actuator_changed_at": wall_now - 300,
                "confirmed_on_since": wall_now - 300, "maximum_on_deadline": wall_now + 3300,
                "held_on": True,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime.async_start()
        self.assertEqual(getattr(self.hass, "notifications", {}), {})
        with patch.object(self.hass.loop, "time", return_value=runtime._startup_settle_until + 1):
            runtime.evaluate()
            await self.settle()
        notice_id = f"{DOMAIN}_startup_{self.entry.entry_id}"
        notice = self.hass.notifications[notice_id]
        self.assertEqual(notice["title"], "Floor heating connection needs attention")
        self.assertIn("switch.heater", notice["message"])
        self.assertNotIn("sensor.room", notice["message"])
        self.assertEqual([(domain, action) for domain, action, _ in self.calls], [("switch", "turn_off")])

    # Preserve an inherited ON while the live sensor reconnects without a fresh snapshot.
    # Related: runtime.py, controller.py.
    async def test_missing_saved_temperature_waits_one_minute_before_protective_off(self):
        wall_now = time.time()
        self.hass.config.language = "ko"
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": {
                "actuator_observed": True, "actuator_changed_at": wall_now - 300,
                "confirmed_on_since": wall_now - 300, "maximum_on_deadline": wall_now + 3300,
                "held_on": True,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime.async_start()
        await self.settle()
        self.assertEqual(runtime.decision.state, "STARTUP_HOLD")
        self.assertEqual(self.calls, [])
        with patch.object(self.hass.loop, "time", return_value=runtime._startup_settle_until + 1):
            runtime.evaluate()
            await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertTrue(runtime.controller.sensor_fault)
        self.assertEqual([(domain, action) for domain, action, _ in self.calls], [("switch", "turn_off")])
        notice_id = f"{DOMAIN}_startup_{self.entry.entry_id}"
        self.assertEqual(len(self.hass.notifications), 1)
        self.assertEqual(self.hass.notifications[notice_id]["title"], "바닥난방 연결 확인 필요")
        self.assertIn("sensor.room", self.hass.notifications[notice_id]["message"])
        self.assertIn("정지를 요청", self.hass.notifications[notice_id]["message"])
        runtime._notify_startup_connection_problem(["sensor.room"])
        self.assertEqual(len(self.hass.notifications), 1)

    # An expired saved cutoff wins even while a held switch temporarily reports OFF.
    # Related: runtime.py, storage.py.
    async def test_expired_cutoff_stops_while_held_switch_is_not_restored(self):
        wall_now = time.time()
        self.write("switch.heater", "off", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": {
                "actuator_observed": True, "actuator_changed_at": wall_now - 600,
                "confirmed_on_since": wall_now - 600, "maximum_on_deadline": wall_now + 3000,
                "runtime_off_started_at": wall_now - 600, "runtime_off_planned_at": wall_now - 5,
                "runtime_off_plan": {"model": "runtime", "planned_minutes": 10.0,
                                     "planned_off_at": wall_now - 5, "off_learning_source": "global"},
                "held_on": True,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime.async_start()
        await self.settle()
        self.assertEqual([(domain, action) for domain, action, _ in self.calls], [("switch", "turn_off")])
        self.assertFalse(runtime.actuator.observed)
        self.assertNotEqual(runtime.decision.state, "HEATING")

    async def test_tracker_restore_requires_each_startup_prerequisite(self):
        runtime = self.make_runtime()
        runtime._pending_tracker_restore = (1.0, {}, set())
        runtime._ha_started = runtime._startup_sensor_ready = runtime._startup_heater_ready = True
        runtime._pending_operating_state = None
        self.assertTrue(runtime._tracker_restore_ready())
        for attribute, missing in (("_pending_tracker_restore", None), ("_ha_started", False),
                                   ("_startup_sensor_ready", False), ("_startup_heater_ready", False),
                                   ("_pending_operating_state", {})):
            with self.subTest(attribute=attribute):
                original = getattr(runtime, attribute)
                setattr(runtime, attribute, missing)
                self.assertFalse(runtime._tracker_restore_ready())
                setattr(runtime, attribute, original)
        self.assertTrue(runtime._tracker_restore_ready())

    # Existing deadlines survive multiplier changes. Related: runtime.py.
    async def test_preserve_saved_wait_with_zero_multiplier(self):
        runtime = self.make_runtime(Settings(minimum_off_time=1800, minimum_off_multiplier=0))
        state = {"actuator_observed": False, "actuator_changed_at": 9500.0,
                 "minimum_off_until": 14000.0}
        runtime._restore_operating_state(state, 1000.0, 10000.0, False, reset_off_wait=False)
        self.assertEqual(runtime._minimum_off_until, 5000.0)

    async def test_climate_off_time_restored_only_for_confirmed_saved_off(self):
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800))
        runtime.climate_targets = (18, 30)
        state = {"actuator_observed": False, "actuator_changed_at": 9500.0,
                 "minimum_off_until": 11000.0}
        runtime._restore_operating_state(state, 1000.0, 10000.0, False, reset_off_wait=False)
        self.assertEqual(runtime.actuator.changed_at, 500.0)
        self.assertEqual(runtime._minimum_off_until, 2300.0)
        runtime._restored_climate_off_at = None
        runtime.actuator.changed_at = 1000.0
        state["actuator_observed"] = True
        runtime._restore_operating_state(state, 1000.0, 10000.0, False, reset_off_wait=False)
        self.assertEqual(runtime.actuator.changed_at, 1000.0)
        state.update(actuator_observed=False, actuator_changed_at="invalid")
        runtime._restore_operating_state(state, 1000.0, 10000.0, False, reset_off_wait=False)
        self.assertEqual(runtime.actuator.changed_at, 1000.0)

    async def test_expired_maximum_stops_while_held_switch_is_not_restored(self):
        wall_now = time.time()
        self.write("switch.heater", "off", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": {
                "actuator_observed": True, "actuator_changed_at": wall_now - 600,
                "confirmed_on_since": wall_now - 600, "maximum_on_deadline": wall_now - 5,
                "runtime_off_planned_at": wall_now + 300, "held_on": True,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime.async_start()
        await self.settle()
        self.assertEqual([(domain, action) for domain, action, _ in self.calls], [("switch", "turn_off")])
        self.assertNotEqual(runtime.decision.state, "HEATING")

    def write(self, entity_id: str, value: str, attributes: dict | None = None, *, sample: bool = True):
        previous = self.states.get(entity_id)
        if attributes is None:
            attributes = previous.attributes if previous else {}
        self.report_time += timedelta(seconds=1)
        last_changed = (
            datetime.now(UTC) if previous is None or previous.state != value else previous.last_changed
        )
        state = SimpleNamespace(
            state=value, attributes=dict(attributes),
            last_reported=self.report_time, last_changed=last_changed,
        )
        self.states[entity_id] = state
        kind = (
            "state_reported"
            if previous and previous.state == value and previous.attributes == attributes
            else "state_changed"
        )
        self.hass.bus.fire(kind, {"entity_id": entity_id, "new_state": state, "old_state": previous})
        if sample:
            for runtime in {self.entry.runtime_data, *self.runtimes} - {None}:
                if runtime.started and entity_id == runtime.sensor:
                    runtime._next_sensor_check = self.hass.loop.time()
                    runtime.evaluate()

    async def call(self, domain, action, data, blocking):
        self.calls.append((domain, action, data))
        if not self.confirm_commands:
            return
        if domain == "switch":
            entity_ids = data["entity_id"]
            for entity_id in entity_ids if isinstance(entity_ids, list) else [entity_ids]:
                self.write(entity_id, "on" if action == "turn_on" else "off", sample=False)
        elif domain == "climate":
            target = data["temperature"]
            self.write(
                data["entity_id"], "heat",
                {"temperature": target, "hvac_action": "heating" if target >= 25 else "idle"},
                sample=False,
            )

    async def forward(self, entry, platforms):
        for platform in platforms:
            if platform == "climate":
                entity = self.climate.AdaptiveFloorHeatingClimate(entry, entry.runtime_data)
                entity.hass = self.hass
                self.entities.append(entity)
                await entity.async_added_to_hass()
            elif platform == "sensor":
                await self.sensor.async_setup_entry(self.hass, entry, self.sensor_entities.extend)
                for entity in self.sensor_entities:
                    entity.hass = self.hass
                    await entity.async_added_to_hass()

    async def unload(self, entry, platforms):
        for entity in self.entities:
            await entity.async_will_remove_from_hass()
        self.entities.clear()
        for entity in self.sensor_entities:
            await entity.async_will_remove_from_hass()
        self.sensor_entities.clear()
        return True

    async def settle(self):
        for _ in range(15):
            await asyncio.sleep(0)

    # Goal 1(a): Cold start with indoor sensor and heater unavailable -> no instant fault, fast retry recovery, strict post-settle rules.
    async def test_cold_start_unavailable_sensor_and_heater_recovers_via_fast_retry(self):
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "unavailable", sample=False)

        await self.integration.async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        climate_entity = self.entities[0]
        pred_sensor = next(e for e in self.sensor_entities if e.entity_description.key == "prediction_status")

        # Inside startup settle: no sensor_fault, no heater_unavailable, entity stays available with STARTUP/starting.
        self.assertFalse(runtime.controller.sensor_fault)
        self.assertFalse(runtime.controller.faults)
        self.assertTrue(climate_entity.available)
        self.assertEqual(runtime.decision.state, "STARTUP")
        self.assertEqual(climate_entity.extra_state_attributes["control_state"], "STARTUP")
        self.assertEqual(climate_entity.extra_state_attributes["startup_status"], "waiting_for_sensor_and_heater")
        self.assertEqual(
            set(climate_entity.extra_state_attributes["startup_waiting_entities"]),
            {"sensor.room", "switch.heater"},
        )
        self.assertEqual(pred_sensor.native_value, "starting")
        self.assertEqual(heating_diagnostic_status(diagnostic_snapshot(runtime)), "starting")
        self.assertIsNone(climate_entity.hvac_action)
        self.assertEqual(self.calls, [])

        # Fast retry interval is scheduled (~5s), NOT the 300s bucket.
        now = self.hass.loop.time()
        self.assertLessEqual(runtime._next_sensor_check - now, STARTUP_RETRY_INTERVAL + 0.5)
        self.assertLess(runtime._next_sensor_check - now, BUCKET_SECONDS)

        # Entities come online 10s after boot without firing a sensor state event (fast retry picks them up).
        self.states["sensor.room"] = SimpleNamespace(
            state="19.0",
            attributes={"device_class": "temperature", "unit_of_measurement": "°C"},
            last_reported=self.report_time,
            last_changed=datetime.now(UTC),
        )
        self.states["switch.heater"] = SimpleNamespace(
            state="off",
            attributes={},
            last_reported=self.report_time,
            last_changed=datetime.now(UTC) - timedelta(hours=1),
        )
        t_retry = runtime._next_sensor_check + 0.1
        with patch.object(self.hass.loop, "time", return_value=t_retry):
            runtime.evaluate()
        await self.settle()

        self.assertFalse(runtime.controller.sensor_fault)
        self.assertFalse(runtime.controller.faults)
        self.assertTrue(climate_entity.available)
        self.assertEqual(runtime.controller.temperature, 19.0)
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertTrue(runtime.actuator.observed)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_on")])

        # After settle window ends, two consecutive misses still produce sensor_fault and stop heating.
        t_after_settle = t_retry + STARTUP_SETTLE_SECONDS + 10.0
        self.states["sensor.room"] = SimpleNamespace(
            state="unavailable",
            attributes={"device_class": "temperature", "unit_of_measurement": "°C"},
            last_reported=self.report_time,
            last_changed=datetime.now(UTC),
        )
        with patch.object(self.hass.loop, "time", return_value=t_after_settle):
            runtime._next_sensor_check = t_after_settle
            runtime.evaluate()
        # First miss retains previous valid reading.
        self.assertFalse(runtime.controller.sensor_fault)
        with patch.object(self.hass.loop, "time", return_value=t_after_settle + BUCKET_SECONDS):
            runtime._next_sensor_check = t_after_settle + BUCKET_SECONDS
            runtime.evaluate()
        await self.settle()
        self.assertTrue(runtime.controller.sensor_fault)
        self.assertFalse(climate_entity.available)
        self.assertFalse(runtime.actuator.observed)

    async def test_persisted_temperature_held_during_settle_and_overheat_not_bypassed(self):
        wall_now = time.time()
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "last_temperature": 21.4, "last_temperature_at": wall_now - 30.0,
        }
        self.write("sensor.room", "unavailable", sample=False)
        runtime = self.make_runtime(Settings(sensor_timeout=900))
        await runtime.async_start()

        # Fresh persisted temperature is displayed without fabricating learning samples or enabling heating.
        self.assertEqual(runtime.controller.temperature, 21.4)
        self.assertFalse(runtime.controller.sensor_fault)
        self.assertEqual(runtime.decision.state, "STARTUP")
        self.assertEqual(len(runtime.observation.history.samples), 0)
        self.assertEqual(self.calls, [])
        await runtime._close()

        # Stale persisted temperature (> sensor_timeout) is ignored.
        self.hass.saved["adaptive_floor_heating.room2.runtime"]["last_temperature_at"] = wall_now - 1200.0
        runtime_stale = self.make_runtime(Settings(sensor_timeout=900))
        await runtime_stale.async_start()
        self.assertIsNone(runtime_stale.controller.temperature)
        self.assertFalse(runtime_stale.controller.sensor_fault)
        await runtime_stale._close()

        # Overheat temperature during settle window still latches immediately.
        self.hass.saved["adaptive_floor_heating.room2.runtime"].update(
            last_temperature=OVERHEAT_TEMPERATURE + 0.5,
            last_temperature_at=wall_now - 10.0,
        )
        runtime_hot = self.make_runtime(Settings(sensor_timeout=900))
        await runtime_hot.async_start()
        self.assertIn("overheat", runtime_hot.controller.faults)
        self.assertEqual(runtime_hot.decision.state, "FAULT")

    # Goal 1(b): Heater state bounce during startup settle does not latch external_override; post-settle override still latches.
    async def test_startup_heater_bounce_does_not_latch_external_override(self):
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "24.5", sample=False)
        self.write("switch.heater", "off", sample=False)
        runtime = self.make_runtime(Settings(minimum_on_time=900, minimum_off_time=0))
        await runtime.async_start()
        await self.settle()
        self.assertEqual(runtime.controller.mode, "auto")
        self.assertTrue(runtime.in_startup_settle)

        # Simulate a 0.4s bounce ON -> OFF right after reload: updates observer, no external_override,
        # and does not get stuck in WAIT_MIN_ON when room is already above target.
        self.confirm_commands = False
        self.write("switch.heater", "on", sample=False)
        await self.settle()
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.controller.mode, "auto")
        self.assertEqual(runtime.actuator.observed, True)
        # Unwanted ON bounce issues corrective OFF rather than holding WAIT_MIN_ON.
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])

        self.confirm_commands = True
        self.write("switch.heater", "off", sample=False)
        await self.settle()
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.controller.mode, "auto")

        # After settle window ends, a genuine manual switch flip still latches external_override.
        runtime._startup_settle_until = self.hass.loop.time() - 1.0
        runtime.evaluate()
        self.write("switch.heater", "on", sample=False)
        await self.settle()
        self.assertIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.controller.mode, "off")

    async def test_startup_climate_setpoint_bounce_does_not_latch_external_override(self):
        self.entry.data["heater"] = "climate.boiler"
        self.entry.options.update(climate_low=18.0, climate_high=30.0, minimum_on_time=0, minimum_off_time=0)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "25.0", sample=False)
        self.write("climate.boiler", "heat", {"temperature": 18.0, "hvac_action": "idle"}, sample=False)
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=0))
        runtime.actuator._confirmation_delay = 0
        runtime.actuator._stability_seconds = 0
        await runtime.async_start()
        await self.settle()

        # Brief uartex-style bounce during startup settle does not latch external_override.
        self.write("climate.boiler", "heat", {"temperature": 30.0, "hvac_action": "heating"}, sample=False)
        await self.settle()
        self.assertNotIn("external_override", runtime.controller.faults)
        self.assertEqual(runtime.controller.mode, "auto")

    # Goal 2(c): In-progress cycle saved at shutdown resumes on short gap, closes on long gap, never fabricates or duplicates.
    async def test_in_progress_cycle_resumes_across_short_restart_without_fabricating_samples(self):
        base_wall = time.time() - 3600.0
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 22.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "20.0", sample=False)
        self.write("switch.heater", "off", sample=False)

        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall):
            runtime = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=0, sensor_timeout=900))
            await runtime.async_start()
            await self.settle()
            self.assertTrue(runtime.actuator.observed)
            cycle = runtime.curve_tracker.cycle
            self.assertIsNotNone(cycle)
            cycle_id = cycle.id

        # Record 3 heating buckets (5, 10, 15 min) and turn OFF at t+900s (entering post_heat_rise).
        for step, temp in ((300, 20.2), (600, 20.6), (900, 21.2)):
            with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + step):
                runtime.curve_tracker.report_temperature(temp, base_wall + step)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 900):
            runtime.curve_tracker.switch(
                False, base_wall + 900, off_reason="TARGET_REACHED", target_peak_temperature=22.5,
            )
            self.write("switch.heater", "off", sample=False)
            self.write("sensor.room", "21.8", sample=False)
            runtime.curve_tracker.report_temperature(21.8, base_wall + 1020)

        pre_restart_buckets = dict(runtime.curve_tracker.cycle.heating_buckets)
        # Shutdown at base_wall + 1150 (next_tick is base_wall + 1200).
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 1150):
            await runtime._shutdown(None)

        # Restart 100s later at base_wall + 1250 (short gap <= 900s, crosses tick at 1200).
        self.write("sensor.room", "22.1", sample=False)
        self.write("switch.heater", "off", sample=False)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 1250):
            resumed = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=0, sensor_timeout=900))
            await resumed.async_start()
            await self.settle()

        self.assertIsNotNone(resumed.curve_tracker.cycle)
        self.assertEqual(resumed.curve_tracker.cycle.id, cycle_id)
        # Tick at 1200 fell inside the restart gap -> must NOT have been fabricated!
        self.assertEqual(resumed.curve_tracker.cycle.heating_buckets, pre_restart_buckets)
        self.assertGreater(resumed.curve_tracker.cycle.next_tick, base_wall + 1250)

        # Continue observing peak confirmation after restart -> cycle finishes and commits to SQLite.
        for offset, temp in ((1500, 22.4), (1800, 22.2), (2100, 22.1)):
            with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + offset):
                resumed.curve_tracker.report_temperature(temp, base_wall + offset)
                resumed._queue_curve_results()
        if resumed._curve_tasks:
            await asyncio.gather(*tuple(resumed._curve_tasks))
        self.assertIsNotNone(resumed.curve_tracker.cycle)
        self.assertIsNotNone(resumed.curve_tracker.cycle.peak_at)
        self.assertEqual(resumed.curve_tracker.cycle.peak_temperature, 22.4)

        # Verify DB has exactly 1 WARM_HEATING row for cycle_id and pending_tracker is empty (no double restore).
        with closing(sqlite3.connect(resumed.curve_store.path)) as conn:
            rows = conn.execute(
                "SELECT id, curve_type, accepted, quality_reason FROM cycles WHERE id=?", (cycle_id,)
            ).fetchall()
            pending = conn.execute("SELECT COUNT(*) FROM pending_tracker").fetchone()[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], cycle_id)
        self.assertEqual(pending, 0)

        # Shutting down after completing cooling and restarting again must NOT duplicate any row.
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 2400):
            resumed.curve_tracker.switch(True, base_wall + 2400, start_reason="THRESHOLD_START")
            resumed.curve_tracker.cycle = None
            resumed._queue_curve_results()
            await resumed.async_stop()
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 2460):
            third = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=0, sensor_timeout=900))
            await third.async_start()
        self.assertIsNone(third.curve_tracker.cycle)
        with closing(sqlite3.connect(third.curve_store.path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM cycles WHERE id=? AND curve_type='WARM_HEATING'", (cycle_id,)
            ).fetchone()[0]
        self.assertEqual(count, 1)

    async def test_long_restart_gap_closes_in_progress_cycle_as_incomplete_without_learning(self):
        base_wall = time.time() - 3600.0
        store = CurveStore(self.hass, self.entry.entry_id)
        await store.open()

        tracker = CurveTracker(6 * 3600, minimum_heating_seconds=600)
        tracker.seed(False, 20.0, base_wall)
        tracker.switch(True, base_wall, start_reason="THRESHOLD_START", mode="BALANCED")
        tracker.report_temperature(20.5, base_wall + 300)
        tracker.report_temperature(21.0, base_wall + 600)
        tracker.switch(False, base_wall + 600, off_reason="TARGET_REACHED")
        cycle_id = tracker.cycle.id
        await store.save_pending_tracker(base_wall + 660, tracker.dump_state(base_wall + 660))

        # Restart 2000s later (> sensor_timeout=900s) -> must close as RESTART_GAP and NOT learn from it.
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "off", "target": 22.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "21.2", sample=False)
        self.write("switch.heater", "off", sample=False)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 2660):
            runtime = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=0, sensor_timeout=900))
            await runtime.async_start()
            if runtime._curve_tasks:
                await asyncio.gather(*tuple(runtime._curve_tasks))

        self.assertIsNone(runtime.curve_tracker.cycle)
        with closing(sqlite3.connect(runtime.curve_store.path)) as conn:
            row = conn.execute(
                "SELECT accepted, quality_reason, end_reason FROM cycles WHERE id=?", (cycle_id,)
            ).fetchone()
            pending = conn.execute("SELECT COUNT(*) FROM pending_tracker").fetchone()[0]
        self.assertEqual(row, (0, "RESTART_GAP", "RESTART_GAP"))
        self.assertEqual(pending, 0)
        self.assertEqual(runtime.curve_store.model.accepted["WARM_HEATING"], 0)

    # Goal 3(d): Operating timers, runtime_off_plan, predictive_stop, sunrise_coast survive restart; invalid values fall back safely.
    async def test_operating_timers_plans_and_sunrise_coast_survive_restart(self):
        wall_now = time.time()
        # 1. Minimum-OFF deadline and sunrise_coast survive full restart even when heater starts unavailable.
        runtime = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=1800))
        await runtime.async_start()
        now = self.hass.loop.time()
        runtime.controller.mode = "auto"
        runtime.controller.target = 23.0
        runtime._minimum_off_until = now + 1500.0
        runtime._sunrise_coast = True
        saved = runtime.snapshot()
        await runtime.store.save(saved)
        await runtime._close()

        # Simulate full HA restart (empty reload_off) with heater initially unavailable then coming online OFF.
        self.hass.data.clear()
        self.write("sensor.room", "18.0", sample=False)
        self.write("switch.heater", "unavailable", sample=False)
        restarted = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=1800))
        await restarted.async_start()
        self.assertEqual(restarted.decision.state, "STARTUP")
        self.write("switch.heater", "off", sample=False)
        await self.settle()
        self.assertEqual(restarted.decision.state, "WAIT_MIN_OFF")
        self.assertGreater(restarted._minimum_off_deadline() - self.hass.loop.time(), 1450.0)
        self.assertTrue(restarted._sunrise_coast)
        self.assertEqual(self.calls, [])
        await restarted._close()

        # Preserve an extended reservation through restart; related: predictive_off_control.py, storage.py.
        self.write("switch.heater", "on", sample=False)
        self.write("sensor.room", "19.0", sample=False)
        plan_start = wall_now - 600.0
        plan_end = wall_now + 1200.0
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "sunrise_enabled": True,
            "operating_state": {
                "actuator_observed": True,
                "actuator_changed_at": plan_start,
                "confirmed_on_since": plan_start,
                "maximum_on_deadline": plan_start + 3600.0,
                "runtime_limit_stop_pending": False,
                "runtime_off_started_at": plan_start,
                "runtime_off_planned_at": plan_end,
                "runtime_off_plan": {
                    "model": "runtime",
                    "planned_minutes": 30.0,
                    "original_planned_minutes": 27.0,
                    "extension_minutes": 3.0,
                    "extension_check": wall_now - 10,
                    "planned_off_at": plan_end,
                    "off_learning_source": "global",
                    "outdoor_temperature": 5.0,
                    "sunrise_anticipated": True,
                    "sunrise_no_extension": True,
                    "sunrise_prior_extension": 2.0,
                    "stop_forecast": {"model":"curve", "predicted_peak":23.2,
                        "generated_at":wall_now-10, "off_control":{"action":"plan_off",
                            "comparable_cycles":0,"planned_minutes":30.0,"forecast_available":False}},
                },
                "off_transition_pending": False,
                "predictive_stop": None,
                "sunrise_coast": False,
            },
        }
        on_resumed = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=1800))
        await on_resumed.async_start()
        now = self.hass.loop.time()
        self.assertIsNotNone(on_resumed._confirmed_on_since)
        self.assertAlmostEqual(now - on_resumed._confirmed_on_since, 600.0, delta=5.0)
        self.assertAlmostEqual(on_resumed._maximum_on_deadline - now, 3000.0, delta=5.0)
        self.assertEqual(on_resumed._runtime_off_started_at, on_resumed.actuator.changed_at)
        self.assertAlmostEqual(on_resumed._runtime_off_planned_at - now, 1200.0, delta=5.0)
        self.assertEqual(on_resumed.runtime_off_plan["planned_minutes"], 30.0)
        self.assertEqual(on_resumed.runtime_off_plan["original_planned_minutes"], 27.0)
        self.assertEqual(on_resumed.runtime_off_plan["extension_minutes"], 3.0)
        self.assertEqual(on_resumed.runtime_off_plan["extension_check"], wall_now - 10)
        self.assertTrue(on_resumed.runtime_off_plan["sunrise_anticipated"])
        self.assertTrue(on_resumed.runtime_off_plan["sunrise_no_extension"])
        self.assertEqual(on_resumed.runtime_off_plan["sunrise_prior_extension"], 2.0)
        self.assertTrue(on_resumed.sunrise_control_active)
        self.assertTrue(on_resumed.controller.startup_off_seen)
        # Advancing to planned_off_at triggers PREDICTIVE_OFF and stops heating.
        cutoff_mono = on_resumed._runtime_off_planned_at + 1.0
        with patch.object(self.hass.loop, "time", return_value=cutoff_mono):
            on_resumed.evaluate()
            self.assertEqual(on_resumed.decision.state, "PREDICTIVE_OFF")
        await self.settle()
        self.assertFalse(on_resumed.actuator.observed)
        self.assertEqual(on_resumed.last_off_prediction["predictions"]["curve"], 23.2)
        self.assertEqual(on_resumed.last_off_prediction["off_control"]["action"], "plan_off")
        self.assertEqual(on_resumed.decision.state, "WAIT_MIN_OFF")
        await on_resumed._close()

        # 3. PredictiveStop round-trip triggers OFF confirmation while keeping the frozen forecast,
        # including when heater starts unavailable and connects ON during startup settle.
        self.calls.clear()
        self.confirm_commands = False
        self.write("switch.heater", "unavailable", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": {
                "actuator_observed": True,
                "actuator_changed_at": plan_start,
                "confirmed_on_since": plan_start,
                "maximum_on_deadline": plan_start + 3600.0,
                "predictive_stop": {
                    "cycle_id": "cyc-1", "target": 23.5,
                    "forecast": {"model": "curve", "predicted_peak": 23.6},
                    "sunrise_saving": False, "sunrise_response_minutes": None,
                },
            },
        }
        stop_resumed = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=1800))
        await stop_resumed.async_start()
        self.write("switch.heater", "on", sample=False)
        self.assertIsInstance(stop_resumed._predictive_stop, PredictiveStop)
        self.assertEqual(stop_resumed._predictive_stop.cycle_id, "cyc-1")
        self.assertEqual(stop_resumed._predictive_stop.target, 23.5)
        self.assertTrue(stop_resumed.actuator.busy)
        self.assertEqual(stop_resumed.actuator.desired, False)
        await stop_resumed._close()

    async def test_invalid_or_expired_operating_state_falls_back_safely_without_losing_intent(self):
        wall_now = time.time()
        # Corrupt / absurdly future / expired values in storage must not reject mode/target/preset.
        corrupt = {
            "schema_version": 1, "mode": "auto", "target": 22.5, "faults": [], "preset": "home",
            "operating_state": {
                "minimum_off_until": wall_now + MAX_PERSISTED_TIMER_FUTURE + 3600,
                "actuator_observed": "invalid",
                "actuator_changed_at": "not-a-number",
                "confirmed_on_since": float("nan"),
                "runtime_off_plan": {"model": "bogus", "planned_minutes": -5},
                "predictive_stop": {"cycle_id": "", "target": "bad"},
            },
        }
        decoded = decode_state(corrupt)
        self.assertEqual(decoded["mode"], "auto")
        self.assertEqual(decoded["target"], 22.5)
        self.assertIsNone(decoded["operating_state"]["runtime_off_plan"])
        self.assertIsNone(decoded["operating_state"]["predictive_stop"])

        self.hass.saved["adaptive_floor_heating.room2.runtime"] = corrupt
        self.write("sensor.room", "18.0", sample=False)
        self.write("switch.heater", "off", sample=False)
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=600))
        await runtime.async_start()
        await self.settle()
        # Absurd future minimum_off_until was rejected -> falls back safely and heats immediately.
        self.assertIsNone(runtime._minimum_off_until)
        self.assertEqual(runtime.controller.mode, "auto")
        self.assertEqual(runtime.controller.target, 22.5)
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertTrue(runtime.actuator.observed)

    # Goal 3: A reload while heating must hand the running boiler to the next runtime untouched.
    async def test_reload_while_heating_keeps_boiler_on_without_new_minimum_off(self):
        self.entry.options.update(minimum_on_time=0, minimum_off_time=1800)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "18.0", sample=False)
        self.write("switch.heater", "off", sample=False)
        await self.integration.async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        await self.settle()
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertTrue(runtime.actuator.observed)
        runtime._confirmed_on_since = self.hass.loop.time() - 1000.0
        cycle_id = runtime.curve_tracker.cycle.id
        calls_before = len(self.calls)

        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [])
        self.assertEqual(self.states["switch.heater"].state, "on")
        self.assertIsNone(runtime._minimum_off_until)
        self.assertNotIn("switch.heater", self.hass.data[DOMAIN].get("reload_off", {}))

        await self.integration.async_setup_entry(self.hass, self.entry)
        reloaded = self.entry.runtime_data
        await self.settle()
        # No cooldown: the restored ON run continues instead of waiting 30 minutes.
        self.assertEqual(reloaded.decision.state, "HEATING")
        self.assertIsNone(reloaded._minimum_off_until)
        self.assertIs(reloaded.actuator.observed, True)
        self.assertEqual(reloaded.curve_tracker.cycle.id, cycle_id)
        self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [])

    # Goal 3: HA stop keeps a running boiler ON and saves the in-progress cycle for the restart.
    async def test_ha_stop_while_heating_keeps_boiler_on_and_resumes_running_cycle(self):
        base_wall = time.time() - 3600.0
        self.entry.options.update(minimum_on_time=600, minimum_off_time=1800)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 22.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "20.0", sample=False)
        self.write("switch.heater", "off", sample=False)

        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall):
            runtime = self.make_runtime(
                Settings(minimum_on_time=600, minimum_off_time=1800, sensor_timeout=900)
            )
            await runtime.async_start()
            await self.settle()
        self.assertIs(runtime.actuator.observed, True)
        self.assertEqual(runtime.decision.state, "HEATING")
        cycle_id = runtime.curve_tracker.cycle.id
        for step, temperature in ((300, 20.4), (600, 20.9)):
            with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                       return_value=base_wall + step):
                runtime.curve_tracker.report_temperature(temperature, base_wall + step)
        calls_before = len(self.calls)

        with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                   return_value=base_wall + 700):
            await runtime._shutdown(None)
        # HA stop must not turn the boiler off nor arm a cooldown.
        self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [])
        self.assertEqual(self.states["switch.heater"].state, "on")
        self.assertIsNone(runtime._minimum_off_until)
        with closing(sqlite3.connect(runtime.curve_store.path)) as conn:
            pending = conn.execute("SELECT COUNT(*) FROM pending_tracker").fetchone()[0]
        self.assertEqual(pending, 1)

        # Restart 150s later with the boiler still on: the same cycle resumes without a new OFF wait.
        with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                   return_value=base_wall + 850):
            resumed = self.make_runtime(
                Settings(minimum_on_time=600, minimum_off_time=1800, sensor_timeout=900)
            )
            await resumed.async_start()
            await self.settle()
        self.assertIs(resumed.actuator.observed, True)
        self.assertIsNone(resumed._minimum_off_until)
        self.assertIn(resumed.decision.state, ("HEATING", "STARTUP_HOLD"))
        self.assertIsNotNone(resumed.curve_tracker.cycle)
        self.assertEqual(resumed.curve_tracker.cycle.id, cycle_id)
        self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [])

    # A switch that reports OFF before catching up on restart must not cancel the held run.
    async def test_restart_switch_reporting_off_then_on_keeps_the_held_run(self):
        base_wall = time.time() - 3600.0
        self.entry.options.update(minimum_on_time=0, minimum_off_time=1800)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "20.0", sample=False)
        self.write("switch.heater", "off", sample=False)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall):
            runtime = self.make_runtime(
                Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900)
            )
            await runtime.async_start()
            await self.settle()
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertIs(runtime.actuator.observed, True)

        # Keep the original cutoff and cycle across a temporary OFF report.
        # Related: runtime.py, curve_storage.py.
        runtime._runtime_off_started_at = runtime.actuator.changed_at
        runtime._runtime_off_planned_at = runtime.actuator.changed_at + 1800
        runtime.runtime_off_plan = {
            "model": "runtime", "planned_minutes": 30.0,
            "planned_off_at": base_wall + 1800,
            "off_learning_source": "global", "outdoor_temperature": 5.0,
        }
        cycle_id = runtime.curve_tracker.cycle.id
        with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                   return_value=base_wall + 60):
            await runtime._shutdown(None)
        saved = self.hass.saved["adaptive_floor_heating.room2.runtime"]["operating_state"]
        self.assertIs(saved["held_on"], True)

        # The template switch reports OFF until its wallpad climate entity restores.
        self.write("switch.heater", "off", sample=False)
        calls_before = len(self.calls)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                   return_value=base_wall + 120):
            resumed = self.make_runtime(
                Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900)
            )
            await resumed.async_start()
            await self.settle()
        self.assertEqual(len(self.calls), calls_before)
        self.assertIsNotNone(resumed._pending_tracker_restore)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time",
                   return_value=base_wall + 125):
            self.write("switch.heater", "on")
            await self.settle()

        # Catching up is a resume, not an external override or a bounce to correct with OFF.
        self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [])
        self.assertNotIn("external_override", resumed.controller.faults)
        self.assertIs(resumed.actuator.observed, True)
        self.assertIsNone(resumed._minimum_off_until)
        self.assertEqual(resumed.decision.state, "HEATING")
        self.assertIsNotNone(resumed.runtime_off_plan)
        self.assertAlmostEqual(resumed.runtime_off_plan["planned_off_at"], base_wall + 1800, delta=2)
        self.assertEqual(resumed.curve_tracker.cycle.id, cycle_id)
        cutoff = resumed._runtime_off_planned_at
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 1801):
            with patch.object(self.hass.loop, "time", return_value=cutoff + 1):
                resumed.evaluate()
                self.assertEqual(resumed.decision.state, "PREDICTIVE_OFF")
                await self.settle()
        self.assertFalse(resumed.actuator.observed)
        if resumed._curve_tasks:
            await asyncio.gather(*tuple(resumed._curve_tasks), return_exceptions=True)

    # The one-shot HA stop listener is consumed by the stop event and must never be removed twice.
    async def test_ha_stop_listener_is_not_removed_after_it_fired(self):
        removals = []
        original = self.hass.bus.async_listen_once

        def tracking(event_type, listener):
            unsubscribe = original(event_type, listener)

            def remove():
                removals.append(event_type)
                unsubscribe()

            return remove

        self.hass.bus.async_listen_once = tracking
        self.write("sensor.room", "18.0", sample=False)
        self.write("switch.heater", "off", sample=False)
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=0))
        await runtime.async_start()
        await runtime._shutdown(None)
        self.assertEqual(removals, [])

        # A close without HA stop still removes the listener exactly once.
        other = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=0))
        await other.async_start()
        await other._close()
        self.assertEqual(removals, ["homeassistant_stop"])

    # A heater left running for a reload is released when nothing claims it within the grace.
    async def test_hold_guard_turns_boiler_off_when_no_runtime_reloads(self):
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "18.0", sample=False)
        self.write("switch.heater", "off", sample=False)
        await self.integration.async_setup_entry(self.hass, self.entry)
        runtime = self.entry.runtime_data
        await self.settle()
        self.assertIs(runtime.actuator.observed, True)
        calls_before = len(self.calls)

        with patch.object(self.integration, "HEATER_HOLD_GRACE_SECONDS", 0.02):
            self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
            self.assertIn("switch.heater", self.hass.data[DOMAIN]["held_heaters"])
            self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [])
            await asyncio.sleep(0.05)
        self.assertEqual([(d, a) for d, a, _ in self.calls[calls_before:]], [("switch", "turn_off")])
        self.assertNotIn("switch.heater", self.hass.data[DOMAIN]["held_heaters"])
        self.assertEqual(self.states["switch.heater"].state, "off")

    # Goal 1 + 3(e): Persisted mode/target/preset resume and issue the single correct command once when heater is wrongly ON.
    async def test_persisted_state_resumes_and_turns_unexpectedly_on_heater_off_once(self):
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 21.0, "faults": [], "preset": "away",
        }
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "unavailable", sample=False)

        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=600, away_temperature=21.0))
        await runtime.async_start()
        self.assertEqual(self.calls, [])
        self.assertEqual(runtime.controller.mode, "heat")
        self.assertEqual(runtime.controller.target, 21.0)
        self.assertEqual(runtime.preset, "away")

        # Entities appear with heater stuck ON while room is already warm (24.0 > 21.0).
        self.write("switch.heater", "on", sample=False)
        self.write("sensor.room", "24.0", sample=True)
        await self.settle()

        self.assertFalse(runtime.actuator.observed)
        self.assertEqual(runtime.decision.state, "IDLE")
        # Single turn_off issued, no retry storm.
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])

    async def test_cooling_phase_resumes_without_resaving_heating_or_fabricating_buckets(self):
        base_wall = time.time() - 3600.0
        store = CurveStore(self.hass, self.entry.entry_id)
        await store.open()

        tracker = CurveTracker(6 * 3600, minimum_heating_seconds=600)
        tracker.seed(False, 20.0, base_wall)
        tracker.switch(True, base_wall, start_reason="THRESHOLD_START", mode="BALANCED")
        for step, temp in ((300, 20.2), (600, 20.6), (900, 21.0)):
            tracker.report_temperature(temp, base_wall + step)
        tracker.switch(False, base_wall + 900, off_reason="TARGET_REACHED")
        for step, temp in ((1200, 21.6), (1500, 21.4), (1800, 21.2)):
            tracker.report_temperature(temp, base_wall + step)
        # Heating segment finished at peak confirmation; commit it to SQLite before shutdown.
        for result in tracker.take_results():
            await store.save(result)
        cycle_id = tracker.cycle.id
        self.assertTrue(tracker.cycle.heating_saved)
        self.assertIsNotNone(tracker.cycle.peak_at)
        pre_cooling_buckets = dict(tracker.cycle.cooling_buckets)
        # Save pending cooling state at t+1850; cooling tick at t+1800 already passed, next is t+2100.
        await store.save_pending_tracker(base_wall + 1850, tracker.dump_state(base_wall + 1850))

        # Restart at t+2150 (300s gap <= 900s, crossing cooling tick t+2100).
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 21.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "20.9", sample=False)
        self.write("switch.heater", "off", sample=False)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 2150):
            runtime = self.make_runtime(Settings(minimum_on_time=600, minimum_off_time=0, sensor_timeout=900))
            await runtime.async_start()

        self.assertIsNotNone(runtime.curve_tracker.cycle)
        self.assertEqual(runtime.curve_tracker.cycle.id, cycle_id)
        self.assertTrue(runtime.curve_tracker.cycle.heating_saved)
        # Skipped cooling tick t+2100 must NOT be fabricated.
        self.assertEqual(runtime.curve_tracker.cycle.cooling_buckets, pre_cooling_buckets)
        self.assertGreater(runtime.curve_tracker.cycle.cooling_next_tick, base_wall + 2150)
        # Next real bucket at t+2400 computes delta from real post-restart anchor (20.9 -> 20.7 = -0.2).
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 2350):
            runtime.curve_tracker.report_temperature(20.7, base_wall + 2350)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 2400):
            runtime.curve_tracker.advance(base_wall + 2400)
        idx = int((base_wall + 2400 - runtime.curve_tracker.cycle.peak_at) / BUCKET_SECONDS) - 1
        self.assertAlmostEqual(runtime.curve_tracker.cycle.cooling_buckets[idx], -0.2, places=3)
        with closing(sqlite3.connect(runtime.curve_store.path)) as conn:
            heating_count = conn.execute(
                "SELECT COUNT(*) FROM cycles WHERE id=? AND curve_type='WARM_HEATING'", (cycle_id,)
            ).fetchone()[0]
        self.assertEqual(heating_count, 1)

    async def test_consecutive_restarts_preserve_original_saved_at_gap(self):
        base_wall = time.time() - 3600.0
        store = CurveStore(self.hass, self.entry.entry_id)
        await store.open()

        tracker = CurveTracker(6 * 3600, minimum_heating_seconds=600)
        tracker.seed(False, 20.0, base_wall)
        tracker.switch(True, base_wall, start_reason="THRESHOLD_START", mode="BALANCED")
        tracker.report_temperature(20.5, base_wall + 300)
        tracker.switch(False, base_wall + 600, off_reason="TARGET_REACHED")
        cycle_id = tracker.cycle.id
        await store.save_pending_tracker(base_wall + 650, tracker.dump_state(base_wall + 650))

        # First restart at t+1200 while entities are unavailable, then immediate shutdown.
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 22.0, "faults": [], "preset": "home",
        }
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "unavailable", sample=False)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 1200):
            first = self.make_runtime(Settings(sensor_timeout=900))
            await first.async_start()
            self.assertIsNotNone(first._pending_tracker_restore)
            await first._shutdown(None)

        # Second restart at t+1700: cumulative gap from original saved_at (650) is 1050s > 900s -> RESTART_GAP.
        self.write("sensor.room", "20.8", sample=False)
        self.write("switch.heater", "off", sample=False)
        with patch("custom_components.adaptive_floor_heating.runtime.time.time", return_value=base_wall + 1700):
            second = self.make_runtime(Settings(sensor_timeout=900))
            await second.async_start()
            if second._curve_tasks:
                await asyncio.gather(*tuple(second._curve_tasks))
        self.assertTrue(second.curve_tracker.cycle is None or second.curve_tracker.cycle.id != cycle_id)
        with closing(sqlite3.connect(second.curve_store.path)) as conn:
            row = conn.execute(
                "SELECT accepted, quality_reason FROM cycles WHERE id=?", (cycle_id,)
            ).fetchone()
        self.assertEqual(row, (0, "RESTART_GAP"))

    async def test_expired_maximum_on_deadline_stops_heater_immediately_on_restart(self):
        wall_now = time.time()
        self.write("sensor.room", "18.0", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": {
                "actuator_observed": True,
                "actuator_changed_at": wall_now - 4000.0,
                "confirmed_on_since": wall_now - 4000.0,
                "maximum_on_deadline": wall_now - 400.0,
                "runtime_limit_stop_pending": False,
                "off_transition_pending": False,
                "sunrise_coast": False,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=600, initial_maximum_on_minutes=60))
        await runtime.async_start()
        self.assertEqual(runtime.decision.state, "MAXIMUM_RUNTIME_LIMIT")
        await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertEqual(runtime.decision.state, "WAIT_MIN_OFF")
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])

    async def test_restart_while_heating_with_late_sensor_holds_on_and_continues(self):
        wall_now = time.time()
        plan_start = wall_now - 600.0
        plan_end = wall_now + 1200.0
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "last_temperature": 20.0, "last_temperature_at": wall_now - 30.0,
            "operating_state": {
                "actuator_observed": True,
                "actuator_changed_at": plan_start,
                "confirmed_on_since": plan_start,
                "maximum_on_deadline": plan_start + 3600.0,
                "runtime_limit_stop_pending": False,
                "runtime_off_started_at": plan_start,
                "runtime_off_planned_at": plan_end,
                "runtime_off_plan": {
                    "model": "runtime", "planned_minutes": 30.0, "planned_off_at": plan_end,
                    "off_learning_source": "global", "outdoor_temperature": 5.0,
                },
                "off_transition_pending": False,
                "predictive_stop": None,
                "sunrise_coast": False,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime.async_start()
        await self.settle()

        # Heater stays ON during startup settle with fresh persisted temperature and no synthetic learning samples.
        self.assertTrue(runtime.actuator.observed)
        self.assertTrue(runtime.decision.heating)
        self.assertEqual(runtime.decision.state, "STARTUP_HOLD")
        self.assertEqual(runtime.controller.temperature, 20.0)
        self.assertIsNone(runtime.controller.last_report)
        self.assertFalse(runtime.controller.sensor_fault)
        self.assertEqual(len(runtime.observation.history.samples), 0)
        self.assertIsNotNone(runtime.runtime_off_plan)
        self.assertEqual(self.calls, [])

        # Live sensor reports 10s later: thermostat continues heating with zero OFF/ON cycles.
        t_sensor = runtime._next_sensor_check + 5.0
        self.states["sensor.room"] = SimpleNamespace(
            state="20.4",
            attributes={"device_class": "temperature", "unit_of_measurement": "°C"},
            last_reported=self.report_time,
            last_changed=datetime.now(UTC),
        )
        with patch.object(self.hass.loop, "time", return_value=t_sensor):
            runtime.evaluate()
        await self.settle()

        self.assertTrue(runtime.actuator.observed)
        self.assertEqual(runtime.controller.temperature, 20.4)
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertNotEqual(runtime.decision.state, "WAIT_MIN_OFF")
        self.assertIsNone(runtime._minimum_off_until)
        self.assertEqual(self.calls, [])
        self.assertEqual(getattr(self.hass, "notifications", {}), {})
        self.assertEqual(len(runtime.observation.history.samples), 1)
        self.assertEqual(runtime.observation.history.samples[0].temperature, 20.4)

    async def test_startup_hold_settle_expiry_stops_once_without_arming_min_off(self):
        wall_now = time.time()
        on_start = wall_now - 600.0
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
            "last_temperature": 20.0, "last_temperature_at": wall_now - 30.0,
            "operating_state": {
                "actuator_observed": True,
                "actuator_changed_at": on_start,
                "confirmed_on_since": on_start,
                "maximum_on_deadline": on_start + 3600.0,
                "runtime_limit_stop_pending": False,
                "off_transition_pending": False,
                "sunrise_coast": False,
            },
        }
        runtime = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime.async_start()
        await self.settle()
        self.assertEqual(runtime.decision.state, "STARTUP_HOLD")
        self.assertEqual(self.calls, [])

        # Settle window expires with no live sensor -> turns off once, sets sensor_fault, does NOT arm min-off.
        t_expired = runtime._startup_settle_until + 1.0
        with patch.object(self.hass.loop, "time", return_value=t_expired):
            runtime.evaluate()
            await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertTrue(runtime.controller.sensor_fault)
        self.assertEqual(runtime.decision.state, "FAULT")
        self.assertIsNone(runtime._minimum_off_until)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])

        # When the sensor returns shortly after (well inside 1800s), the thermostat can heat again immediately.
        t_return = t_expired + 15.0
        self.states["sensor.room"] = SimpleNamespace(
            state="19.0",
            attributes={"device_class": "temperature", "unit_of_measurement": "°C"},
            last_reported=self.report_time,
            last_changed=datetime.now(UTC),
        )
        with patch.object(self.hass.loop, "time", return_value=t_return):
            runtime._next_sensor_check = t_return
            runtime.evaluate()
            await self.settle()
        self.assertFalse(runtime.controller.sensor_fault)
        self.assertEqual(runtime.decision.state, "HEATING")
        self.assertTrue(runtime.actuator.observed)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off"), ("switch", "turn_on")])

    async def test_startup_hold_respects_expired_maximum_on_deadline(self):
        wall_now = time.time()
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
            "last_temperature": 20.0, "last_temperature_at": wall_now - 20.0,
            "operating_state": {
                "actuator_observed": True,
                "actuator_changed_at": wall_now - 4000.0,
                "confirmed_on_since": wall_now - 4000.0,
                "maximum_on_deadline": wall_now - 400.0,
                "runtime_limit_stop_pending": False,
                "off_transition_pending": False,
                "sunrise_coast": False,
            },
        }
        runtime = self.make_runtime(
            Settings(minimum_on_time=0, minimum_off_time=1800, initial_maximum_on_minutes=60, sensor_timeout=900)
        )
        await runtime.async_start()
        self.assertEqual(runtime.decision.state, "MAXIMUM_RUNTIME_LIMIT")
        await self.settle()
        self.assertFalse(runtime.actuator.observed)
        self.assertIsNotNone(runtime._minimum_off_until)
        self.assertGreater(runtime._minimum_off_until - self.hass.loop.time(), 1700.0)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])

    async def test_startup_hold_aborts_on_overheat_temperature_or_fault(self):
        wall_now = time.time()
        on_start = wall_now - 300.0
        base_op = {
            "actuator_observed": True,
            "actuator_changed_at": on_start,
            "confirmed_on_since": on_start,
            "maximum_on_deadline": on_start + 3600.0,
            "runtime_limit_stop_pending": False,
            "off_transition_pending": False,
            "sunrise_coast": False,
        }
        # 1. Held persisted temperature above OVERHEAT_TEMPERATURE stops immediately and arms min-off.
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": [], "preset": "home",
            "last_temperature": OVERHEAT_TEMPERATURE + 0.5, "last_temperature_at": wall_now - 10.0,
            "operating_state": dict(base_op),
        }
        runtime_hot = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime_hot.async_start()
        await self.settle()
        self.assertIn("overheat", runtime_hot.controller.faults)
        self.assertEqual(runtime_hot.decision.state, "FAULT")
        self.assertFalse(runtime_hot.actuator.observed)
        self.assertIsNotNone(runtime_hot._minimum_off_until)
        self.assertGreater(runtime_hot._minimum_off_until - self.hass.loop.time(), 1700.0)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])
        await runtime_hot._close()

        # 2. Existing overheat fault with normal held temperature also stops instead of holding.
        self.calls.clear()
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "heat", "target": 23.0, "faults": ["overheat"], "preset": "home",
            "last_temperature": 20.0, "last_temperature_at": wall_now - 10.0,
            "operating_state": dict(base_op),
        }
        runtime_fault = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime_fault.async_start()
        await self.settle()
        self.assertIn("overheat", runtime_fault.controller.faults)
        self.assertEqual(runtime_fault.decision.state, "FAULT")
        self.assertFalse(runtime_fault.actuator.observed)
        self.assertIsNotNone(runtime_fault._minimum_off_until)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])

    async def test_heater_on_when_room_already_warm_stops_and_arms_min_off(self):
        wall_now = time.time()
        on_start = wall_now - 300.0
        base_op = {
            "actuator_observed": True,
            "actuator_changed_at": on_start,
            "confirmed_on_since": on_start,
            "maximum_on_deadline": on_start + 3600.0,
            "runtime_limit_stop_pending": False,
            "off_transition_pending": False,
            "sunrise_coast": False,
        }
        # 1. Live sensor reports room already warm at target -> normal hysteresis stop + min-off wait.
        self.write("sensor.room", "24.0", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "operating_state": dict(base_op),
        }
        runtime_live = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime_live.async_start()
        await self.settle()
        self.assertFalse(runtime_live.actuator.observed)
        self.assertEqual(runtime_live.decision.state, "IDLE")
        self.assertIsNotNone(runtime_live._minimum_off_until)
        self.assertGreater(runtime_live._minimum_off_until - self.hass.loop.time(), 1700.0)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])
        self.write("sensor.room", "19.0", sample=True)
        await self.settle()
        self.assertEqual(runtime_live.decision.state, "WAIT_MIN_OFF")
        self.assertFalse(runtime_live.actuator.observed)
        await runtime_live._close()

        # 2. Sensor unavailable but fresh persisted temperature is already warm -> does not hold ON, arms min-off.
        self.calls.clear()
        self.write("sensor.room", "unavailable", sample=False)
        self.write("switch.heater", "on", sample=False)
        self.hass.saved["adaptive_floor_heating.room2.runtime"] = {
            "schema_version": 1, "mode": "auto", "target": 23.0, "faults": [], "preset": "home",
            "last_temperature": 24.0, "last_temperature_at": wall_now - 10.0,
            "operating_state": dict(base_op),
        }
        runtime_held_warm = self.make_runtime(Settings(minimum_on_time=0, minimum_off_time=1800, sensor_timeout=900))
        await runtime_held_warm.async_start()
        self.assertEqual(runtime_held_warm.decision.state, "IDLE")
        await self.settle()
        self.assertFalse(runtime_held_warm.actuator.observed)
        self.assertIsNotNone(runtime_held_warm._minimum_off_until)
        self.assertGreater(runtime_held_warm._minimum_off_until - self.hass.loop.time(), 1700.0)
        self.assertEqual([(d, a) for d, a, _ in self.calls], [("switch", "turn_off")])
        self.write("sensor.room", "19.0", sample=True)
        await self.settle()
        self.assertEqual(runtime_held_warm.decision.state, "WAIT_MIN_OFF")
        self.assertFalse(runtime_held_warm.actuator.observed)


if __name__ == "__main__":
    unittest.main()
