"""Check offline traces and deadline forecasts. Related: departure_cooling.py."""

import unittest

from custom_components.adaptive_floor_heating.departure_cooling import (
    CoolingForecast, HoldResult, analyze_hold, forecast_remaining,
)
from custom_components.adaptive_floor_heating.start_learning import cooling_bins


def hold(reason="LOWER_REACHED"):
    return dict(completed=True, preset="home", hold_seconds=5400, boiler_on_seconds=1800,
                below_target_cooling=dict(
                    lower_temperature=22.5, end_reason=reason,
                    samples=[dict(seconds=i * 300, temperature=t)
                             for i, t in enumerate([23, 22.7, 22.8, 22.5])]))


class DepartureCoolingTests(unittest.TestCase):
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
