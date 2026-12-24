"""Validate bounded ON feedback. Related: start_feedback.py, runtime.py, curve_storage.py."""
from types import SimpleNamespace
import unittest

from custom_components.adaptive_floor_heating.start_feedback import (
    feedback_result, feedback_summary, shadow_feedback,
)
from custom_components.adaptive_floor_heating.start_learning import StartTrace, delay_context


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.context = delay_context(23, 22.7, 22.5, 4, -.4, 120)
        self.row = dict(at=4000, temperature=22.7, threshold=22.5,
                        delay_estimate=dict(context=self.context, source="weather", estimated_minutes=20),
                        minimum_estimate=dict(status="hybrid", predicted_minimum=22.6))
        self.result = SimpleNamespace(invalid_reason=None, preset="home", start_reason="PREDICTIVE_START",
                                      off_reason="PREDICTIVE_STOP", automatic_restart=False,
                                      sunrise_saving=False, start_temperature=22.7)
        self.trace = dict(confirmation_seconds=2, request=dict(command="requested", enabled=True,
                                                               threshold=22.5))
        self.evidence = dict(start_trace=self.trace, start_result=dict(actual_minimum=22.2))

    def samples(self, errors, miss=0, lag=0):
        return [(3000+i, dict(delay_context=self.context,
                              start_feedback=dict(status="eligible", shortfall=miss,
                                                  minimum_error=err, delay_error=lag)))
                for i, err in enumerate(errors)]

    def test_direction_caps_and_no_double_adjustment(self):
        f = shadow_feedback(self.row, self.samples([-.1, -.1, -2], .3, 60))
        self.assertEqual(f["bias"], -.05)
        self.assertEqual(f["corrected_minutes"], 30)
        self.assertEqual(f["corrected_minimum"], 22.45)
        self.assertTrue(f["threshold_crossed"])
        self.assertEqual(self.row["minimum_estimate"]["predicted_minimum"], 22.6)
        positive = shadow_feedback(self.row, self.samples([1]*4, lag=-40))
        self.assertEqual(positive["bias"], .2)
        self.assertEqual(positive["corrected_minimum"], 22.7)
        self.assertEqual(positive["corrected_minutes"], 10)
        self.assertEqual(shadow_feedback(self.row, self.samples([-1]*4))["corrected_minimum"], 22.4)

    def test_sparse_conflicting_and_stale(self):
        for errors in ([-.3, -.3], [-.2, -.2, -.2, .2, .2], [-.01]*5, [-1]*5+[0]*5):
            self.assertEqual(shadow_feedback(self.row, self.samples(errors))["bias"], 0)
        rows = self.samples([-.2]*3)
        bad = [(4000, rows[0][1]), (-3000000, rows[0][1])]
        for changes in (dict(group="recovery"), dict(gap=2), dict(outdoor=16),
                        dict(slope=1), dict(off_minutes=500)):
            bad.extend((t, dict(r, delay_context=dict(self.context, **changes))) for t, r in rows)
        self.assertEqual(shadow_feedback(self.row, bad)["samples"], 0)
        self.assertIsNone(shadow_feedback(dict(self.row, saving_status="deferred"), rows))

    def test_threshold_shortfall_guard_without_comparison(self):
        score = feedback_result(self.result, self.evidence, True)
        self.assertEqual(score, {"status": "eligible", "shortfall": .3})
        rows = [(i, dict(delay_context=self.context, start_feedback=score)) for i in range(3)]
        f = shadow_feedback(self.row, rows)
        self.assertTrue(f["threshold_crossed"])
        self.assertEqual(f["minimum_samples"], 0)
        self.result.start_temperature = 22.3
        self.assertEqual(feedback_result(self.result, self.evidence, True)["shortfall"], .1)
        self.row["minimum_estimate"]["status"] = "single"
        self.assertNotIn("corrected_minimum", shadow_feedback(self.row, rows))

    def test_exclusions_and_paired_errors(self):
        self.assertEqual(feedback_result(self.result, self.evidence, False)["status"], "excluded_cycle")
        for flags, status in (({"buffered": True}, "command_delay"), ({"confirmation_seconds": 31}, "command_delay"),
                              ({"saving_deferred": True}, "saving"), ({"hold_exclusion": "MANUAL"}, "excluded_cycle")):
            data = dict(self.evidence, start_trace=dict(self.trace, **flags))
            self.assertEqual(feedback_result(self.result, data, True)["status"], status)
        for key in ("prediction_comparison", "off_snapshot"):
            data = dict(self.evidence)
            data[key] = {"off_control": {"automatic_saving": {"applied": True}}}
            self.assertEqual(feedback_result(self.result, data, True)["status"], "saving")
        self.trace["request"]["feedback"] = {"corrected_minimum": 22.3, "corrected_minutes": 25}
        self.evidence["start_result"].update(minimum_comparison={"candidate_error": -.4},
            delay_comparison={"candidate_error_minutes": 10}, delay_minutes=30)
        score = feedback_result(self.result, self.evidence, True)
        records = [(1, {"start_feedback": score}), (2, {}), (3, {"start_feedback": dict(score, status="saving")})]
        summary = feedback_summary(records)
        self.assertEqual(summary["minimum"], {"comparisons": 1, "raw_mae": .4, "corrected_mae": .1})
        self.assertEqual(summary["delay"]["corrected_mae"], 5)

    def test_earlier_deferral_survives_trace_rotation(self):
        trace = StartTrace()
        row = dict(self.row, preset="home", enabled=True, target=23, command="none")
        trace.observe(dict(row, reason="morning_saving"))
        for i in range(15):
            trace.observe(dict(row, at=4001+i, reason=str(i)))
        trace.observe(dict(row, command="requested", at=4020))
        self.assertTrue(trace.confirmed("cycle", "PREDICTIVE_START", 4021)["saving_deferred"])
        trace.observe(dict(row, target=24, command="requested", at=4022))
        self.assertFalse(trace.confirmed("next", "THRESHOLD_START", 4023)["saving_deferred"])
