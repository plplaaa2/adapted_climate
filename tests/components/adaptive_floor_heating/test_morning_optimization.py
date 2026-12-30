"""Offline policy and time boundary tests. Related: tests/morning_optimization_replay.py."""

import unittest
from dataclasses import replace
from types import SimpleNamespace

from tests.morning_optimization_replay import (
    Case, Response, VERSIONS, choose, fit, history, local_tail, metrics, observed, path,
    run, score, summarize,
)


# Use synthetic evidence so tests never depend on a household export. Related: morning_replay.py.
class MorningOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.q = Case(22.6, 23, 22.5, 23.5, -2, 50, 390, 25, 33, 49, 23.5,
                      {0: 22.6, 35: 22.7, 40: 22.8, 45: 22.8, 50: 22.9})
        self.m = Response(.02, 90, .005, .005, 0, 35, 75, 3, 4, 3)
        self.peers = [dict(error=e) for e in (-.1, 0, .1)]

    def test_sparse_histories_keep_exposure_without_inventing_outcomes(self):
        self.assertIsNone(fit(self.peers[:2], SimpleNamespace(minimum=22.8), 23))
        self.assertIsNone(fit(self.peers, None, 23))
        models = {v: score(v, self.q, None, []) for v in VERSIONS}
        for row in models.values():
            self.assertEqual(row["minutes"], self.q.run)
            self.assertNotIn("end", row)
        for row in summarize([dict(group="workday", response=None, models=models)]):
            self.assertEqual(row["supported"], 0)
            self.assertIsNone(row["at_risk"])
            self.assertIsNone(row["minutes"])

    def test_no_future_off_prediction_or_future_temperature_for_early_cutoff(self):
        q = replace(self.q, horizon=250)
        for v in VERSIONS[2:]:
            result = choose(v, q, self.m, self.peers)
            self.assertEqual(result, (40, "shorter"))
            altered = replace(q, original=25, temperatures={**q.temperatures, 45: 21, 50: 20})
            self.assertEqual(choose(v, altered, self.m, self.peers), result)
        self.assertEqual(choose("V1", q, self.m, []), (50, "hold"))
        self.assertEqual(choose("V0", q, self.m, []), (50, "recorded"))

    def test_early_stop_guards(self):
        q = replace(self.q, horizon=250)
        for guard in (dict(minimum=51), dict(learned=51),
                      dict(temperatures={35: 23, 40: 22.9, 45: 22.7})):
            self.assertEqual(choose("V2", replace(q, **guard), self.m, [])[0], q.run)

    def test_caps_and_cost(self):
        q = replace(self.q, horizon=390)
        self.assertEqual(choose("V5", replace(q, horizon=410), self.m, self.peers)[0], 50)
        self.assertEqual(choose("V2", q, self.m, self.peers)[0], 50)
        self.assertAlmostEqual(choose("V3", q, self.m, self.peers)[0], 60)
        self.assertAlmostEqual(choose("V4", q, self.m, self.peers)[0], 65)
        self.assertGreater(choose("V5", q, self.m, self.peers)[0], 50)
        self.assertEqual(choose("V5", replace(q, minimum=1), self.m, self.peers)[0], 50)
        for v in VERSIONS[3:]:
            for forecast in (None, 23.8, 24):
                self.assertEqual(choose(v, replace(q, original=forecast), self.m, self.peers)[0], 50)
            self.assertEqual(choose(v, q, replace(self.m, long=54), self.peers)[0], 50)

    def test_gap_and_preemption_are_not_successes(self):
        tail = dict(started_at=10, samples=[dict(seconds=i, temperature=22.8) for i in (0, 300, 750)])
        row = dict(below_target_cooling=tail)
        self.assertEqual(observed(row, 760, None), (None, "truncated"))
        self.assertEqual(observed(row, 311, 310), (None, "restart"))
        self.assertEqual(observed(row, 311, None), (22.8, "observed"))

    def test_incomplete_and_future_training_cannot_enter(self):
        s = dict(started_at=1000, ended_at=4601, end_reason="LOWER_REACHED",
                 samples=[dict(seconds=i*300, temperature=23-i*.02, outdoor_temperature=-2)
                          for i in range(13)])
        row = dict(preset="home", target_temperature=23, completed=True, below_target_cooling=s,
                   peak_confirmed=True, cycle_id="c", ended_at=1000)
        self.assertIsNone(local_tail([row]*3, 4601, -2, 23))
        self.assertIsNone(local_tail([row]*3, 4602, 10, 23))
        self.assertEqual(local_tail([row]*3, 4602, -2, 23).minimum_samples, 3)
        c = dict(accepted=True, ended_at=800)
        z = dict(c, end_reason="TARGET_REACHED")
        self.assertEqual(list(history([row], {"c": c}, {"c": z}, 4601)), [])
        s["samples"][3]["seconds"] += 80
        self.assertIsNone(local_tail([row]*3, 4602, -2, 23))

    def test_post_peak_risk_and_area(self):
        r = metrics([(0, 22.4), (5, 22.6), (10, 23.5), (20, 22.6)], 23, 22.5)
        self.assertTrue(r["risk"])
        self.assertFalse(r["floor_risk"])
        self.assertAlmostEqual(r["below_minutes"], 2.5)
        self.assertTrue(r["in_band"])
        self.assertGreater(r["excess_degree_minutes"], 0)
        self.assertEqual(path(self.m, 22.6, 50, 23.5, 23, 140)[-1], (140, 23.5))

    def test_climate_identity(self):
        with self.assertRaises(ValueError):
            run({"climate": {"entity_id": "a"}}, {"climate": {"entity_id": "b"}})

    def test_end_to_end_separates_stress_calendar_and_fallback(self):
        # Fixed UTC midnight minus eight hours is 01:00 KST. Related: morning_optimization_replay.py.
        start = 1704067200 - 8 * 3600
        off = start + 3000
        h = dict(started_at=start, off_at=off, cycle_id="a", preset="home", outdoor_start=-2,
                 target_temperature=23, cold_tolerance=.5, hot_tolerance=.5, sunrise_saving=False,
                 automatic_saving=dict(kind="workday", deadline=start + 7 * 3600))
        limits = dict(configured_minimum=25, applied_minimum=45)
        pc = dict(predictions={"curve": 23.7}, off_control=dict(reserved_runtime_shutdown_limits=limits))
        c = dict(curve_type="WARM_HEATING", id="a", manual_excluded=False, start_temperature=22.6,
                 peak_temperature=23.5, off_reason="PREDICTIVE_STOP", buckets=[],
                 analysis=dict(prediction_comparison=pc))
        climate = dict(entity_id="room")
        learning = dict(climate=climate, heating_holds=dict(rows=[h]), cycles=dict(rows=[c]))
        events = [dict(kind="heater", at=t, data=dict(on=on)) for t, on in ((start, True), (off, False))]
        prediction = dict(climate=climate, recorder_history=dict(records={"room": []}),
                          operation_history=dict(events=events), period=dict(end=start+9*3600))
        cases = run(learning, prediction)["cases"]
        self.assertEqual([x["group"] for x in cases], ["workday", "stress-08", "virtual-07", "virtual-09"])
        self.assertTrue(all(x["verified"] for x in cases))
        self.assertEqual(len(summarize(cases)), 24)
        self.assertTrue(all(r["minutes"] == 50 for x in cases for r in x["models"].values()))

    def test_unchanged_score_at_original_stop_and_weather_sensitivity(self):
        r = score("V0", self.q, self.m, self.peers)
        self.assertEqual(r["peak"], self.q.original)
        self.assertGreater(r["sensitivity"][0], r["end"])
        self.assertLess(r["sensitivity"][1], r["end"])
        self.assertEqual(r["cost"], self.q.run + self.q.minimum)
        self.assertEqual(choose("V5", self.q, replace(self.m, errors=2), self.peers)[1], "few_errors")
