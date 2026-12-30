"""Regression checks for the offline guard. Related: tests/morning_guard_replay.py."""

from dataclasses import replace
import unittest

from tests import morning_guard_replay as guard

cr, base = guard.cr, guard.base


# Vary later evidence independently of the candidate prefix and the paired evaluator.
# Related: morning_optimization_replay.py and morning_curve_replay.py.
class MorningGuardReplayTests(unittest.TestCase):
    def setUp(self):
        self.h = dict(started_at=100, target_temperature=23, cold_tolerance=.5,
                      hot_tolerance=.5, outdoor_start=-2)
        self.q = guard.prefix_case(self.h, 22.6, 100+60*240, 45, {0: 22.6, 40: 22.7, 45: 22.8})
        self.limits = dict(minimum=33, applied_minimum=60, configured_minimum=25,
                           model_minutes=44, planned_by="shortfall")
        self.plan = dict(planned_off_at=3700, planned_minutes=60, runtime_shutdown_limits=self.limits)
        self.change = dict(at=102, cycle_id=1, after=self.plan)
        self.review = dict(at=101, plan_changes=[self.change])
        self.history = dict(started_at=100, cycle_id=1, reviews=[self.review])
        heating = [(t, .02, .6, 60, -2) for t in (42, 44, 45, 46, 50)]
        lower = {i: [(-.003, -2)]*3 for i in range(80)}
        self.training = (heating, {}, {i: -.02 for i in range(80)}, {}, lower, "frozen", [])
        self.m = cr.build("V10", self.training, self.q)
        self.response = base.Response(.02, 60, .004, .003, -.15, 30, 70, 10, 10, 4)

    def test_timestamped_midpoint(self):
        self.assertIsNone(guard.reservation(self.history, 1, 100, 101))
        self.assertEqual(guard.reservation(self.history, 1, 100, 102)["gate"], 52)
        self.assertIsNone(guard.reservation(self.history, 1, 100, 3700))
        self.assertIsNone(guard.reservation(self.history, 2, 100, 200))

    def test_ignore_future_plan_changes(self):
        later = dict(self.change, at=300, after=None)
        self.history["reviews"].append(dict(at=300, plan_changes=[later]))
        self.assertEqual(guard.reservation(self.history, 1, 100, 299)["learned"], 33)
        self.assertIsNone(guard.reservation(self.history, 1, 100, 300))

    def test_unavailable_limits(self):
        self.review["plan_change_dropped"] = 1
        self.assertIsNone(guard.reservation(self.history, 1, 100, 299))
        self.assertIsNone(guard.reservation({}, 1, 100, 299))

    def test_prefix_cannot_read_later_off(self):
        h = dict(self.h, off_at=3500, peak_temperature=40)
        q = guard.prefix_case(h, 22.6, 100+60*240, 45, {**self.q.temperatures, 50: 30})
        self.assertEqual(q, self.q)
        self.assertIsNone(q.original)
        self.assertEqual(guard.trial(q, self.training, 1, (.2, 30), None),
                         guard.trial(self.q, self.training, 1, (.2, 30), None))

    def test_v10_early_projection_unchanged_by_off(self):
        for duration in (49, 53):
            q = replace(self.q, run=duration, temperatures={**self.q.temperatures, duration: 30},
                        early=90, original=50)
            m = cr.build("V10", self.training, q)
            self.assertEqual(cr.at_stop(q, m, "V10", 45, 1),
                             cr.at_stop(self.q, self.m, "V10", 45, 1))

    def test_archive_gate_can_change_legacy_choose(self):
        q = replace(self.q, run=55, temperatures={**self.q.temperatures, 55: 23})
        self.assertEqual(base.choose("V2", q, self.response, [])[0], 45)
        self.assertEqual(base.choose("V2", replace(q, learned=50), self.response, [])[0], 55)
        self.assertEqual(base.choose("V2", replace(q, early=90, original=40), self.response, [])[0], 45)

    def test_time_ordered_calibration(self):
        errors = [(i, -.1, 5) for i in range(5)] + [(5, 10, 9999)]*10
        self.assertIsNone(guard.margins(errors, 4))
        self.assertEqual(guard.margins(errors, 5), (.2, 30))
        self.assertEqual(guard.margins(errors, 6), (10, 9999))

    def test_stress_does_not_amplify_rebounds(self):
        model = replace(self.m, lower={0: (.1, 0, 3), 1: (-.1, 0, 3)})
        fast = guard.faster(model)
        self.assertAlmostEqual(fast.lower[0][0], .1)
        self.assertAlmostEqual(fast.lower[1][0], -.12)
        self.assertAlmostEqual(model.lower[1][0], -.1)

    def test_no_support_on_gap(self):
        plan = cr.at_stop(self.q, self.m, "V10", 45, 1)
        self.assertIsNone(guard.envelope(self.q, replace(self.m, lower={}), plan, (.2, 30)))
        self.assertIsNone(guard.envelope(self.q, self.m, plan, None))

    def test_missing_and_interrupted_passages(self):
        m = replace(self.m, survival=[(5, False)]*10 + [(10, True)]*2)
        plan = cr.at_stop(self.q, m, "V10", 45, 1)
        self.assertEqual(guard.passage_check(self.q, m, plan, (.2, 30)), (None, 2, 2))
        m.survival.append((500, False))
        self.assertEqual(guard.passage_check(self.q, m, plan, (.2, 30)), (2/3, 2, 3))

    def test_positive_guard_control_and_veto(self):
        def trace(seconds, temp):
            return dict(completed=True, preset="home", below_target_cooling=dict(
                samples=[dict(seconds=0, temperature=23), dict(seconds=seconds, temperature=temp)]))
        data = (*self.training[:-1], [trace(36000, 22.9)]*4)
        def check(gate, rows=data):
            return guard.trial(self.q, rows, 1, (.2, 30), gate)
        self.assertTrue(check(dict(gate=45))["stop"])
        self.assertFalse(check(None)["stop"])
        self.assertFalse(check(dict(gate=46))["stop"])
        self.assertFalse(check(dict(gate=45), (*data[:-1], [trace(300, 22.5)]*4))["stop"])

    def test_paired_forecast_changes_only_after_choice(self):
        a = replace(self.q, run=55, original=23.5)
        b = replace(a, original=23.8)
        row = dict(minutes=45, reason="shorter")
        args = (row, "V5", vars(self.response))
        self.assertEqual(guard.legacy_prediction(a, *args), guard.legacy_prediction(b, *args))
        self.assertNotEqual(guard.paired(a, vars(self.response), 45),
                            guard.paired(b, vars(self.response), 45))

    def test_v5_off_bias_is_not_early_bias(self):
        q = replace(self.q, original=23.5)
        row = dict(minutes=45, reason="cost_hold")
        plan = guard.legacy_prediction(q, row, "V5", vars(self.response))
        self.assertAlmostEqual(plan["peak"], 23.35)
        early = guard.legacy_prediction(replace(q, run=50), row, "V5", vars(self.response))
        self.assertAlmostEqual(early["peak"], 23.5)


if __name__ == "__main__":
    unittest.main()
