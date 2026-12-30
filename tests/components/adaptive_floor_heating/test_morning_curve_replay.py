"""Exercise partial coverage, mixed weights and abstention. Related: tests/morning_curve_replay.py."""

from dataclasses import replace
import unittest

from tests import morning_curve_replay as sim


# Check that evidence ending at ON is withheld, independently of later diagnostics.
# Related: curve_api.py, tests/morning_optimization_replay.py.
class CurveReplayTests(unittest.TestCase):
    def setUp(self):
        self.q = sim.base.Case(22.6, 23, 22.5, 23.5, -2, 50, 275, 25, 33, 48, 23.5,
                               {0: 22.6, 40: 22.8, 45: 22.9, 50: 22.9})
        self.m = sim.Model([(50, .02, .6, 60, -2)]*4, {},
                           {i: (-.025, 0, 0) for i in range(80)},
                           {i: (-.02, 0, 0) for i in range(60)}, "historical_current",
                           .02, 60, .6, 35, 70, [(70, True)]*4)

    def test_weights_and_hard_fallback(self):
        self.assertEqual([sim.weight("V8", n) for n in (0, 2, 3, 5, 6, 9, 10, 19, 20)],
                         [0, 0, .3, .3, .5, .5, .7, .7, .9])
        rows = [(-.1, -1)]*3 + [(-.03, 10)]*6
        self.assertEqual(sim.mix("V7", rows[:2], 0, common=0), (0, 0, 2))
        self.assertAlmostEqual(sim.mix("V7", rows, 0)[0], -.1)
        self.assertEqual(sim.mix("V6", rows, 0)[1], 0)
        self.assertIsNone(sim.mix("V8", rows[:2], 0))
        self.assertEqual(sim.mix("V8", rows, -10)[1], 0)
        self.assertEqual(sim.mix("V8", rows, 4)[1], .3)

    def test_downweight_unreliable_local_history(self):
        rows = [(0., 10)]*20 + [(.15, 0)]*3 + [(0., 0)]*4
        self.assertLess(sim.mix("V9", rows, 0)[1], sim.mix("V8", rows, 0)[1])

    def test_frozen_time_and_gap(self):
        e = dict(kind="cooling_prediction", at=80, data=dict(generated_at=100, status="ready",
                 trajectory=[[0, 0], [5, -.1], [15, -.3]]))
        self.assertFalse(sim.frozen([e], 100))
        self.assertEqual(sim.frozen([e], 101), {0: -.1})
        self.assertFalse(sim.frozen([dict(e, at=200)], 150))

    def test_historical_snapshot_and_future_exclusion(self):
        b = dict(index=0, delta=-.05, samples=3)
        after = dict(current=[b, dict(b, index=1, samples=2), dict(b, index=2)])
        c = dict(id="a", accepted=True, preset="home", curve_type="COOLING", ended_at=100,
                 analysis=dict(learning=dict(applied=True, after=after)))
        self.assertEqual(sim.collect([c], [], [], 100, 23)[2], {})
        self.assertEqual(sim.collect([c], [], [], 101, 23)[2], {0: -.05})

    def test_target_crossing_and_missing_support(self):
        result = sim.cool(self.m, 23.0125, 5, 23)
        self.assertAlmostEqual(result["end"], 22.99)
        self.assertEqual([r[0] for r in result["steps"]], ["upper", "lower"])
        self.assertIsNone(sim.cool(replace(self.m, lower={}), 23.01, 5, 23))
        self.assertIsNone(sim.cool(replace(self.m, upper={1: (-.1, 0, 0)}), 23.1, 5, 23))

    def test_never_infer_survival_from_interrupted_tail(self):
        q = replace(self.q, horizon=340)
        ref = sim.at_stop(q, self.m, "V10", q.run, 1)
        self.assertIsNone(sim.exposure(q, replace(self.m, survival=[(5, False)]*5), ref, 1))
        self.assertEqual(sim.exposure(q, self.m, ref, 1), 1)
        self.assertEqual(sim.exposure(q, replace(self.m, survival=[(300, False)]*5), ref, 1), 0)

    def test_no_future_early_evidence(self):
        a = sim.decide(self.q, self.m, "V8")
        b = sim.decide(replace(self.q, original=30, temperatures={**self.q.temperatures, 50: 30}),
                       self.m, "V8")
        self.assertEqual(a[2], "shorter")
        self.assertEqual(a[0], b[0])

    def test_no_missing_trace_extrapolation(self):
        gap = replace(self.m, upper={})
        for v in sim.NEW:
            row = sim.evaluate(self.q, gap, v, None, 1)
            self.assertEqual(row["reason"], "gap")
            self.assertIsNone(row["reference"])
            self.assertEqual(row["minutes"], self.q.run)

    def test_only_v10_may_extend_within_cost_and_peak_cap(self):
        q = replace(self.q, horizon=310, learned=49)
        for v in sim.NEW[:-1]:
            self.assertEqual(sim.decide(q, self.m, v)[2], "hold")
        plan, ref, why = sim.decide(q, self.m, "V10")
        self.assertEqual(why, "longer")
        self.assertLessEqual(plan["extra"], .3)
        self.assertLess(plan["minutes"]-q.run, q.minimum)
        self.assertLess(plan["exposure"], ref["exposure"])
        self.assertEqual(sim.decide(replace(q, original=23.8), self.m, "V10")[2], "cost_hold")
        self.assertEqual(sim.decide(replace(q, minimum=4), self.m, "V10")[2], "cost_hold")

    def test_model_versions_are_disjoint(self):
        self.assertEqual(len(set(sim.ALL)), 11)
        self.assertEqual(len(sim.base.VERSIONS), 6)

    # Exclude only extreme training cells. Related: morning_curve_replay.py.
    def test_outer_fences_two_sided_and_sparse(self):
        self.assertEqual(sim.outliers([0]*6 + [5], .2), set())
        self.assertEqual(sim.outliers([0]*12 + [-.7, .7, .2, -.2], .2), {12, 13})
        self.assertEqual(sim.outliers(list(range(12)), .2), set())

    def test_trim_does_not_rewrite_cold_weather_and_frozen_curve(self):
        samples = [(0, -10)] * 7 + [(.7, -10)]
        raw = (self.m.heating, {0: samples}, {0: -.01}, {}, {0: samples}, "frozen", [])
        trimmed, removed = sim.trim_training(raw)
        self.assertEqual(len(removed), 2)
        self.assertEqual(len(raw[1][0]), 8)
        self.assertEqual(trimmed[1][0], [(0, -10)]*7)
        self.assertEqual(trimmed[2], {0: -.01})
        self.assertEqual(trimmed[4][0], [(0, -10)]*7)

    def test_filtered_samples_revert_to_common_per_bin(self):
        raw = (self.m.heating, {}, {0: -.04, 1: -.03},
               {0: [(0, 12)]*6 + [(0, -2)]*2 + [(.7, -2)], 1: [(-.1, -2)]*4},
               {}, "historical_current", [])
        trimmed, _ = sim.trim_training(raw)
        m = sim.build("V7", trimmed, self.q)
        self.assertEqual(m.upper[0], (-.04, 0, 2))
        self.assertAlmostEqual(m.upper[1][0], -.1)
        self.assertEqual(m.upper[1][1], 1)
