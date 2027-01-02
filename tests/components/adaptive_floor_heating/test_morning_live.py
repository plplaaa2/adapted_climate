"""Seconds, peak limits and missing evidence for workday OFF control."""
import unittest

from custom_components.adaptive_floor_heating.morning_live import simulate


class LiveTests(unittest.TestCase):
    def review(self, **changes):
        args = dict(peak=23.5, delay=20, remaining=120, elapsed=30, target=23.,
                    lower=22.5, upper=23.7, maximum=30,
                    cooling=[(0, 0), (100, -1.1)], rise=[(30, 1), (45, 1.6)])
        return simulate(**(args | changes))

    def test_seconds_include_shift_in_peak_time(self):
        self.assertEqual(self.review()["seconds"], 118)
        self.assertEqual(self.review(cooling=[(0, 0), (90, -1.1), (100, -1.1)])["seconds"], 150)
        self.assertGreater(self.review(rise=[(30, 1), (45, 1.09)])["seconds"], 300)

    def test_rebound_and_setpoint_floor(self):
        result = self.review(cooling=[(0, 0), (60, -1.1), (100, -.8)])
        self.assertEqual(result["seconds"], 150)
        self.assertAlmostEqual(result["minimum"], 22.4)
        self.assertEqual(self.review(peak=22.9, cooling=[(0, 0), (100, -.2)])["seconds"], 150)
        self.assertEqual(self.review(peak=23., cooling=[(0, 0), (100, -.5)])["seconds"], 0)

    def test_cap_rounds_down(self):
        self.assertEqual(self.review(maximum=1)["seconds"], 60)
        result = self.review(peak=23.67, cooling=[(0, 0), (100, -2)], rise=[(30, 1), (45, 1.7)])
        self.assertEqual(result["seconds"], 38)
        self.assertLessEqual(result["projected_peak"], 23.7)
        self.assertEqual(self.review(peak=23.7)["action"], "stop")

    def test_abstain_on_missing_evidence(self):
        for change in (dict(delay=None), dict(delay=121), dict(remaining=121),
                       dict(cooling=[]), dict(rise=[]), dict(peak=float("nan"))):
            self.assertIsNone(self.review(**change))
