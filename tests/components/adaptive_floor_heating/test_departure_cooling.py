"""Check offline traces and deadline forecasts. Related: departure_cooling.py."""

import unittest
from datetime import UTC, time
from types import SimpleNamespace

from custom_components.adaptive_floor_heating.departure_cooling import (
    CoolingForecast, DepartureObserver, HoldResult, analyze_hold, forecast_remaining, last_run,
)
from custom_components.adaptive_floor_heating.start_learning import cooling_bins


def hold(reason="LOWER_REACHED"):
    return dict(completed=True, preset="home", hold_seconds=5400, boiler_on_seconds=1800,
                below_target_cooling=dict(
                    lower_temperature=22.5, end_reason=reason,
                    samples=[dict(seconds=i * 300, temperature=t)
                             for i, t in enumerate([23, 22.7, 22.8, 22.5])]))


class DepartureCoolingTests(unittest.TestCase):
    # Resume the exact diagnostic forecast, keep real reports, and isolate corrupt state. Related: storage.py, runtime.py.
    def test_observation_state_roundtrip_reasons_and_bounds(self):
        from copy import deepcopy
        from custom_components.adaptive_floor_heating.storage import decode_state
        observer = DepartureObserver()
        bins = cooling_bins([hold() for _ in range(3)])
        below = SimpleNamespace(cycle_id="first", started_at=0)
        observer.report(0, 23, below, bins, time(0, 10), UTC, 23)
        saved = observer.snapshot()
        self.assertEqual(saved["events"][0]["reason"], "ISSUED")
        restored = DepartureObserver(observer.history, state=saved)
        restored.report(300, 22.6, below, {}, time(0, 10), UTC, 23)
        self.assertEqual(restored.pending["issued"], 0)
        restored.report(600, 22.9, below, {}, time(0, 10), UTC, 23)
        self.assertEqual([row["reason"] for row in restored.events], ["ISSUED", "REPORT", "COMPARED"])
        self.assertAlmostEqual(restored.summary(include_history=True)["history"][0]["actual"], 22.9)
        self.assertAlmostEqual(restored.summary()["mae"], .1)
        interrupted = DepartureObserver(state=saved)
        interrupted.report(400, 22.8, below, {}, time(0, 10), UTC, 23)
        self.assertEqual(interrupted.events[-1]["reason"], "REPORT_GAP")
        self.assertIsNone(interrupted.pending)
        state = dict(schema_version=1, target=23, mode="auto", faults=[], departure_state=saved,
                     departure_history=restored.history, operating_state=dict(maximum_on_deadline=4000))
        self.assertEqual(decode_state(state)["departure_state"], saved)
        corrupt = deepcopy(saved)
        corrupt["pending"]["last"] = float("nan")
        decoded = decode_state(dict(state, departure_state=corrupt))
        self.assertIsNone(decoded["departure_state"])
        self.assertEqual(decoded["departure_history"], restored.history)
        self.assertEqual(decoded["operating_state"]["maximum_on_deadline"], 4000)
        self.assertEqual(decoded["mode"], "auto")
        for index in range(40):
            restored._record(1000+index, "REPORT")
        self.assertEqual(len(restored.events), 30)
        self.assertEqual(restored.dropped, 13)
        self.assertEqual(DepartureObserver(state=restored.snapshot()).snapshot(), restored.snapshot())

    # Guard against future-data leakage and censored readings. Related: tests/morning_replay.py.
    def test_walk_forward_comparison(self):
        from tests.morning_replay import replay
        rows = [dict(hold(), target_temperature=23, cold_tolerance=.5) for _ in range(5)]
        for i, row in enumerate(rows):
            row["below_target_cooling"].update(started_at=f"2026-01-0{i+1}T00:00:00+00:00",
                                                ended_at=f"2026-01-0{i+1}T00:15:00+00:00")
        rows[-1]["below_target_cooling"]["samples"].pop()
        result = replay(rows[::-1], 15)
        self.assertEqual((result["forecasts"], result["observed"], result["compared"]), (2, 4, 1))
        self.assertEqual(result["mae"], 0)
        self.assertEqual(replay(rows, 15, trim_training=True)["compared"], 0)
        self.assertEqual(replay(rows, 15), result)
        rows[1]["below_target_cooling"]["ended_at"] = "2026-01-06T00:00:00+00:00"
        self.assertEqual(replay(rows, 15)["compared"], 0)

    # Use each candidate's own duration support. Related: predictive_off_control.py.
    def test_morning_off_rejects_missing_or_short_cooling(self):
        rows = [dict(hold(), peak_confirmed=True, start=22, off=22.8, peak=23.3, lag=20,
                     outdoor=4, cooling={}, target_temperature=23, boiler_on_seconds=m*60,
                     hold_seconds=(m+60)*60) for m in (29, 30, 31)]
        def check(minutes, **changes):
            return last_run(rows, elapsed=30, planned=40, remaining=minutes,
                            temperature=22.8, start=22, outdoor=5, floor=22.5,
                            peak=23.3, peak_at=lambda m: 23.3, **changes)
        self.assertTrue(check(45)["stop_now"])
        self.assertTrue(check(65)["stop_now"])
        self.assertIsNone(check(70))
        self.assertIsNone(check(15))
        self.assertIsNone(check(45, sunrise=True))
        rows.pop()
        self.assertIsNone(check(45))

    # Keep only the continuous pre-rise prefix. Related: start_learning.py.
    def test_saved_sunrise_prefix(self):
        row = dict(hold(), sunrise_saving=True, peak_confirmed=True)
        self.assertEqual(set(cooling_bins([row])), {0})
        self.assertEqual(analyze_hold(row).status, "rise")
        row["possible_solar_gain"] = True
        self.assertFalse(cooling_bins([row]))

    # Replay issued forecasts without replacing them; related: departure_cooling.py.
    def test_observation(self):
        observer = DepartureObserver()
        bins = cooling_bins([hold() for _ in range(3)])
        below = SimpleNamespace(cycle_id="first", started_at=0)
        for now, temp in [(0, 23), (300, 22.6), (600, 22.9)]:
            observer.report(now, temp, below, bins if not now else {}, time(0, 10), UTC, 23)
        summary = observer.summary()
        self.assertEqual(summary["mae"], 0.1)
        self.assertEqual(summary["last"]["minimum"], 22.7)
        self.assertEqual(summary["last"]["actual_minimum"], 22.6)
        self.assertEqual(DepartureObserver(observer.history).summary()["last"], summary["last"])

    def test_no_comparison_after_interruption(self):
        bins = cooling_bins([hold() for _ in range(3)])
        below = SimpleNamespace(cycle_id="first", started_at=0)
        for now, current in [(600, below), (300, None),
                             (300, SimpleNamespace(cycle_id="other", started_at=100))]:
            observer = DepartureObserver()
            observer.report(0, 23, below, bins, time(0, 10), UTC, 23)
            observer.report(now, 22.6, current, bins, time(0, 10), UTC, 23)
            self.assertEqual(observer.status, "interrupted")
            self.assertFalse(observer.history)

    def test_duration_excludes_heating(self):
        self.assertEqual(analyze_hold(hold()), HoldResult("reached", 60, 75))

    def test_interrupted(self):
        for reason, status in (("NEXT_ON", "restarted"), ("RELOAD_OR_SHUTDOWN", "interrupted")):
            row = hold(reason)
            row["below_target_cooling"]["samples"].pop()
            self.assertEqual(analyze_hold(row), HoldResult(status, 60))

    def test_gap_and_missing(self):
        row = hold()
        row["below_target_cooling"]["samples"].pop(1)
        self.assertEqual(analyze_hold(row), HoldResult("gap", 60))
        del row["below_target_cooling"]
        self.assertEqual(analyze_hold(row), HoldResult("missing", 60))
        self.assertEqual(analyze_hold(dict(row, preset="away")), HoldResult("excluded"))

    def test_rebound_and_partial_intervals(self):
        bins = cooling_bins([hold() for _ in range(3)])
        self.assertEqual(forecast_remaining(bins, 22.9, 2.5, 5), CoolingForecast(22.75, 22.8, 3))
        self.assertEqual(forecast_remaining(bins, 22.7, 5, 5), CoolingForecast(22.7, 22.8, 3))

    def test_unsupported(self):
        bins = cooling_bins([hold() for _ in range(3)])
        self.assertIsNone(forecast_remaining(bins, 23, 0, 16))
        bins[1].pop()
        self.assertIsNone(forecast_remaining(bins, 23, 0, 15))
        self.assertIsNone(forecast_remaining(bins, float("nan"), 0, 5))
