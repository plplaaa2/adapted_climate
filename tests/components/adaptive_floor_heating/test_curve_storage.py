"""Verify durable idempotent standards and raw TTL; related: curve_storage.py."""

import sqlite3
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.adaptive_floor_heating.curve_learning import CurveResult, CurveTracker
from custom_components.adaptive_floor_heating.curve_storage import (
    FORECAST_HISTORY_BACKFILL, HEATER_HISTORY_BACKFILL, CurveStore,
)


class CurveStorageTests(unittest.IsolatedAsyncioTestCase):
    # Score new representative snapshots once, preserve independent runtime and legacy errors.
    # Related: runtime.py frozen forecasts and frontend/panel.js cycle comparison.
    async def test_primary_and_runtime_accuracy_survive_reopen_and_duplicate(self):
        start = datetime.now(UTC).timestamp()-7200
        result = CurveResult("primary", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                             "PEAK_CONFIRMED", "BALANCED", start, start+1800, start+2400, start+3000,
                             {i: .1 for i in range(8)}, .4, None,
                             start_temperature=22, off_temperature=23, peak_temperature=23.3)
        comparison = dict(off_at=start+1800, actual_peak=23.3, predictions={"curve": 24.8},
                          errors={"curve": 1.5}, off_model="runtime",
                          primary_forecast=dict(model="hybrid", source="residual_preview", predicted_peak=23.4, generated_at=start+1800),
                          runtime_forecast=dict(model="runtime", source="prediction", predicted_peak=24.8, generated_at=start+1800))
        self.assertTrue((await self.store.save(result, comparison))[0])
        self.assertFalse((await self.store.save(result, comparison))[0])
        legacy = {key: value for key, value in comparison.items() if key not in ("primary_forecast", "runtime_forecast")}
        await self.store.save(replace(result, cycle_id="legacy-primary"), legacy)
        await self.store.open()
        history = await self.store.read_cycles(100, heating_only=True)
        self.assertEqual(history["accuracy"]["count"], 2)
        self.assertAlmostEqual(history["accuracy"]["mean_absolute_error"], .8)
        self.assertAlmostEqual(history["accuracy_by_model"]["hybrid"]["mean_absolute_error"], .1)
        self.assertEqual(history["accuracy_by_model"]["runtime"]["count"], 2)
        self.assertAlmostEqual(history["accuracy_by_model"]["runtime"]["mean_absolute_error"], 1.5)
        rows = {row["id"]: row for row in history["cycles"]}
        self.assertEqual(rows["primary"]["analysis"]["prediction_comparison"], comparison)
        self.assertNotIn("primary_forecast", rows["legacy-primary"]["analysis"]["prediction_comparison"])

    # Preserve original OFF metadata in confirmed comparisons without changing accuracy or legacy data.
    # Related: runtime.py _record_peak_comparison, storage.py and frontend/panel.js exports.
    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_original_stop_metadata_survives_reopen_raw_expiry_and_duplicate(self):
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.peak_prediction import forecast, sample

        start = datetime.now(UTC).timestamp()-7200
        off = start+1800
        peak = forecast([sample(22, 23, 23.5, minutes, 0, off-(i+1)*86400)
                         for i, minutes in enumerate((20, 30, 40))],
                        start=22, temperature=23, minutes=30, outdoor=0, now=off)
        metadata = {"advance_minutes": 3, "decision_target": 23.3, "heating_start_temperature": 22,
                    "peak_forecast": peak,
                    "decision_forecast": {"cycle_id": "stop-metadata", "generated_at": off-2, "forecast": peak}}
        result = CurveResult("stop-metadata", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                             "PEAK_CONFIRMED", "BALANCED", start, off, off+600, off+1200,
                             {i: .1 for i in range(8)}, .4, None,
                             start_temperature=22, off_temperature=23, peak_temperature=23.4,
                             target_peak_temperature=23.3)
        comparison = {"off_at": off, "actual_peak": 23.4, "predictions": {"curve": 23.5},
                      "errors": {"curve": .1}, "off_model": "hybrid", "forecast_kind": "hybrid_v1",
                      **deepcopy(metadata)}
        original = deepcopy(comparison)
        self.assertTrue((await self.store.save(result, comparison))[0])
        self.assertFalse((await self.store.save(result, comparison))[0])
        legacy = replace(result, cycle_id="legacy-stop-metadata")
        self.assertTrue((await self.store.save(legacy, {key: value for key, value in comparison.items()
                                                     if key not in metadata}))[0])
        self.assertEqual(comparison, original)
        for expired in (False, True):
            if expired:
                await self.store.cleanup(now=datetime.fromtimestamp(off+1200, UTC)+timedelta(days=15))
            await self.store.open()
            history = await self.store.read_cycles(100, heating_only=True)
            rows = {row["id"]: row for row in history["cycles"]}
            recorded = rows[result.cycle_id]["analysis"]["prediction_comparison"]
            for key, value in metadata.items():
                self.assertEqual(recorded[key], value)
            old = rows[legacy.cycle_id]["analysis"]["prediction_comparison"]
            self.assertTrue(all(key not in old for key in metadata))
            self.assertEqual(history["accuracy"]["count"], 2)
            self.assertAlmostEqual(history["accuracy"]["mean_absolute_error"], .1)
            self.assertEqual(history["accuracy_by_model"]["hybrid"]["count"], 2)
            if expired:
                self.assertEqual(rows[result.cycle_id]["raw_status"], "expired")

    # Keep same-timestamp diagnostics without duplicates or schema changes. Related: operation_history_storage.py.
    async def test_plan_and_departure_events_merge_and_survive_reopen(self):
        for kind, field in (("off_plan_change", "changes"), ("departure_observation", "events")):
            first = dict(at=100, reason="SUNRISE_REPRICED", before=dict(planned_minutes=65),
                         after=dict(planned_minutes=30))
            second = dict(at=100, reason="TARGET_CHANGED", before=dict(planned_minutes=30), after=None)
            await self.store.save_operation_history([(kind, 100, {field: [first]})])
            await self.store.save_operation_history([(kind, 100, {field: [second]})])
            await self.store.save_operation_history([(kind, 100, {field: [second]})])
            await self.store.open()
            rows = await self.store.read_operation_history(90, 110)
            saved, = [row for row in rows if row["kind"] == kind]
            self.assertEqual(saved["data"][field], [first, second])
            self.assertEqual(saved["at"], 100)

    # Retain review evidence through SQLite reopen and raw expiry. Related: extension_history.py, runtime.py.
    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_extension_reviews_survive_reopen_and_raw_expiry(self):
        from test_extension_history import example_history

        start = datetime.now(UTC).timestamp() - 7200
        history = example_history()
        history.update(cycle_id="extension-cycle", started_at=start)
        result = CurveResult(
            "extension-cycle", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "AUTO", start, start+3060, start+3600, start+3900,
            {0: .1, 1: .1}, .2, None, start_temperature=22.6,
            off_temperature=22.9, peak_temperature=23.5, target_peak_temperature=23.5)
        comparison = dict(off_at=result.off_at, actual_peak=23.5, predictions={"curve": 23.4},
                          errors={"curve": -.1}, off_model="hybrid",
                          off_control=dict(action="extend_plan", extension_history=history))
        await self.store.save(result, comparison)
        interrupted = replace(result, cycle_id="interrupted-extension", invalid_reason="INCOMPLETE_PEAK",
                              end_reason="NEXT_ON_BEFORE_PEAK", peak_at=None, peak_temperature=None)
        await self.store.save(interrupted, dict(off_at=result.off_at, off_snapshot=comparison))
        event = dict(cycle_id=history["cycle_id"], started_at=start, review=history["reviews"][0])
        await self.store.save_operation_history([("off_extension_review", result.off_at, event)])
        await self.store.open()
        events = await self.store.read_operation_history(start, start+4000)
        self.assertEqual(events[0]["data"], event)
        for expired in (False, True):
            if expired:
                await self.store.cleanup(now=datetime.fromtimestamp(start+4000, UTC) + timedelta(days=15))
                await self.store.open()
            rows = {row["id"]: row for row in (await self.store.read_cycles())["cycles"]}
            self.assertEqual(rows[result.cycle_id]["analysis"]["prediction_comparison"]["off_control"]
                             ["extension_history"], history)
            self.assertEqual(rows[interrupted.cycle_id]["analysis"]["off_snapshot"]["off_control"]
                             ["extension_history"], history)
            if expired:
                self.assertEqual(rows[result.cycle_id]["raw_status"], "expired")

    # Pair a real OFF with the same cooling record and restore only accepted data.
    # Related: curve_storage.py, departure_cooling.py.
    async def test_morning_holds_reload_and_reset(self):
        t = datetime.now(UTC).timestamp() - 10000
        tracker = CurveTracker()
        tracker.seed(False, 22, t)
        tracker.switch(True, t, hold_settings={"target_temperature": 23, "cold_tolerance": .5})
        tracker.report_temperature(22.8, t+1800)
        tracker.switch(False, t+1800, response_observed=True, target_peak_temperature=23.5)
        for i, temp in enumerate((23.2, 23.5, 23.4, 23.3, 23.2, 23.1, 23, 22.8, 22.5), 1):
            tracker.report_temperature(temp, t+1800+i*300)
        for result in tracker.take_results():
            self.assertTrue((await self.store.save(result))[0])
        (cycle_id, record), = tracker.take_below_target_cooling()
        await self.store.save_below_target_cooling(cycle_id, record)
        await self.store.open()
        row, = self.store.morning_holds
        self.assertEqual(row["off"], 22.8)
        self.assertEqual(row["peak"], 23.5)
        self.assertEqual(row["below_target_cooling"]["end_reason"], "LOWER_REACHED")
        self.assertTrue(row["cooling"])
        await self.store.reset()
        self.assertFalse(self.store.morning_holds)

    # Verify saving cooling through real tracker and SQLite reload. Related: curve_tracker.py.
    async def test_saving_cooling_before_rise(self):
        t = datetime.now(UTC).timestamp() - 10000
        tracker = CurveTracker()
        tracker.seed(False, 22, t)
        tracker.switch(True, t, hold_settings={"target_temperature": 23, "cold_tolerance": .5})
        tracker.report_temperature(23.6, t+1800)
        tracker.switch(False, t+1800, response_observed=True, sunrise_saving=True,
                       target_peak_temperature=23)
        for i, temp in enumerate((23.5, 23.4, 23.3, 23.2, 23.3), 1):
            tracker.report_temperature(temp, t+1800+i*300)
        result = tracker.take_results()[-1]
        self.assertEqual(result.end_reason, "COOLING_RISE")
        self.assertTrue(all(delta <= 0 for delta in result.buckets.values()))
        self.assertTrue((await self.store.save(result))[0])
        await self.store.open()
        self.assertEqual(set(self.store.model.buckets["COOLING"]), set(result.buckets))
        self.assertFalse(self.store.model.runtime_samples)

    # Curve-only target error survives reopening, including legacy missing targets.
    # Related: curve_learning.py, curve_storage.py.
    async def test_runtime_curve_target_weights_survive_reopen(self):
        start = datetime.now(UTC).timestamp() - 20000
        for index, target in enumerate((21.0, 21.5, 22.5, None)):
            at = start + index * 3000
            result = CurveResult(
                f"weight-{index}", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                "PEAK_CONFIRMED", "AUTO", at, at + 1200, at + 1800, at + 2400,
                {0: .1, 1: .1}, .2, None, start_temperature=20,
                off_temperature=20.8, peak_temperature=21, target_peak_temperature=target,
            )
            await self.store.save(result)
        model = self.store.model
        original = model._runtime_weights(now=start + 20000, curve=True)
        ordinary = model._runtime_weights(now=start + 20000)
        self.assertAlmostEqual(original[0] / ordinary[0], 1)
        self.assertAlmostEqual(model.runtime_curve_weights[model.runtime_samples[1]], .5)
        self.assertAlmostEqual(model.runtime_curve_weights[model.runtime_samples[2]], .1)
        self.assertNotIn(model.runtime_samples[3], model.runtime_curve_weights)
        await self.store.open()
        restored = self.store.model
        for before, after in zip(original, restored._runtime_weights(now=start + 20000, curve=True)):
            self.assertAlmostEqual(before, after)
        for before, after in zip(ordinary, restored._runtime_weights(now=start + 20000)):
            self.assertAlmostEqual(before, after)

    # Keep previously recovered records and markers on reopen; related: curve_storage.py.
    async def test_previously_migrated_learning_is_preserved(self):
        result = CurveResult(
            "recovered", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "AUTO", 100, 1900, 2200, 2500,
            {0: .1, 1: .1}, .2, None, start_temperature=20,
            off_temperature=20.2, peak_temperature=20.4,
        )
        self.assertTrue((await self.store.save(result))[0])
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            payload, = conn.execute("SELECT analysis_json FROM cycles WHERE id=?", ("recovered",)).fetchone()
            analysis = json.loads(payload)
            analysis["peak_timeout_migration"] = {"original": {"quality_reason": "INCOMPLETE_PEAK"}}
            payload = json.dumps(analysis)
            conn.execute("UPDATE cycles SET analysis_json=? WHERE id=?", (payload, "recovered"))
            conn.execute("INSERT INTO schema_meta VALUES (?,?)", ("sunrise_saving_migration_v1", "done"))

        await self.store.open()
        rows = (await self.store.read_cycles())["cycles"]
        self.assertEqual(rows[0]["analysis"]["peak_timeout_migration"], analysis["peak_timeout_migration"])
        self.assertTrue(rows[0]["accepted"])
        self.assertEqual(len(self.store.model.runtime_samples), 1)
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT analysis_json FROM cycles WHERE id=?", ("recovered",)).fetchone()[0], payload)
            self.assertEqual(conn.execute("SELECT value FROM schema_meta WHERE key=?", ("sunrise_saving_migration_v1",)).fetchone()[0], "done")

    # Verify rejected runs retain OFF details without accuracy or feedback. Related: runtime.py, curve_storage.py.
    async def test_unconfirmed_off_history(self):
        start = datetime.now(UTC).timestamp() - 7200
        result = CurveResult(
            "interrupted", "PREDICTIVE_WARM_HEATING", "PREDICTIVE_START", "PREDICTIVE_STOP",
            "NEXT_ON_BEFORE_PEAK", "COMFORT", start, start + 1568, None, start + 5168,
            {0: 0, 1: -.2, 2: -.1, 3: -.1, 4: -.1}, None, "INCOMPLETE_PEAK",
            start_temperature=22.7, off_temperature=22.2)
        snapshot = {"off_at": result.off_at, "predictions": {"curve": 23.05},
                    "off_control": {"reason": "NO_DURATION_BRACKET"}}
        await self.store.save(result, {"off_at": result.off_at, "off_snapshot": snapshot})
        await self.store.open()
        history = await self.store.read_cycles(5, heating_only=True)
        row = history["cycles"][0]
        self.assertFalse(row["accepted"])
        self.assertEqual(row["analysis"]["off_snapshot"], snapshot)
        self.assertNotIn("prediction_comparison", row["analysis"])
        self.assertNotIn("control_feedback", row["analysis"])
        self.assertEqual(history["accuracy"]["count"], 0)

    async def test_sunrise_runtime_retains_confirmed_shortfall_and_excludes_daylight_peak(self):
        start = datetime.now(UTC).timestamp() - 7200
        saving = CurveResult(
            "saving-runtime", "SUNRISE_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "BALANCED", start, start + 1200, start + 1800, start + 2400,
            {0: .1, 1: .1}, None, None, start_temperature=20, off_temperature=20.1,
            peak_temperature=20.3, target_peak_temperature=20.5,
        )
        await self.store.save(saving)
        await self.store.save(replace(saving, cycle_id="daylight-runtime",
                                      sunrise_peak_excess={"sunrise_at": start + 1500}))
        await self.store.open()
        self.assertEqual(self.store.model.runtime_samples, [])
        self.assertEqual(self.store.model.runtime_average_samples, [])
        model = self.store.sunrise_runtime_model
        self.assertEqual(len(model.runtime_samples), 1)
        # Daylight peaks must never enter the fallback. Related: curve_storage.py.
        self.assertEqual([r["minutes"] for r in model.peak_samples], [20])
        self.assertEqual(self.store.model.peak_samples, [])
        self.assertEqual(model.runtime_average_samples, [20])
        self.assertEqual(model.runtime_accepted_cycles, 1)
        await self.store.reset()
        await self.store.open()
        self.assertEqual(self.store.sunrise_runtime_model.runtime_samples, [])
        self.assertEqual(self.store.sunrise_runtime_model.peak_samples, [])
        self.assertEqual(self.store.sunrise_runtime_model.runtime_average_samples, [])

    # The window contains ten admitted records, not ten attempts; related: curve_storage.py.
    async def test_runtime_average_window_keeps_latest_ten_eligible_cycles(self):
        start = datetime.now(UTC).timestamp() - 20 * 86400
        for index, minutes in enumerate([60] * 11 + [10, 36]):
            at = start + index * 86400
            result = CurveResult(
                f"window-{index}", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                "PEAK_CONFIRMED", "AUTO", at, at + minutes * 60,
                at + minutes * 60 + 300, at + minutes * 60 + 900,
                {0: .1, 1: .1}, .2, None, start_temperature=20,
                off_temperature=20.8, peak_temperature=21,
            )
            await self.store.save(result)
        self.assertEqual(self.store.model.runtime_average_samples, [36] + [60] * 9)
        self.assertEqual(self.store.model.runtime_accepted_cycles, 13)

    # Short accepted cycles still train forecasts, but cannot ratchet the durable mean down.
    # Related: curve_storage.py runtime_average and curve_learning.py runtime_shutdown_limits.
    async def test_runtime_average_excludes_short_cycles_and_survives_cleanup_reset(self):
        start = datetime.now(UTC).timestamp() - 40 * 86400
        for index, minutes in enumerate((60, 10, 36)):
            at = start + index * 86400
            result = CurveResult(
                f"average-{index}", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                "PEAK_CONFIRMED", "AUTO", at, at + minutes * 60,
                at + minutes * 60 + 300, at + minutes * 60 + 900,
                {0: .1, 1: .1}, .2, None, start_temperature=20,
                off_temperature=20.8, peak_temperature=21, outdoor_temperature=5,
            )
            self.assertTrue((await self.store.save(result))[0])
            await self.store.save(result)
        self.assertEqual(self.store.model.runtime_average_samples, [36, 60])
        self.assertEqual(len(self.store.model.runtime_samples), 3)
        self.assertEqual(self.store.model.runtime_accepted_cycles, 3)
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT admission_floor,included FROM runtime_average WHERE cycle_id='average-1'"
            ).fetchone(), (36, 0))
        await self.store.cleanup(now=datetime.now(UTC))
        await self.store.open()
        self.assertEqual(self.store.model.runtime_average_samples, [36, 60])
        await self.store.reset()
        await self.store.open()
        self.assertEqual(self.store.model.runtime_average_samples, [])
        self.assertEqual(self.store.model.runtime_accepted_cycles, 0)

    async def test_hold_records_survive_curve_retention_and_reopen(self):
        now = datetime.now(UTC)
        start = (now - timedelta(days=125)).timestamp()
        tracker = CurveTracker()
        tracker.seed(False, 22, start - 1)
        tracker.switch(True, start, outdoor_temperature=5, hold_settings={"target_temperature": 23})
        tracker.report_temperature(23.2, start + 100)
        tracker.switch(False, start + 200, response_observed=True)
        tracker.report_temperature(23.6, start + 300)
        tracker.report_temperature(23.3, start + 600)
        tracker.report_temperature(23.2, start + 900)
        tracker.report_temperature(23, start + 12300, outdoor_temperature=3)
        results = tracker.take_results()
        for result in results:
            await self.store.save(result)
        await self.store.save(results[-1])
        await self.store.cleanup(now=now)
        await self.store.open()
        self.assertEqual((await self.store.read_cycles())["total"], 0)
        page = await self.store.read_heating_holds(10, 0, None)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["rows"][0]["outdoor_end"], 3)
        self.assertEqual(page["rows"][0]["hold_seconds"], 12300)

    # Export the extra evidence with the original hold without adding to the model; related: curve_learning.py.
    async def test_below_target_cooling_attaches_to_original_hold(self):
        start = datetime.now(UTC).timestamp()
        tracker = CurveTracker()
        tracker.seed(False, 22, start - 1)
        tracker.switch(True, start, hold_settings={"target_temperature": 23, "cold_tolerance": .5})
        tracker.report_temperature(23.2, start + 100)
        tracker.switch(False, start + 200, response_observed=True)
        for seconds, temperature in ((300, 23.6), (600, 23.3), (900, 23.2), (1200, 23), (1500, 22.5)):
            tracker.report_temperature(temperature, start + seconds)
        for result in tracker.take_results():
            await self.store.save(result)
        (cycle_id, record), = tracker.take_below_target_cooling()
        learned = dict(self.store.model.buckets["COOLING"])
        await self.store.save_below_target_cooling(cycle_id, record)
        await self.store.save_below_target_cooling(cycle_id, {**record, "end_reason": "NEXT_ON"})
        await self.store.open()
        page = await self.store.read_heating_holds(10, 0, None)
        hold, = page["rows"]
        self.assertEqual(hold["cycle_id"], cycle_id)
        self.assertEqual(hold["hold_seconds"], 1200)
        self.assertEqual(hold["below_target_cooling"]["end_reason"], "LOWER_REACHED")
        self.assertEqual(hold["below_target_cooling"]["samples"][-1]["temperature"], 22.5)
        self.assertEqual(self.store.model.buckets["COOLING"], learned)
        self.assertEqual(self.store.below_bins, {0: [(-.5, None)]})
        await self.store.reset()
        self.assertEqual(self.store.below_bins, {})

    # Retain the ON snapshot independently of the raw cycle TTL. Related: start_learning.py.
    async def test_start_minimum_restore_and_backfill(self):
        now = datetime.now(UTC).timestamp() - 7200
        result = CurveResult(
            "on-test", "PREDICTIVE_WARM_HEATING", "PREDICTIVE_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "BALANCED", now, now+1800, now+2400, now+2700,
            {0: -.1, 1: -.1, 2: 0, 3: .1, 4: .1, 5: .1, 6: .2, 7: .1}, .3, None,
            start_temperature=22.7, off_temperature=22.8, peak_temperature=23.1,
            # Pair only the frozen shadow estimate. Related: start_minimum.py, curve_storage.py.
            start_trace={"cycle_id": "on-test", "trace_id": "trace-1", "confirmation_seconds": 1,
                         "request": {"command": "requested", "enabled": True,
                                     "feedback": {"corrected_minimum": 22.49},
                                     "predicted_minimum": 22.4, "target": 23, "threshold": 22.5,
                                     "temperature": 22.7, "minimum_estimate": {
                                         "status": "hybrid", "predicted_minimum": 22.48}}},
            start_request={"predicted_minimum": 22.4, "threshold": 22.5, "cooling_source": "global",
                           "cooling_basis": "below_target", "response_delay_minutes": 20})
        self.assertTrue((await self.store.save(result))[0])
        self.assertFalse((await self.store.save(result))[0])
        await self.store.open()
        summary = self.store.start_summary
        self.assertEqual(summary["comparisons"], 1)
        self.assertAlmostEqual(summary["mae"], .1)
        self.assertEqual(summary["last"]["actual_minimum"], 22.5)
        self.assertEqual(summary["delay_mae_minutes"], 10)
        self.assertEqual(summary["by_source"]["below_target_global"]["count"], 1)
        self.assertEqual(summary["minimum_shadow"],
                         {"comparisons": 1, "baseline_mae": .1, "candidate_mae": .02})
        # Reopen without double counting. Related: start_feedback.py, curve_storage.py.
        self.assertEqual(summary["feedback_shadow"]["minimum"],
                         {"comparisons": 1, "raw_mae": .02, "corrected_mae": .01})
        self.assertNotIn("_on_deltas", summary["last"])
        self.assertEqual(len(self.store.start_records[0][1]["_on_deltas"]), 6)
        # Match JSON exports through SQLite after reopen. Related: curve_storage.py.
        rows = await self.store.read_operation_history(now, now+3600)
        outcomes = [r["data"] for r in rows if r["kind"] == "on_result"]
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["cycle_id"], "on-test")
        self.assertEqual(outcomes[0]["start_result"]["actual_minimum"], 22.5)
        self.assertEqual(outcomes[0]["start_result"]["minimum_comparison"]["candidate_error"], .02)
        self.assertEqual(outcomes[0]["start_result"]["start_feedback"]["status"], "eligible")
        cycles = await self.store.read_cycles()
        self.assertEqual(cycles["cycles"][0]["analysis"]["start_trace"]["trace_id"], "trace-1")
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE cycles SET analysis_json=json_remove(analysis_json,'$.start_result')")
        await self.store.open()
        self.assertEqual(self.store.start_summary["comparisons"], 0)
        self.assertEqual(self.store.start_records[0][1]["delay_minutes"], 10)
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("DELETE FROM cycle_buckets")
        await self.store.open()
        self.assertEqual(self.store.start_summary["delay_samples"], 1)
        await self.store.reset()
        self.assertEqual(self.store.start_records, [])

    # Compare two candidates on the same accepted observations. Related: start_learning.py, runtime.py.
    # Confirm threshold misses without counting a comparison. Related: curve_storage.py, start_learning.py.
    async def test_threshold_start_evidence_is_not_a_prediction(self):
        now = datetime.now(UTC).timestamp() - 7200
        result = CurveResult(
            "threshold", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "BALANCED", now, now+1800, now+2400, now+2700,
            {0: -.1, 1: -.1, 2: 0, 3: .1, 4: .1, 5: .1, 6: .2, 7: .1}, .3, None,
            start_temperature=22.5, off_temperature=22.6, peak_temperature=22.9,
            start_trace={"cycle_id": "threshold", "trace_id": "prior", "confirmation_seconds": 1,
                         "request": {"enabled": True, "command": "requested",
                                     "threshold": 22.5, "target": 23, "temperature": 22.5,
                                     "temperature_slope": -.4, "off_minutes": 120, "outdoor_temperature": 4,
                                     "delay_estimate": {"source": "weather", "baseline_minutes": 19,
                                                        "estimated_minutes": 12}},
                         "last_forecast": {"predicted_minimum": 22.6}})
        self.assertTrue((await self.store.save(result))[0])
        row = (await self.store.read_cycles())["cycles"][0]
        self.assertEqual(row["analysis"]["start_result"]["lower_shortfall"], .2)
        self.assertEqual(row["analysis"]["start_result"]["start_feedback"]["shortfall"], .2)
        self.assertEqual(row["analysis"]["start_result"]["delay_comparison"],
                         {"baseline_error_minutes": -9, "candidate_error_minutes": -2})
        await self.store.open()
        self.assertEqual(self.store.start_records[0][1]["delay_context"],
                         {"gap": .5, "group": "maintenance", "slope": -.4, "off_minutes": 120, "outdoor": 4})
        self.assertEqual(self.store.start_summary["delay_shadow"],
                         {"context_samples": 1, "comparisons": 1, "baseline_mae_minutes": 9,
                          "candidate_mae_minutes": 2})
        self.assertNotIn("minimum_error", row["analysis"]["start_result"])
        self.assertEqual(self.store.start_summary["comparisons"], 0)

    # Keep recovery, future data and missing measurements distinct. Related: start_learning.py.
    def test_conditional_start_delay(self):
        from custom_components.adaptive_floor_heating.start_learning import (
            _stored_context, compare_delay, delay_context, delay_errors)
        live = delay_context(23, 22.5, 22.5, 3, -.5, 120)
        self.assertEqual(live["group"], "maintenance")
        recovery = delay_context(23, 21, 22.5, 3, -.5, 120)
        self.assertEqual(recovery["group"], "recovery")
        self.assertIsNone(_stored_context({}, {}, 22.5, 3))
        old = _stored_context({}, {"target_temperature": 23, "cold_tolerance": .5}, 22.5, 3)
        self.assertIsNone(old["slope"])
        self.assertIsNone(old["off_minutes"])
        def sample(minutes, context=live, stamp=100):
            return stamp, {"delay_minutes": minutes, "delay_context": context}
        records = [sample(0), sample(30), sample(30), sample(0, recovery), sample(5, stamp=201)]
        result = compare_delay(records, 200, live, 18)
        self.assertEqual(result["source"], "weather")
        self.assertEqual(result["baseline_minutes"], 18)
        self.assertEqual(result["sample_count"], 3)
        self.assertEqual(result["zero_samples"], 1)
        self.assertEqual(result["estimated_minutes"], 20)
        self.assertEqual(result["context"], live)
        for key, value in (("slope", -2), ("off_minutes", 600), ("gap", .1), ("outdoor", 7)):
            changed = [sample(0, dict(live, **{key: value})), sample(30), sample(30)]
            self.assertGreater(compare_delay(changed, 200, live, 18)["estimated_minutes"], 20)
        self.assertEqual(compare_delay(records, 200, dict(live, outdoor=None), 18)["source"], "gap")
        for context, reason in ((None, "missing_context"), (recovery, "insufficient_matches"),
                                (dict(live, outdoor=15), "insufficient_weather_matches")):
            result = compare_delay(records, 200, context, 18)
            self.assertEqual(result["estimated_minutes"], 18)
            self.assertEqual(result["source"], "fallback")
            self.assertEqual(result["reason"], reason)
            self.assertIsNone(delay_errors({"delay_estimate": result}, 30))
        self.assertEqual(compare_delay([sample(0)] * 3, 200, live, 18)["estimated_minutes"], 5)

    # Verify bounded history, context isolation and last valid estimate. Related: start_learning.py.
    def test_start_trace_threshold_fallback(self):
        from custom_components.adaptive_floor_heating.start_learning import StartTrace
        trace = StartTrace()
        row = dict(at=100, preset="home", target=23, threshold=22.5, enabled=True,
                   command="none", status="waiting", predicted_minimum=22.55)
        self.assertTrue(trace.observe(dict(row)))
        self.assertFalse(trace.observe(dict(row, at=110, predicted_minimum=22.53)))
        for i in range(15):
            trace.observe(dict(row, at=120+i, command="buffered", reason=str(i)))
        trace.observe(dict(row, at=140, command="requested", predicted_minimum=None))
        saved = trace.confirmed("cycle", "THRESHOLD_START", 142)
        self.assertEqual(saved["last_forecast"]["predicted_minimum"], 22.55)
        self.assertEqual(saved["confirmation_seconds"], 2)
        self.assertEqual(len(saved["decisions"]), 12)
        trace.observe(dict(row, target=24, threshold=23.5, at=145, predicted_minimum=None))
        self.assertIsNone(trace.forecast)
        self.assertIsNone(trace.confirmed("other", "THRESHOLD_START", 150))

    def test_start_timing_requires_confirmed_rebound(self):
        from custom_components.adaptive_floor_heating.start_learning import start_result
        self.assertFalse(start_result(22, 15, enumerate([-.1, .1, 0])))
        self.assertFalse(start_result(22, 15, [(0, -.1), (2, .1), (3, 0), (4, 0)]))
        record = start_result(22, 12, enumerate([-.1, 0, -.1, .1, 0, .1]))
        self.assertEqual((record["delay_minutes"], record["minimum_phase"]), (15, "after_off"))
        self.assertEqual(record["rebound_phase"], "after_off")
        self.assertEqual(start_result(21.70000076, 20, enumerate([0, .1, 0, 0]))["delay_minutes"], 0)

    def test_start_cooling_weather_and_gaps(self):
        from custom_components.adaptive_floor_heating.start_learning import below_prediction, cooling_bins
        rows = [(-.1, 5)] * 4 + [(-.2, 6.5), (-.4, 10.1)]
        bins = {0: rows, 1: rows}
        self.assertIsNone(below_prediction(bins, 1, 10, 5))
        result = below_prediction(bins, 0, 10, 5)
        self.assertEqual(result["outdoor_radius"], 1.5)
        # Two intervals, four exact matches and one 1.5 C away. Related: start_learning.py.
        from math import exp
        weight = exp(-.5 * (1.5 / 5) ** 2)
        self.assertAlmostEqual(result["cooling_delta"], 2 * (-.4 - .2 * weight) / (4 + weight))
        bins[1] = [(-.2, None)] * 3
        self.assertEqual(below_prediction(bins, 0, 10, 5)["cooling_source"], "global")
        self.assertEqual(below_prediction(bins, 0, 10, None)["outdoor_correction"], 0)
        bins[1] = [(-.9, 5)]*3 + [(0, 11)]*10
        self.assertAlmostEqual(below_prediction(bins, 5, 5, 5)["outdoor_correction"], -.3)
        hold = {"completed": True, "below_target_cooling": {"end_reason": "NEXT_ON", "samples": [
            {"seconds": 0, "temperature": 22}, {"seconds": 600, "temperature": 21.8}]}}
        self.assertEqual(cooling_bins([hold]), {})

    # Quarantine a late peak through migration and admit it only after independent corroboration.
    async def test_control_learning_hold_survives_reopen_and_requires_repeated_late_peaks(self):
        cycle = CurveResult(
            "late", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "BALANCED", 100, 1700, 13640, 14000,
            {0: 0, 1: .1}, 1.1, None, start_temperature=22.5, off_temperature=22.5,
            peak_temperature=23.6, outdoor_temperature=5.4,
        )
        comparison = {"off_at": cycle.off_at, "actual_peak": 23.6, "off_model": "hybrid",
                      "predictions": {"curve": 24}, "errors": {"curve": .4}}
        self.assertTrue((await self.store.save(cycle, comparison))[0])
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE schema_meta SET value='13' WHERE key='version'")
            conn.execute("ALTER TABLE cycles DROP COLUMN control_learning_hold")
        await self.store.open()
        row = (await self.store.read_cycles())["cycles"][0]
        self.assertEqual(row["control_learning_hold"], "UNSUPPORTED_LATE_PEAK")
        self.assertEqual(row["peak_temperature"], 23.6)
        self.assertEqual(self.store.model.peak_samples, [])
        self.assertEqual(self.store.model.runtime_samples, [])
        self.assertEqual(self.store.control_feedback, [])
        for index in (1, 2):
            shift = index * 86400
            await self.store.save(replace(cycle, cycle_id=f"late-{index}", started_at=cycle.started_at + shift,
                                          off_at=cycle.off_at + shift, peak_at=cycle.peak_at + shift,
                                          ended_at=cycle.ended_at + shift))
            self.assertEqual(len(self.store.model.peak_samples), 0 if index == 1 else 3)
        await self.store.open()
        self.assertEqual(len(self.store.model.runtime_samples), 3)
        self.assertEqual(self.store.control_feedback, [comparison])

    async def test_off_long_term_requires_distinct_matching_cycles(self):
        base = CurveResult("season", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                           "PEAK_CONFIRMED", "AUTO", 100, 2200, 4000, 5000,
                           {0: 0, 1: .1}, .6, None, start_temperature=22,
                           off_temperature=22.5, peak_temperature=23.1, outdoor_temperature=-2,
                           outdoor_mean=2, outdoor_end=-2)
        for index in range(6):
            await self.store.save(replace(base, cycle_id=f"duplicate-{index}"))
        self.assertEqual(self.store.model.hybrid_residual_memory["-5"].long_term, {})
        for index in range(1, 7):
            shift = index * 86400
            await self.store.save(replace(base, cycle_id=f"independent-{index}",
                                          started_at=base.started_at+shift, off_at=base.off_at+shift,
                                          peak_at=base.peak_at+shift, ended_at=base.ended_at+shift))
        await self.store.open()
        self.assertIn(7, self.store.model.hybrid_residual_memory["-5"].long_term)
        self.assertIn(7, self.store.model.runtime_rise_memory["0"].long_term)

    # Keep weather diagnostics intact through SQLite/API reads and preserve legacy omissions.
    # Related: solar_observation.py, curve_api.py, departure_cooling.py.
    async def test_solar_weather_patterns_survive_reopen_with_legacy_records(self):
        from custom_components.adaptive_floor_heating.solar_observation import SolarGainObservation

        observation = SolarGainObservation(datetime.now(UTC).timestamp() - 7200)
        states = ("sunny", "cloudy", "rainy", "snowy", "unknown", "unavailable", None) * 2
        for i, state in enumerate(states):
            sunny = None if state in (None, "unknown", "unavailable") else int(state == "sunny")
            observation.sample(observation.starts_at + i * 300, 22 if i == 0 else 22.2, 10,
                               sunny, weather_state=state, outdoor_temperature=3)
        modern = observation.result(observation.window_ended_at, "AUTO", "home")
        legacy_samples = [{key: value for key, value in sample.items()
                           if key not in ("weather_state", "weather_pattern")}
                          for sample in modern.solar_samples]
        legacy = replace(modern, cycle_id="solar-legacy", solar_samples=legacy_samples)
        self.assertTrue((await self.store.save(modern))[0])
        self.assertTrue((await self.store.save(legacy))[0])
        await self.store.open()
        rows = {row["id"]: row for row in (await self.store.read_cycles(curve_type="SOLAR_GAIN"))["cycles"]}
        self.assertEqual(rows[modern.cycle_id]["analysis"]["solar_samples"], modern.solar_samples)
        self.assertEqual(rows[legacy.cycle_id]["analysis"]["solar_samples"], legacy_samples)
        self.assertTrue(any(row["solar_samples"] == modern.solar_samples for row in self.store.solar_history))
        self.assertTrue(any(row["solar_samples"] == legacy_samples for row in self.store.solar_history))
        self.assertEqual(self.store.model.runtime_samples, [])
        self.assertEqual(self.store.model.peak_samples, [])

    async def test_sunrise_learning_survives_reopen_without_entering_control_training(self):
        tracker = CurveTracker()
        tracker.seed(False, 22.5, 0)
        tracker.switch(True, 60)
        tracker.report_temperature(22.65, 360)
        tracker.report_temperature(22.8, 660)
        tracker.switch(False, 960, off_reason="PREDICTIVE_STOP",
                       target_peak_temperature=23, sunrise_saving=True)
        tracker.report_temperature(23.05, 1260)
        tracker.report_temperature(22.9, 1560)
        tracker.report_temperature(22.75, 1860)
        original, saving = tracker.take_results()
        self.assertEqual(saving.curve_type, "SUNRISE_HEATING")
        self.assertAlmostEqual(saving.residual_rise, .25)
        self.assertEqual((await self.store.save(original))[1], "SUNRISE_SAVING")
        self.assertTrue((await self.store.save(saving))[0])
        from custom_components.adaptive_floor_heating.curve_learning import SolarGainObservation
        solar = SolarGainObservation(2000)
        for i, temp in enumerate((22, 22.2, 22.5, 22.35, 22.2) + (22.2,) * 10):
            confirmed = solar.sample(solar.starts_at + i * 300, temp, 5 + i, 1)
            if confirmed:
                break
        self.assertTrue(confirmed)
        solar.sample(solar.starts_at + 14 * 300, 22.2, 19, 0)
        self.assertTrue((await self.store.save(solar.result(9800, "auto", "home")))[0])
        await self.store.open()
        self.assertEqual(self.store.model.runtime_samples, [])
        self.assertEqual(self.store.model.peak_samples, [])
        self.assertEqual(self.store.model.shortfall_samples, [])
        self.assertEqual(self.store.model.runtime_accepted_cycles, 0)
        self.assertEqual(self.store.model.residual["SUNRISE_HEATING"][1], 1)
        for kind in ("SOLAR_GAIN", "SUNRISE_HEATING"):
            self.assertEqual(self.store.model.accepted[kind], 1)
        row, = (await self.store.read_cycles(curve_type="SOLAR_GAIN"))["cycles"]
        self.assertEqual(len(row["analysis"]["solar_samples"]), 14)
        self.assertEqual(self.store.solar_history[0]["solar_observation"], row["analysis"]["solar_observation"])
        self.assertEqual(len(row["buckets"]), 12)

    # Exercise all persisted learning paths, including rebuilding samples on reopen; related: runtime.py.
    async def test_sunrise_round_is_recorded_without_changing_shared_learning(self):
        ordinary = CurveResult("ordinary", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
                               "PEAK_CONFIRMED", "BALANCED", 100, 1900, 3700, 4000,
                               {0: 0, 1: .1}, 1.0, None, start_temperature=20,
                               off_temperature=20.2, peak_temperature=21.2, target_peak_temperature=21.2)
        ordinary_cooling = replace(ordinary, curve_type="COOLING", residual_rise=None,
                                   buckets={0: -.1, 1: -.1}, cooling_outdoor_groups={0: "NORMAL"})
        self.assertTrue((await self.store.save(ordinary))[0])
        self.assertTrue((await self.store.save(ordinary_cooling))[0])
        # Later sunlight updates the stored diagnostic without changing the admitted peak.
        excess = {"threshold": .5, "predicted_peak": 21.2, "sunrise_at": 4100,
                  "first_at": 4300, "first_temperature": 21.7, "maximum_excess": .5}
        await self.store.update_sunrise_excess(ordinary.cycle_id, ordinary.curve_type, excess)
        records = await self.store.read_cycles()
        saved = next(row for row in records["cycles"] if row["curve_type"] == "WARM_HEATING")
        self.assertTrue(saved["accepted"])
        self.assertEqual(saved["analysis"]["sunrise_peak_excess"], excess)
        saving = replace(ordinary, cycle_id="saving", target_peak_temperature=21.3, sunrise_saving=True,
                         sunrise_prediction={"off_model": "hybrid", "predicted_peak": 21.3})
        cooling = replace(saving, curve_type="COOLING", end_reason="SUNRISE_COOLING_TARGET",
                          residual_rise=None, buckets={0: -.4, 1: -.4}, cooling_outdoor_groups={0: "NORMAL"})
        comparison = {"off_at": saving.off_at, "actual_peak": 21.2, "off_model": "hybrid",
                      "predictions": {"curve": 21.3}, "errors": {"curve": .1}}
        model = self.store.model
        before = {kind: memory.dump() for kind, memory in model.memory.items()}
        for result in (saving, cooling):
            self.assertEqual(await self.store.save(result, comparison), (False, "SUNRISE_SAVING"))
        self.assertEqual({kind: memory.dump() for kind, memory in self.store.model.memory.items()}, before)
        self.assertEqual(len(self.store.model.peak_samples), 1)
        self.assertEqual(len(self.store.model.runtime_samples), 1)
        self.assertEqual(self.store.model.shortfall_samples, [])
        await self.store.open()
        self.assertEqual(len(self.store.model.peak_samples), 1)
        self.assertEqual(len(self.store.model.runtime_samples), 1)
        self.assertEqual(self.store.model.shortfall_samples, [])
        self.assertEqual({kind: memory.dump() for kind, memory in self.store.model.memory.items()}, before)
        records = await self.store.read_cycles()
        self.assertEqual(records["accuracy"]["count"], 0)
        rows = {row["curve_type"]: row for row in records["cycles"] if row["id"] == "saving"}
        self.assertEqual(rows["WARM_HEATING"]["analysis"]["sunrise_prediction"], saving.sunrise_prediction)
        self.assertEqual(rows["WARM_HEATING"]["heating_outcome"], "missed")
        self.assertEqual(rows["COOLING"]["end_reason"], "SUNRISE_COOLING_TARGET")
        self.assertTrue(rows["COOLING"]["analysis"]["sunrise_saving"])

    # Upgrade real schema-8 columns in place and retain the distinct incomplete failure outcome.
    async def test_schema_eight_keeps_legacy_samples_and_restores_outcomes(self):
        legacy = CurveResult('legacy-eight', 'WARM_HEATING', 'THRESHOLD_START', 'PREDICTIVE_STOP',
                             'PEAK_CONFIRMED', 'ECO', 100, 1900, 3700, 4000, {0: 0, 1: .1}, .5,
                             None, start_temperature=22.5, off_temperature=22.5, peak_temperature=23)
        await self.store.save(legacy)
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            for column in ('target_peak_temperature', 'observed_peak_temperature', 'heating_outcome', 'outcome_weight'):
                conn.execute(f"ALTER TABLE cycles DROP COLUMN {column}")
            conn.execute("UPDATE schema_meta SET value='8'")
        await self.store.open()
        row = (await self.store.read_cycles(5))['cycles'][0]
        self.assertIsNone(row['target_peak_temperature'])
        self.assertIsNone(row['outcome_weight'])
        self.assertEqual(len(self.store.model.runtime_samples), 1)
        await self.store.save(replace(legacy, cycle_id='missed', target_peak_temperature=23.5,
                                      observed_peak_temperature=23, outdoor_temperature=7))
        tracker = CurveTracker()
        tracker.seed(False, 22.5, 5000)
        tracker.switch(True, 5000, start_reason='THRESHOLD_START', outdoor_temperature=7)
        tracker.switch(False, 5960, off_reason='PREDICTIVE_STOP', target_peak_temperature=23.5)
        tracker.report_temperature(22.6, 6560)
        tracker.report_temperature(22.5, 7160)
        tracker.switch(True, 7760, start_reason='THRESHOLD_START', target_peak_temperature=23.5)
        failure, = tracker.take_results()
        await self.store.save(failure)
        await self.store.save(failure)
        await self.store.open()
        rows = {x['id']: x for x in (await self.store.read_cycles(5))['cycles']}
        self.assertEqual(rows['missed']['outcome_weight'], .5)
        self.assertEqual(rows[failure.cycle_id]['heating_outcome'], 'restarted_below_target')
        self.assertEqual(rows[failure.cycle_id]['observed_peak_temperature'], 22.6)
        self.assertIsNone(rows[failure.cycle_id]['peak_temperature'])
        self.assertEqual(len(self.store.model.shortfall_samples), 2)
        self.assertEqual(self.store.model.shortfall_minimum(22.5, 23.5, 7, 8000), 35)
        self.assertEqual(self.store.model.shortfall_minimum(22.5, 24.5, 7, 8000), 0)

    # Upgrade existing installations without inventing past accuracy; related: curve_storage.py schema 8.
    async def test_schema_seven_adds_empty_accuracy_totals_without_rewriting_cycles(self):
        result = CurveResult('legacy-seven', 'WARM_HEATING', 'THRESHOLD_START', 'TARGET_REACHED',
                             'PEAK_CONFIRMED', 'BALANCED', 100, 1900, 3700, 4000,
                             {0: 0, 1: .1}, 1.0, None)
        await self.store.save(result)
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("DROP TABLE prediction_accuracy")
            conn.execute("UPDATE schema_meta SET value='7' WHERE key='version'")
        await self.store.open()
        response = await self.store.read_cycles(5, heating_only=True)
        self.assertEqual(response['cycles'][0]['id'], 'legacy-seven')
        self.assertNotIn('prediction_comparison', response['cycles'][0]['analysis'])
        self.assertEqual(response['accuracy'], {'count': 0, 'mean_absolute_error': None})

    async def test_schema_twenty_reopens_without_removing_learning(self):
        result = CurveResult("existing", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
                             "PEAK_CONFIRMED", "BALANCED", 100, 1900, 3700, 4000,
                             {0: 0, 1: .1}, 1.0, None)
        self.assertTrue((await self.store.save(result))[0])
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("ALTER TABLE cycles ADD COLUMN manual_excluded INTEGER NOT NULL DEFAULT 0")
        await self.store.open()
        response = await self.store.read_cycles(5, heating_only=True)
        self.assertEqual([row["id"] for row in response["cycles"]], ["existing"])
        self.assertEqual(self.store.model.residual["WARM_HEATING"], (1.0, 1))

    # Verify held misses remain independent of ordinary learning; related: curve_learning.py, curve_storage.py.
    async def test_held_shortfall_requires_two_confirmed_misses(self):
        first = CurveResult(
            "held-first", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "COMFORT", 100, 2350, 3600, 4000,
            {0: 0, 1: .1}, .7, None, start_temperature=22.7, off_temperature=22.5,
            peak_temperature=23.2, target_peak_temperature=23.5, outdoor_mean=5.3,
        )
        second = replace(
            first, cycle_id="held-second", started_at=5000, off_at=7394, peak_at=8000,
            ended_at=9000, peak_temperature=23.3, target_peak_temperature=23.0,
        )
        with patch("custom_components.adaptive_floor_heating.peak_prediction.control_hold",
                   return_value="INCONSISTENT_RESIDUAL"):
            await self.store.save(first)
            await self.store.save(replace(first, cycle_id="held-first-duplicate"))
            await self.store.save(second)
            self.assertEqual(self.store.model.shortfall_minimum(22.7, 23.5, 5.3, 10000), 0)
            await self.store.save(replace(second, cycle_id="held-second-undershoot", target_peak_temperature=23.5))
            self.assertEqual(self.store.model.shortfall_minimum(22.7, 23.5, 5.3, 10000, started_at=8500), 0)
            # Cross a legacy 5 C boundary, but never exceed the radius. Related: outdoor_learning.py.
            self.assertAlmostEqual(self.store.model.shortfall_minimum(22.7, 23.5, 4.9, 10000), 44.9)
            self.assertEqual(self.store.model.shortfall_minimum(22.7, 23.5, .2, 10000), 0)
            self.assertAlmostEqual(self.store.model.shortfall_minimum(22.7, 23.5, 5.3, 10000), 44.9)
            await self.store.open()
            self.assertAlmostEqual(self.store.model.shortfall_minimum(22.7, 23.5, 5.3, 10000), 44.9)
            self.assertEqual(self.store.model.shortfall_samples, [])
            self.assertEqual(self.store.model.runtime_samples, [])

    # Cover repeated stop evidence, raw retention, and idempotent restoration; related: curve_learning.py, runtime.py.
    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_retained_stop_outcomes_relax_only_one_shortfall(self):
        start = 100
        base = CurveResult(
            "single-shortfall", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "COMFORT", start, start + 3600, start + 5400, start + 6000,
            {0: 0, 1: .1}, .7, None, start_temperature=22.5, off_temperature=22.6,
            peak_temperature=23.3, target_peak_temperature=23.5, outdoor_mean=7,
        )

        def shifted(cycle_id, shift, peak):
            return replace(base, cycle_id=cycle_id, started_at=base.started_at + shift,
                           off_at=base.off_at + shift, peak_at=base.peak_at + shift,
                           ended_at=base.ended_at + shift, peak_temperature=peak,
                           off_temperature=peak - .7)

        over1 = shifted("over-one", 7000, 23.8)
        over2 = shifted("over-two", 14000, 23.7)
        await self.store.save(base)
        await self.store.save(over1, {"off_at": over1.off_at, "actual_peak": over1.peak_temperature,
                                      "off_model": "runtime", "off_control": {
                                          "action": "plan_off", "reserved_runtime_shutdown_limits": {
                                              "planned_by": "shortfall"}}})
        await self.store.save(over2)
        await self.store.save(over2)
        for reload in (False, True):
            if reload:
                await self.store.cleanup(now=datetime.fromtimestamp(21000, UTC) + timedelta(days=15))
                await self.store.open()
            with self.subTest(reload=reload):
                model = self.store.model
                self.assertEqual(model.shortfall_minimum(22.5, 23.5, 7, 23000, started_at=13900), 65)
                self.assertEqual(model.shortfall_minimum(22.5, 23.5, 7, 23000, started_at=21000), 63)
                self.assertEqual(model.shortfall_minimum(22.5, 23.5, 7, 23000), 65)
        within = shifted("within", 21000, 23.6000003814697)
        unknown = replace(shifted("unknown", 28000, 23.7), target_peak_temperature=None)
        await self.store.save(within)
        await self.store.save(unknown)
        self.assertEqual(self.store.model.shortfall_minimum(22.5, 23.5, 7, 36000, started_at=35000), 65)
        history = await self.store.read_cycles(1, heating_only=True)
        self.assertIsNone(history["cycles"][0]["stop_target_error"])
        self.assertEqual(history["stop_accuracy"],
                         {"overshoot": 2, "within": 1, "undershoot": 1, "mean_overshoot": .25})
        rows = {row["id"]: row for row in (await self.store.read_cycles())["cycles"]}
        self.assertEqual(rows["over-one"]["raw_status"], "expired")
        self.assertAlmostEqual(rows["over-one"]["stop_target_error"], .3)
        self.assertEqual(rows["within"]["stop_target_outcome"], "within")

    # Accuracy totals outlive the visible five rounds and raw TTL; related: runtime.py, curve_api.py.
    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_prediction_history_and_all_time_absolute_error_are_durable(self):
        base = CurveResult('forecast', 'WARM_HEATING', 'THRESHOLD_START', 'TARGET_REACHED',
                           'PEAK_CONFIRMED', 'BALANCED', 100, 1900, 3700, 4000,
                           {0: 0, 1: .1}, 1.0, None, start_temperature=20,
                           off_temperature=20.2, peak_temperature=21.2)
        for index, delta in enumerate((.2, -.4, .6, -.8, 1.0, -1.2)):
            result = replace(base, cycle_id=f'forecast-{index}', started_at=100+index*5000,
                             off_at=1900+index*5000, peak_at=3700+index*5000, ended_at=4000+index*5000)
            comparison = {"off_at": result.off_at, "actual_peak": 21.2,
                          "off_model": ("runtime", "additive", "hybrid")[index % 3],
                          "predictions": {"curve": 21.2+delta}, "errors": {"curve": delta}}
            if index == 5:
                comparison["hybrid_summary_peak"] = 21.4
                comparison["off_control"] = {"action": "early_off", "reason": None, "comparable_cycles": 3,
                                             "planned_minutes": 35, "forecast_available": True}
            await self.store.save(result, comparison)
            # Duplicate writes must not change the frozen forecast or cumulative counters.
            await self.store.save(result, {**comparison, "predictions": {"curve": 99}})
        missing = replace(base, cycle_id='missing', ended_at=40001)
        accepted, _ = await self.store.save(missing, {
            "off_at": missing.off_at, "actual_peak": 21.2, "predictions": {}, "errors": {},
            "off_control": {"action": "base_control", "reason": "INSUFFICIENT_HYBRID_EVIDENCE",
                            "comparable_cycles": 0, "planned_minutes": None, "forecast_available": False},
        })
        self.assertTrue(accepted)
        await self.store.save(replace(base, cycle_id='wrong-round', ended_at=40002),
                              {"off_at": 9999, "actual_peak": 21.2, "predictions": {"curve": 99}})
        await self.store.save(replace(base, cycle_id='cooling', curve_type='COOLING', ended_at=40003))
        await self.store.cleanup(now=datetime.fromtimestamp(40003, UTC) + timedelta(days=15))
        await self.store.open()
        response = await self.store.read_cycles(5, heating_only=True)
        self.assertEqual(len(response['cycles']), 5)
        self.assertNotIn('COOLING', [cycle['curve_type'] for cycle in response['cycles']])
        self.assertEqual(response['accuracy']['count'], 6)
        self.assertEqual(response['residual_coverage'], {'predicted': 1, 'withheld': 1})
        self.assertAlmostEqual(response['accuracy']['mean_absolute_error'], .7)
        self.assertEqual({key: stats['count'] for key, stats in response['accuracy_by_model'].items()},
                         {'runtime': 2, 'additive': 2, 'hybrid': 2})
        self.assertAlmostEqual(response['accuracy_by_model']['hybrid']['mean_absolute_error'], .9)
        paired = response['hybrid_summary_accuracy']
        self.assertEqual(paired['hybrid_summary']['count'], 1)
        self.assertAlmostEqual(paired['hybrid_summary']['mean_absolute_error'], .2)
        self.assertAlmostEqual(paired['hybrid_paired']['mean_absolute_error'], 1.2)
        self.assertNotIn('prediction_comparison', response['cycles'][0]['analysis'])
        frozen = next(cycle for cycle in response['cycles'] if cycle['id'] == 'forecast-5')
        self.assertAlmostEqual(frozen['analysis']['prediction_comparison']['predictions']['curve'], 20)
        self.assertEqual(frozen['raw_status'], 'expired')
        with self.assertRaises(ValueError):
            await self.store.read_cycles(5, heating_only='true')

    async def test_heating_metrics_use_recent_comparisons_and_restore_after_reload(self):
        base = CurveResult("metrics", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
                           "PEAK_CONFIRMED", "BALANCED", 100, 1900, 3700, 4000,
                           {0: 0, 1: .1}, 1.0, None, start_temperature=20,
                           off_temperature=20.2, peak_temperature=21.2)
        for index in range(12):
            start = 100 + index * 5000
            result = replace(base, cycle_id=f"metric-{index}", started_at=start,
                             off_at=start + (30 + index) * 60, peak_at=start + 3700,
                             ended_at=start + 4000)
            comparison = None
            if index < 11:
                delta = 0.3 if index in (0, 10) else -0.5
                comparison = {"off_at": result.off_at, "actual_peak": 21.2,
                              "predictions": {"curve": 21.2 + delta}}
            await self.store.save(result, comparison)
            if index == 10:
                self.assertAlmostEqual(self.store.heating_metrics["last_peak_error"], .3)
        metrics = self.store.heating_metrics
        self.assertEqual(metrics["last_heating_duration"], 41)
        self.assertEqual(metrics["average_heating_duration"], 36.5)
        self.assertEqual(metrics["duration_count"], 10)
        self.assertIsNone(metrics["last_peak_error"])
        self.assertEqual(metrics["comparison_count"], 10)
        self.assertAlmostEqual(metrics["mean_absolute_peak_error"], .48)
        self.assertEqual(metrics["peak_prediction_accuracy"], 10)
        await self.store.open()
        self.assertEqual(self.store.heating_metrics, metrics)
        await self.store.reset()
        self.assertEqual(self.store.heating_metrics, {})

    # New additive features reuse committed metadata and ignore duplicate/rejected records; related: peak_prediction.py.
    async def test_additive_samples_survive_reopen_without_duplicate_learning(self):
        result = CurveResult('sum', 'WARM_HEATING', 'THRESHOLD_START', 'TARGET_REACHED',
                             'PEAK_CONFIRMED', 'BALANCED', 100, 1900, 3700, 4000,
                             {0: 0, 1: .1}, 1.0, None, start_temperature=20,
                             off_temperature=20.2, peak_temperature=21.2, outdoor_temperature=-10)
        self.assertTrue((await self.store.save(result))[0])
        await self.store.save(result)
        self.assertEqual(len(self.store.model.peak_samples), 1)
        reopened = CurveStore(SimpleNamespace(config=SimpleNamespace(
            path=lambda *parts: str(Path(self.folder.name).joinpath(*parts)))), 'entry-one')
        await reopened.open()
        self.assertAlmostEqual(reopened.model.peak_samples[0]['minutes'], 30, places=5)
        self.assertIsNone(reopened.model.peak_samples[0]["outdoor"])
        cycle = (await reopened.read_cycles())["cycles"][0]
        self.assertEqual(cycle["outdoor_temperature"], -10)
        self.assertIsNone(cycle["outdoor_mean"])
        self.assertIsNone(cycle["outdoor_end"])

    # Schema 3 memory and schema 4 delayed profiles must coexist; related: curve_memory.py.
    async def test_delayed_profiles_survive_schema_three_migration_and_raw_cleanup(self):
        from custom_components.adaptive_floor_heating.curve_memory import CURRENT_MAX_AGE
        legacy = CurveResult(
            "legacy", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 0, 1800, 3600, 3900,
            {0: 0, 1: 0.1}, 0.6, None,
            off_profile={"duration": 30, "slope": 0.8, "rise": 0.6, "points": [[0, 0], [30, 0.6]]},
        )
        await self.store.save(legacy)
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE schema_meta SET value='3' WHERE key='version'")
        await self.store.open()
        self.assertEqual(self.store.model.off_profiles["WARM_HEATING"][0], legacy.off_profile)
        context = {"start_temperature": 24, "on_delta": 0, "pre_slope": -0.1, "off_minutes": 240}
        delayed = replace(legacy, off_at=1800, peak_at=7800, ended_at=8400, residual_rise=0.7,
                          off_profile={"duration": 30, "slope": 0, "rise": 0.7,
                                       "points": [[0, 0], [10, -0.1], [30, 0], [100, 0.7]], "context": context})
        for i in range(8):
            self.assertTrue((await self.store.save(replace(delayed, cycle_id=f"delayed-{i}")))[0])
        await self.store.cleanup()
        await self.store.open()
        prediction = self.store.model.predict_off_response(
            "WARM_HEATING", 30, 0, 8401 + 2 * CURRENT_MAX_AGE, context=context
        )
        self.assertAlmostEqual(prediction.rise, 0.7)
        self.assertIn("long_term", self.store.model.prediction_source)
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0], '22')

    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        hass = SimpleNamespace(config=SimpleNamespace(path=lambda *parts: str(root.joinpath(*parts))))
        self.store = CurveStore(hass, "entry-one")
        await self.store.open()

    async def asyncTearDown(self):
        self.folder.cleanup()

    # Average only accepted, contiguous retained observations; keep the latest excluded cycle visible.
    # Related: curve_api.py, frontend/panel.js.
    async def test_cooling_chart_mean_and_previous_use_real_retained_buckets(self):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            for cycle_id, accepted, ended, count, pruned in (
                    ("first", 1, "2026-01-01T00:00:01+00:00", 2, 0),
                    ("gap", 1, "2026-01-01T00:00:02+00:00", 2, 0),
                    ("excluded", 0, "2026-01-01T00:00:03+00:00", 2, 0),
                    ("expired", 0, "2026-01-01T00:00:04+00:00", 2, 1)):
                conn.execute("""INSERT INTO cycles
                    (id,curve_type,start_reason,off_reason,end_reason,mode,started_at,off_at,peak_at,
                     ended_at,accepted,quality_reason,preset,bucket_count,raw_pruned)
                    VALUES (?,'COOLING','start','stop','NEXT_ON','AUTO',?,?,?, ?,?,'reason','home',?,?)""",
                    (cycle_id, ended, ended, ended, ended, accepted, count, pruned))
            conn.executemany("INSERT INTO cycle_buckets VALUES (?,'COOLING',?,?)", [
                ("first", 0, -.1), ("first", 1, -.2), ("gap", 0, -.3), ("gap", 2, -.8),
                ("excluded", 0, -.9), ("excluded", 1, -.1)])
        chart = await self.store.read_cooling_chart()
        self.assertEqual(chart["raw_retention_days"], 120)
        self.assertEqual([(p["index"], p["samples"]) for p in chart["mean"]], [(0, 2), (1, 1)])
        self.assertAlmostEqual(chart["mean"][0]["value"], -.2)
        self.assertAlmostEqual(chart["mean"][1]["value"], -.3)
        self.assertEqual(chart["previous"]["id"], "expired")
        self.assertEqual(chart["previous"]["raw_status"], "expired")
        self.assertEqual(chart["previous"]["values"], [])
        chart = await self.store.read_cooling_chart("expired")
        self.assertEqual(chart["previous"]["id"], "excluded")
        self.assertFalse(chart["previous"]["accepted"])
        self.assertAlmostEqual(chart["previous"]["values"][-1], -1)
        chart = await self.store.read_cooling_chart("first")
        self.assertEqual([(point["index"], point["samples"]) for point in chart["mean"]], [(0, 1)])
        self.assertAlmostEqual(chart["mean"][0]["value"], -.3)

    # Preserve only completed ON intervals across pruning, reopening, and reset; related: curve_api.py.
    async def test_common_on_curve_bootstrap_deduplication_and_reset(self):
        start = datetime.now(UTC).replace(microsecond=0).timestamp() - 7200
        result = CurveResult(
            "common-test", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "BALANCED", start, start + 1800, start + 2400, start + 2700,
            {0: .1, 1: .2, 2: 0, 3: 0, 4: 0, 5: .1, 6: .9}, .4, None,
            start_temperature=20, off_temperature=20.4, peak_temperature=20.8,
        )
        self.assertTrue((await self.store.save(result))[0])
        self.assertEqual(len(self.store.common_on_curve), 6)
        self.assertAlmostEqual(self.store.common_on_curve[-1]["observed_mean"], .4)
        self.assertEqual(self.store.common_on_curve[-1]["samples"], 1)
        self.assertFalse((await self.store.save(result))[0])
        self.assertEqual(self.store.common_on_curve[-1]["samples"], 1)
        # Emulate an upgrade: retained raw buckets bootstrap once into the new store.
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("DELETE FROM common_on_buckets")
            conn.execute("DELETE FROM common_on_cycles")
            conn.execute("DELETE FROM schema_meta WHERE key='common_on_initialized'")
        await self.store.open()
        self.assertEqual(self.store.common_on_curve[-1]["samples"], 1)
        await self.store.open()
        self.assertEqual(self.store.common_on_curve[-1]["samples"], 1)
        await self.store.cleanup(now=datetime.fromtimestamp(result.ended_at, UTC) + timedelta(days=15))
        await self.store.open()
        self.assertEqual(self.store.common_on_curve[-1]["samples"], 1)
        await self.store.reset()
        self.assertEqual(self.store.common_on_curve, [])
        self.assertTrue((await self.store.save(replace(result, cycle_id="after-reset")))[0])
        await self.store.open()
        self.assertEqual(self.store.common_on_curve[-1]["samples"], 1)

    # Keep the legacy seed distinct from independently measured ON evidence; related: curve_api.py.
    async def test_common_on_seed_is_one_reference_not_a_sample(self):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("DELETE FROM schema_meta WHERE key='common_on_initialized'")
        rows = self.store._initialize_common_on_sync([(0, .4), (1, .5)])
        self.assertEqual((rows[0]["seed_rise"], rows[0]["samples"], rows[0]["rise"]), (.4, 0, .4))
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            self.store._accumulate_common_on(conn, "new", 0, 600, [(0, .2), (1, .1), (2, 2)])
        rows = self.store._common_on_snapshot_sync()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["samples"], 1)
        self.assertAlmostEqual(rows[0]["rise"], .3)
        self.assertAlmostEqual(rows[1]["observed_mean"], .3)

    # Retain the cycle and raw evidence through day 120; related: curve_storage.py, curve_api.py.
    async def test_raw_buckets_and_cycle_expire_after_120_days(self):
        ended = datetime.now(UTC).replace(microsecond=0) - timedelta(days=13)
        end = ended.timestamp()
        result = CurveResult(
            "retention", "WARM_HEATING", "THRESHOLD_START", "PREDICTIVE_STOP",
            "PEAK_CONFIRMED", "BALANCED", end - 5400, end - 3600, end - 1800, end,
            {0: .1, 1: .1}, .4, None, start_temperature=20,
            off_temperature=20.2, peak_temperature=20.6,
        )
        await self.store.save(result)
        await self.store.cleanup(now=ended + timedelta(days=120))
        page = await self.store.read_cycles()
        self.assertEqual((page["raw_retention_days"], page["cycle_retention_days"]), (120, 120))
        before = page["cycles"][0]
        self.assertEqual(before["raw_status"], "available")
        self.assertEqual(len(before["buckets"]), 2)
        await self.store.cleanup(now=ended + timedelta(days=120, seconds=1))
        self.assertEqual((await self.store.read_cycles())["cycles"], [])
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM cycle_buckets").fetchone()[0], 0)

    async def test_operation_history_import_is_idempotent_and_seeds_period(self):
        events = [("heater", 10, {"on": True}), ("heater", 20, {"on": None}),
                  ("off_prediction", 21, {"off_at": 21}), ("heater", 30, {"on": False})]
        await self.store.save_operation_history(events, migration=HEATER_HISTORY_BACKFILL)
        await self.store.save_operation_history([("heater", 22, {"on": True})], migration=HEATER_HISTORY_BACKFILL)
        await self.store.open()
        self.assertTrue(await self.store.operation_backfilled(HEATER_HISTORY_BACKFILL))
        rows = await self.store.read_operation_history(15, 25)
        self.assertEqual([(row["kind"], row["at"], row["data"]) for row in rows], events[:3])
        await self.store.reset()
        rows = await self.store.read_operation_history(15, 35)
        self.assertEqual([row["at"] for row in rows], [10, 20, 30])

    async def test_operation_migration_marks_empty_success_and_rolls_back_failure(self):
        with self.assertRaises(ValueError):
            await self.store.save_operation_history(
                [("off_prediction", 20, {"invalid": float("nan")})], migration=FORECAST_HISTORY_BACKFILL,
            )
        self.assertFalse(await self.store.operation_backfilled(FORECAST_HISTORY_BACKFILL))
        await self.store.save_operation_history([], migration=FORECAST_HISTORY_BACKFILL)
        await self.store.open()
        self.assertTrue(await self.store.operation_backfilled(FORECAST_HISTORY_BACKFILL))
        self.assertFalse(await self.store.operation_backfilled(HEATER_HISTORY_BACKFILL))

    async def test_outdoor_cooling_is_durable_idempotent_and_resettable(self):
        result = CurveResult(
            "outdoor", "COOLING", "THRESHOLD_START", "TARGET_REACHED",
            "NEXT_ON", "AUTO", 1, 601, 901, 1501,
            {0: -0.1, 1: -0.2}, None, None,
            cooling_outdoor_groups={0: "NORMAL", 1: "COLD"}, cooling_weather={0: 3.2, 1: -1.5},
        )
        self.assertTrue((await self.store.save(result))[0])
        self.assertFalse((await self.store.save(result))[0])
        await self.store.open()
        self.assertEqual(self.store.model.outdoor_cooling, {
            ("NORMAL", 0): (-0.1, 1), ("COLD", 1): (-0.2, 1),
        })
        self.assertEqual(self.store.model.outdoor_cooling_memory["COLD"].current[1].samples, 1)
        self.assertEqual(self.store.peak_bins, {0: [(-.1, 3.2)], 1: [(-.2, -1.5)]})
        await self.store.reset()
        await self.store.open()
        self.assertEqual(self.store.model.outdoor_cooling, {})
        self.assertEqual(self.store.model.outdoor_cooling_memory["COLD"].current, {})
        self.assertEqual(self.store.peak_bins, {})

    async def test_legacy_hybrid_summary_migrates_once_and_keeps_measured_residuals(self):
        result = CurveResult(
            "hybrid-legacy", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "AUTO", 1, 2101, 2401, 2701,
            {0: .1, 1: .2}, 3.5, None, start_temperature=20, off_temperature=20.5,
            peak_temperature=24, outdoor_temperature=-2,
        )
        self.assertTrue((await self.store.save(result))[0])
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE schema_meta SET value='12' WHERE key='version'")
            conn.execute("UPDATE cycles SET heating_lag_minutes=0 WHERE id='hybrid-legacy'")
            conn.execute("DELETE FROM curve_memory WHERE curve_type IN ('hybrid_residual_measured','hybrid_duration')")
        for _ in range(2):
            await self.store.open()
            memory = self.store.model.hybrid_residual_memory["GLOBAL"]
            self.assertEqual(memory.current[7].samples, 1)
            self.assertAlmostEqual(memory.current[7].mean, 3.5)
            self.assertAlmostEqual(self.store.model.hybrid_duration_memory["GLOBAL"].current[7].mean, 35)
            self.assertIsNone(self.store.model.runtime_samples[0][2])

    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_duplicate_cycle_is_applied_once_and_survives_reopen(self):
        result = CurveResult(
            "same-cycle", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 1, 601, 901, 1501,
            {0: 0.0, 1: 0.2, 2: 0.0}, 0.3, None,
        )
        self.assertTrue((await self.store.save(result))[0])
        self.assertFalse((await self.store.save(result))[0])
        self.assertEqual(self.store.model.buckets["WARM_HEATING"][1][1], 1)
        reopened = CurveStore(SimpleNamespace(config=SimpleNamespace(
            path=lambda *parts: str(Path(self.folder.name).joinpath(*parts)))), "entry-one")
        await reopened.open()
        self.assertEqual(reopened.model.buckets["WARM_HEATING"][1], (0.2, 1))
        self.assertEqual(reopened.model.residual["WARM_HEATING"], (0.3, 1))
        self.assertEqual(reopened.model.peak_delay["WARM_HEATING"], (5.0, 1))
        await reopened.cleanup(now=datetime.fromtimestamp(1501, UTC) + timedelta(days=15))
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM cycles").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM cycle_buckets").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM curve_buckets").fetchone()[0], 3)

    async def test_runtime_peak_learning_survives_reopen_even_when_five_minute_curve_is_rejected(self):
        result = CurveResult(
            "runtime-sample", "WARM_HEATING", "UNKNOWN", "MANUAL_STOP",
            "PEAK_CONFIRMED", "BALANCED", 100, 1900, 3700, 4000,
            {0: 0.2}, 0.5, None, start_temperature=20, off_temperature=21,
            peak_temperature=22.5,
        )
        self.assertEqual((await self.store.save(result)), (False, "INSUFFICIENT_BUCKETS"))
        self.assertEqual(self.store.model.runtime_samples, [(30.0, 2.5, None, 4000)])
        reopened = CurveStore(SimpleNamespace(config=SimpleNamespace(
            path=lambda *parts: str(Path(self.folder.name).joinpath(*parts)))), "entry-one")
        await reopened.open()
        self.assertAlmostEqual(reopened.model.runtime_samples[0][0], 30, places=5)
        self.assertAlmostEqual(reopened.model.runtime_samples[0][1], 2.5, places=5)
        self.assertIsNone(reopened.model.runtime_samples[0][2])
        self.assertEqual(reopened.model.runtime_samples[0][3], 4000)
        interrupted = replace(result, cycle_id="heater-unavailable", ended_at=4001,
                              invalid_reason="HEATER_UNAVAILABLE")
        self.assertEqual(await reopened.save(interrupted), (False, "HEATER_UNAVAILABLE"))
        self.assertEqual(len(reopened.model.runtime_samples), 1)
        await reopened.open()
        self.assertEqual(len(reopened.model.runtime_samples), 1)

    # Retain failed field evidence and separate raw expiry from missing legacy data; related: curve_api.py.
    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_cycle_evidence_filters_read_only_and_raw_expiry(self):
        result = CurveResult(
            "accepted", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 100, 1900, 3700, 4000,
            {0: 0.0, 1: 0.2, 3: 0.1}, 0.6, None,
            start_temperature=23, off_temperature=25, peak_temperature=25.6, slope_at_off=0.8,
            peak_confirmation_drop=.3, peak_confirmation_reports=2, peak_confirmation_extra_drop=.1,
            off_setpoint=25, off_stop_tolerance=0.5,
        )
        await self.store.save(result)
        failed = replace(result, cycle_id="failed", ended_at=4001, residual_rise=5.4, peak_temperature=30.4)
        self.assertEqual(await self.store.save(failed), (False, "INVALID_RESIDUAL_RISE"))
        before = self.store.model.memory["WARM_HEATING"].dump()
        with patch.object(self.store, "_connect", side_effect=AssertionError("read used write connection")):
            response = await self.store.read_cycles(1, "WARM_HEATING", False)
        self.assertEqual(response["total"], 1)
        cycle = response["cycles"][0]
        self.assertEqual(cycle["quality_reason"], "INVALID_RESIDUAL_RISE")
        self.assertEqual(cycle["bucket_count"], 3)
        self.assertEqual([row["index"] for row in cycle["buckets"]], [0, 1, 3])
        self.assertEqual(cycle["buckets"][0]["delta"], 0)
        self.assertEqual(cycle["heating_duration_minutes"], 30)
        self.assertEqual(cycle["peak_delay_minutes"], 30)
        check = next(row for row in cycle["analysis"]["checks"] if row["code"] == "INVALID_RESIDUAL_RISE")
        self.assertEqual((check["actual"], check["min"], check["max"], check["passed"]), (5.4, 0, 5, False))
        learning = cycle["analysis"]["learning"]
        self.assertFalse(learning["applied"])
        self.assertEqual(learning["before"], learning["after"])
        self.assertEqual(self.store.model.memory["WARM_HEATING"].dump(), before)
        accepted = (await self.store.read_cycles(30, accepted=True))["cycles"][0]
        self.assertEqual(accepted["analysis"]["off_setpoint"], 25)
        self.assertEqual(accepted["analysis"]["off_stop_tolerance"], 0.5)
        policy = accepted["analysis"]["peak_confirmation"]
        self.assertEqual(policy["minimum_drop_c"], .1)
        self.assertEqual(policy["minimum_extra_drop_c"], .1)
        self.assertEqual(policy["maximum_wait_minutes"], 360)
        self.assertEqual(policy["observed_extra_drop_c"], .1)
        self.assertAlmostEqual(policy["observed_first_drop_c"], .2)
        self.assertEqual(accepted["analysis"]["learning"]["after"]["current"][0]["samples"], 1)
        self.assertEqual(accepted["analysis"]["learning"]["before"]["current"], [])
        # Distinguish missing history from a measured zero. Related: curve_storage.py.
        saved = accepted["analysis"]["learning"]
        self.assertIsNone(saved["before"]["diagnostics"]["current_average_confidence"])
        self.assertEqual(saved["after"]["diagnostics"]["current_average_confidence"], 0)
        self.assertIsNone(saved["after"]["diagnostics"]["long_term_average_confidence"])
        saved_promotion = learning["after"]["promotion"]
        self.assertEqual(saved_promotion["first_blocker"]["reasons"], ["INSUFFICIENT_SAMPLES"])
        await self.store.cleanup(now=datetime.fromtimestamp(failed.ended_at, UTC) + timedelta(days=15))
        cycle = (await self.store.read_cycles(1, accepted=False))["cycles"][0]
        self.assertEqual(cycle["raw_status"], "expired")
        self.assertEqual(cycle["bucket_count"], 3)
        self.assertEqual(cycle["buckets"], [])
        self.assertEqual(cycle["analysis"]["checks"], response["cycles"][0]["analysis"]["checks"])
        self.assertEqual(cycle["analysis"]["learning"]["after"]["promotion"], saved_promotion)
        for arguments in ((0, None, None), (101, None, None), (True, None, None),
                          (1, "invalid", None), (1, None, 0)):
            with self.assertRaises(ValueError):
                await self.store.read_cycles(*arguments)

    # Verify contiguous cooling evidence survives raw cleanup and reopening; related: curve_storage.py.
    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_cooling_decline_evidence_survives_raw_expiry(self):
        result = CurveResult(
            "cooling-decline", "COOLING", "THRESHOLD_START", "TARGET_REACHED",
            "NEW_HEATING", "BALANCED", 100, 1900, 3700, 7000,
            {0: 0, 1: .05, 2: 0, 3: 0, 4: -.1, 5: -.05, 6: -.05, 7: -.1,
             9: -.1, 10: -.1, 11: -.1},
            None, None, peak_temperature=24,
        )
        self.assertEqual(await self.store.save(result), (True, "ACCEPTED"))
        gap = replace(result, cycle_id="gap", buckets={0: 0, 2: -.1, 3: -.1, 4: -.1})
        self.assertEqual(await self.store.save(gap), (True, "ACCEPTED"))
        flat = replace(result, cycle_id="flat", buckets={0: 0, 1: -.02, 2: .02, 3: 0})
        self.assertEqual(await self.store.save(flat), (True, "ACCEPTED"))
        excluded = replace(result, cycle_id="excluded", invalid_reason="RELOAD_OR_SHUTDOWN")
        self.assertFalse((await self.store.save(excluded))[0])

        await self.store.cleanup(now=datetime.fromtimestamp(result.ended_at, UTC) + timedelta(days=15))
        await self.store.open()
        cycles = {row["id"]: row for row in (await self.store.read_cycles(curve_type="COOLING"))["cycles"]}
        self.assertEqual(cycles[result.cycle_id]["raw_status"], "expired")
        self.assertEqual(cycles[result.cycle_id]["analysis"]["cooling_decline"], {
            "status": "observed", "onset_minutes": 10,
            "windows": [
                {"start_minutes": 10, "end_minutes": 25, "drop_rate_c_per_hour": .4,
                 "drop_acceleration_c_per_hour2": None},
                {"start_minutes": 25, "end_minutes": 40, "drop_rate_c_per_hour": .8,
                 "drop_acceleration_c_per_hour2": 1.6},
            ],
        })
        self.assertEqual(cycles["gap"]["analysis"]["cooling_decline"], {
            "status": "insufficient_data", "onset_minutes": None, "windows": [],
        })
        self.assertEqual(cycles["flat"]["analysis"]["cooling_decline"]["status"], "no_sustained_decline")
        self.assertNotIn("cooling_decline", cycles["excluded"]["analysis"])

    async def test_cycle_pages_keep_a_stable_snapshot_while_new_cycles_arrive(self):
        base = CurveResult("page-base", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
                           "PEAK_CONFIRMED", "BALANCED", 100, 200, 300, 400,
                           {0: 0, 1: .1}, .2, None)
        for index in range(7):
            await self.store.save(replace(base, cycle_id=f"page-{index}", ended_at=400+index))
        expected = (await self.store.read_cycles(100))["cycles"]
        first = await self.store.read_cycles(3)
        self.assertEqual(first["total"], 7)
        self.assertEqual(first["offset"], 0)
        self.assertIsInstance(first["snapshot"], int)
        await self.store.save(replace(base, cycle_id="arrived-during-export", ended_at=9999))
        second = await self.store.read_cycles(3, offset=3, snapshot=first["snapshot"])
        third = await self.store.read_cycles(3, offset=6, snapshot=first["snapshot"])
        exported = first["cycles"] + second["cycles"] + third["cycles"]
        self.assertEqual([row["id"] for row in exported], [row["id"] for row in expected])
        self.assertEqual([row["id"] for row in exported].count("arrived-during-export"), 0)
        self.assertEqual((second["total"], third["total"]), (7, 7))
        self.assertEqual((second["snapshot"], third["snapshot"]), (first["snapshot"], first["snapshot"]))
        for arguments in ((1, None, None, -1, None), (1, None, None, False, None),
                          (1, None, None, 0, -1)):
            with self.assertRaises(ValueError):
                await self.store.read_cycles(*arguments)

    async def test_schema_four_legacy_cycles_preserve_reasons_without_inventing_evidence(self):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("INSERT INTO cycles (id,curve_type,start_reason,off_reason,end_reason,mode,"
                         "started_at,off_at,peak_at,ended_at,accepted,quality_reason,preset) VALUES "
                         "('legacy','WARM_HEATING','UNKNOWN','UNKNOWN','PEAK_TIMEOUT','HEAT',"
                         "'2026-10-05T20:00:00+00:00','2026-10-05T22:00:00+00:00',NULL,"
                         "'2026-10-06T01:00:00+00:00',0,'INCOMPLETE_PEAK','home')")
            conn.execute("UPDATE schema_meta SET value='4'")
            for field in ("start_temperature", "off_temperature", "peak_temperature", "slope_at_off",
                          "residual_rise", "peak_delay_minutes", "heating_duration_minutes",
                          "bucket_count", "analysis_json", "raw_pruned"):
                conn.execute(f"ALTER TABLE cycles DROP COLUMN {field}")
        await self.store.open()
        cycle = (await self.store.read_cycles())["cycles"][0]
        self.assertEqual(cycle["quality_reason"], "INCOMPLETE_PEAK")
        self.assertEqual(cycle["heating_duration_minutes"], 120)
        for field in ("analysis", "bucket_count", "peak_temperature", "peak_delay_minutes"):
            self.assertIsNone(cycle[field])
        self.assertEqual(cycle["raw_status"], "unavailable")

    async def test_learning_evidence_captures_promotions_and_duplicate_is_immutable(self):
        result = CurveResult("promotion", "COOLING", "THRESHOLD_START", "TARGET_REACHED",
                             "NEXT_ON", "HEAT", 100, 700, 1000, 2000, {0: 0, 1: -.1}, None, None)
        for index in range(8):
            await self.store.save(replace(result, cycle_id=f"promotion-{index}", ended_at=2000+index))
        rows = (await self.store.read_cycles())["cycles"]
        self.assertTrue(any(row["analysis"]["learning"]["promoted"] for row in rows))
        latest = rows[0]
        await self.store.save(replace(result, cycle_id=latest["id"], ended_at=9999))
        self.assertEqual((await self.store.read_cycles())["cycles"][0], latest)

    # A >180-minute peak must remain usable after persistence, migration and raw cleanup; related: curve_memory.py.
    async def test_late_peak_profiles_survive_restore_and_predict_with_six_hour_bound(self):
        result = CurveResult("late", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
                             "PEAK_CONFIRMED", "BALANCED", 0, 1800, 15300, 15900,
                             {0: 0, 1: .1}, .6, None,
                             off_profile={"duration":30,"slope":.8,"rise":.6,"points":[[0,0],[225,.6]]})
        for index in range(8):
            self.assertTrue((await self.store.save(replace(result, cycle_id=f"late-{index}")))[0])
        await self.store.cleanup(now=datetime.fromtimestamp(15900, UTC) + timedelta(days=15))
        await self.store.open()
        prediction = self.store.model.predict_off_response("WARM_HEATING", 30, .8, now=15900)
        self.assertIsNotNone(prediction)
        self.assertAlmostEqual(prediction.peak_minutes, 225)
        self.assertTrue(self.store.model.memory["WARM_HEATING"].long_term)
        self.assertEqual(self.store.model.accepted["WARM_HEATING"], 8)
        too_late = replace(result, cycle_id="past-six-hours", peak_at=1800+361*60)
        self.assertEqual(await self.store.save(too_late), (False, "INVALID_PEAK_DELAY"))

    @patch("custom_components.adaptive_floor_heating.curve_storage.RAW_RETENTION_DAYS", 14)
    async def test_off_profiles_survive_raw_cleanup_and_duplicate_save(self):
        result = CurveResult(
            "off-profile", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 0, 1800, 3600, 3900,
            {0: 0, 1: 0.1, 2: 0.2}, 0.6, None,
            off_profile={"duration": 30, "slope": 0.8, "rise": 0.6,
                         "points": [[0, 0], [5, 0.1], [30, 0.6]]},
        )
        for index in range(3):
            await self.store.save(replace(result, cycle_id=f"off-{index}"))
        await self.store.save(replace(result, cycle_id="off-2"))
        self.assertEqual(len(self.store.model.off_profiles["WARM_HEATING"]), 3)
        await self.store.cleanup(now=datetime.fromtimestamp(3900, UTC) + timedelta(days=15))
        await self.store.open()
        prediction = self.store.model.predict_off_response("WARM_HEATING", 30, 0.8, now=3900)
        self.assertAlmostEqual(prediction.rise, 0.6)
        from custom_components.adaptive_floor_heating.off_response import interpolate
        self.assertAlmostEqual(interpolate(prediction.points, 5), 0.1)
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM cycle_buckets").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM off_response_profiles").fetchone()[0], 3)

    async def test_version_one_migration_preserves_data(self):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE schema_meta SET value='1' WHERE key='version'")
            conn.execute("ALTER TABLE cycles DROP COLUMN preset")
            conn.execute("DROP TABLE off_response_profiles")
            conn.execute("INSERT INTO curve_buckets VALUES ('WARM_HEATING',0,0.1,4,'old')")
        await self.store.open()
        self.assertEqual(self.store.model.buckets["WARM_HEATING"][0], (0.1, 4))
        self.assertIsNone(self.store.model.predict_off_response("WARM_HEATING", 30, 0.8))
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0], '22')

    async def test_profile_limit_and_corruption_are_isolated(self):
        result = CurveResult(
            "bounded", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 0, 1800, 3600, 3900,
            {0: 0, 1: 0.1}, 0.6, None,
            off_profile={"duration": 30, "slope": 0.8, "rise": 0.6,
                         "points": [[0, 0], [30, 0.6]]},
        )
        for index in range(27):
            await self.store.save(replace(result, cycle_id=f"bounded-{index}"))
        self.assertEqual(len(self.store.model.off_profiles["WARM_HEATING"]), 24)
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM off_response_profiles").fetchone()[0], 24)
            conn.execute("UPDATE off_response_profiles SET payload='{}' WHERE cycle_id='bounded-26'")
        await self.store.open()
        self.assertEqual(len(self.store.model.off_profiles["WARM_HEATING"]), 23)
        self.assertEqual(self.store.model.accepted["WARM_HEATING"], 27)

    async def test_long_term_survives_reopen_raw_ttl_and_season(self):
        from custom_components.adaptive_floor_heating.curve_memory import CURRENT_MAX_AGE
        result = CurveResult(
            "season", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 0, 1800, 3600, 3900,
            {0: 0, 1: 0.1, 2: 0.2}, 0.6, None,
            off_profile={"duration": 30, "slope": 0.8, "rise": 0.6,
                         "points": [[0, 0], [5, 0.1], [30, 0.6]]},
        )
        for i in range(8):
            await self.store.save(replace(result, cycle_id=f"season-{i}", ended_at=3900+i))
        memory = self.store.model.memory["WARM_HEATING"]
        before = memory.dump()
        self.assertTrue(memory.long_term)
        self.assertTrue(next(iter(memory.responses.values()))["long_term"])
        await self.store.save(replace(result, cycle_id="season-7", ended_at=3907))
        self.assertEqual(self.store.model.memory["WARM_HEATING"].dump(), before)
        await self.store.cleanup()
        await self.store.open()
        memory = self.store.model.memory["WARM_HEATING"]
        self.assertEqual(memory.dump(), before)
        future = 3907 + 4 * CURRENT_MAX_AGE
        self.assertEqual(memory.estimate(1, future)[2], "long_term")
        prediction = self.store.model.predict_off_response("WARM_HEATING", 30, 0.8, now=future)
        self.assertAlmostEqual(prediction.rise, 0.6)
        self.assertEqual(self.store.model.prediction_source, "WARM_HEATING:long_term")

    async def test_cycle_retention_preserves_long_term_and_lifetime_totals(self):
        now = datetime(2026, 11, 10, tzinfo=UTC)
        boundary = (now - timedelta(days=120)).timestamp()
        base = CurveResult(
            "expired", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "AUTO", boundary - 4000, boundary - 1900,
            boundary - 1200, boundary - 1, {0: .1, 1: .1}, .6, None,
            start_temperature=22, off_temperature=22.5, peak_temperature=23.1, outdoor_temperature=-2,
            outdoor_mean=-2, outdoor_end=-2,
        )
        for index in range(8):
            shift = index * 86400
            await self.store.save(replace(base, cycle_id=f"expired-{index}",
                                          started_at=base.started_at-shift, off_at=base.off_at-shift,
                                          peak_at=base.peak_at-shift, ended_at=base.ended_at-shift), {
                "off_at": base.off_at-shift, "actual_peak": 23.1, "predictions": {"curve": 23.2},
            })
        await self.store.save(replace(base, cycle_id="boundary", ended_at=boundary))
        await self.store.cleanup(now=now)
        for _ in range(2):
            data = await self.store.read_cycles()
            self.assertEqual([row["id"] for row in data["cycles"]], ["boundary"])
            self.assertEqual(data["cycles"][0]["raw_status"], "available")
            self.assertEqual(data["accuracy"]["count"], 8)
            model = self.store.model
            self.assertEqual(model.accepted["WARM_HEATING"], 9)
            self.assertEqual(len(model.runtime_samples), 1)
            self.assertEqual(len(model.peak_samples), 1)
            self.assertIn(7, model.runtime_rise_memory["-5"].long_term)
            self.assertIn(7, model.hybrid_residual_memory["-5"].long_term)
            self.assertAlmostEqual(model.runtime_duration_memory["-5"].long_term[7].mean, 35)
            self.assertAlmostEqual(model.hybrid_duration_memory["-5"].long_term[7].mean, 35)
            await self.store.open()
        self.assertFalse((await self.store.save(replace(base, cycle_id="expired-0")))[0])
        with closing(sqlite3.connect(self.store.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM cycle_buckets").fetchone()[0], 2)
        snapshot = data["snapshot"]
        await self.store.cleanup(now=now + timedelta(days=1))
        self.assertEqual((await self.store.read_cycles())["total"], 0)
        await self.store.save(replace(base, cycle_id="new", ended_at=now.timestamp()))
        self.assertEqual((await self.store.read_cycles())["total"], 1)
        self.assertEqual((await self.store.read_cycles(snapshot=snapshot))["total"], 0)

    async def test_failed_transaction_does_not_update_memory_or_promotions(self):
        result = CurveResult(
            "failed-memory", "COOLING", "THRESHOLD_START", "TARGET_REACHED",
            "NEXT_ON", "BALANCED", 0, 600, 900, 2100, {0: 0, 1: -0.1}, None, None,
        )
        before = self.store.model.memory["COOLING"].dump()
        with patch.object(self.store, "_save_sync", side_effect=sqlite3.OperationalError("write failed")):
            with self.assertRaises(sqlite3.OperationalError):
                await self.store.save(result)
        self.assertEqual(self.store.model.memory["COOLING"].dump(), before)
        self.assertEqual(self.store.model.accepted["COOLING"], 0)

    async def test_corrupt_long_term_restores_valid_current(self):
        result = CurveResult(
            "corrupt", "COOLING", "THRESHOLD_START", "TARGET_REACHED",
            "NEXT_ON", "BALANCED", 0, 600, 900, 2100, {0: 0, 1: -0.1}, None, None,
        )
        for i in range(8):
            await self.store.save(replace(result, cycle_id=f"corrupt-{i}", ended_at=2100+i))
        data = self.store.model.memory["COOLING"].dump()
        data["long_term"]["1"][1] = None
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE curve_memory SET payload=? WHERE curve_type='COOLING'", (json.dumps(data),))
        await self.store.open()
        memory = self.store.model.memory["COOLING"]
        self.assertEqual(memory.long_term, {})
        self.assertEqual(memory.current[1].samples, 8)
        self.assertEqual(memory.estimate(1, 2107)[2], "current")

    async def test_schema_two_preserves_old_mean_with_unknown_variance(self):
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE schema_meta SET value='2'")
            conn.execute("DROP TABLE curve_memory")
            conn.execute("INSERT INTO curve_buckets VALUES ('COOLING',0,-0.1,50,'old')")
        await self.store.open()
        bucket = self.store.model.memory["COOLING"].current[0]
        self.assertEqual(bucket.mean, -0.1)
        self.assertIsNone(bucket.variance)
        self.assertEqual(bucket.samples, 0)
        self.assertEqual(bucket.confidence(100), 0)
        self.assertFalse(self.store.model.memory["COOLING"].long_term)

    async def test_migrated_off_profiles_do_not_claim_fresh_current_after_a_season(self):
        from custom_components.adaptive_floor_heating.curve_memory import CURRENT_MAX_AGE
        result = CurveResult(
            "legacy-off", "WARM_HEATING", "THRESHOLD_START", "TARGET_REACHED",
            "PEAK_CONFIRMED", "BALANCED", 0, 1800, 3600, 3900,
            {0: 0, 1: 0.1}, 0.6, None,
            off_profile={"duration": 30, "slope": 0.8, "rise": 0.6,
                         "points": [[0, 0], [30, 0.6]]},
        )
        for i in range(3):
            await self.store.save(replace(result, cycle_id=f"legacy-{i}"))
        with closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("DROP TABLE curve_memory")
            conn.execute("UPDATE schema_meta SET value='2'")
        await self.store.open()
        self.assertIsNotNone(self.store.model.predict_off_response("WARM_HEATING", 30, 0.8, now=3900))
        self.assertIsNone(self.store.model.predict_off_response(
            "WARM_HEATING", 30, 0.8, now=3900 + 4 * CURRENT_MAX_AGE))
        self.assertEqual(self.store.model.memory["WARM_HEATING"].long_term, {})


if __name__ == "__main__":
    unittest.main()
