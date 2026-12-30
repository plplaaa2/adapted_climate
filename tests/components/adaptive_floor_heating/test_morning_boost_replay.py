"""Tests for paired morning dose comparisons. Related: tests/morning_boost_replay.py."""

from dataclasses import replace
import unittest

from tests import morning_boost_replay as sim


# Keep candidate decisions separate from future verification data.
# Related: morning_guard_replay.py and morning_curve_replay.py.
class BoostReplayTests(unittest.TestCase):
    def setUp(self):
        self.q = sim.base.Case(22.6, 23, 22.5, 23.5, -3, 50, 300, 25, 30, 48, 23.4,
                               {0: 22.6, 45: 22.8, 50: 22.9})
        self.peer = sim.Peer(-2, 60, .4, 200., .2, 100., True, .3)
        self.cal = dict(factor=1., share=.5)
        self.m = sim.cr.Model([], {}, {i: (-.02, 0, 0) for i in range(100)},
                              {i: (-.015, 0, 0) for i in range(100)}, "frozen",
                              .025, 60., .5, 30., 80., [])
        self.h = dict(cycle_id=1, preset="home", target_temperature=23, started_at=1, off_at=10,
                      completed=True, peak_confirmed=True, outdoor_start=-2,
                      below_target_cooling=dict(started_at=1000, ended_at=1650, samples=[
                          dict(seconds=0, temperature=23), dict(seconds=300, temperature=22.8),
                          dict(seconds=600, temperature=22.6)]))
        self.c = dict(accepted=True, ended_at=300, peak_at=100, peak_temperature=23.5,
                      off_temperature=22.9)

    def test_prefix_freeze(self):
        for cutoff in [300, 1000, 1650]:
            self.assertFalse(sim.peers([self.h], {1: self.c}, cutoff, 23, 22.5))
        past = sim.peers([self.h], {1: self.c}, 1651, 23, 22.5)
        self.assertEqual(len(past), 1)
        self.assertTrue(past[0].hit)
        self.assertEqual(past[0].first, 10)

    def test_gap_cannot_establish_late_hit(self):
        self.h["below_target_cooling"]["samples"].pop(1)
        self.assertEqual(len(sim.continuous(self.h, 2000)), 1)
        self.assertFalse(sim.peers([self.h], {1: self.c}, 2000, 23, 22.5)[0].hit)

    def test_no_later_slope(self):
        c = {"analysis": {"start_trace": {"request": {"at": 300, "temperature_slope": -.4}}}}
        self.assertIsNone(sim.slope(c, 299))
        self.assertIsNone(sim.slope(c, 601))
        self.assertAlmostEqual(sim.slope(c, 301), .4)

    def test_paired_censoring(self):
        censored = replace(self.peer, first=90, hit=False)
        rates, n = sim.risk_panel(self.q, [self.peer]*3+[censored], self.cal, .025, 1.)
        self.assertEqual(n, 3)
        self.assertEqual(rates, [1., 0., 0.])
        rates, n = sim.risk_panel(self.q, [self.peer]*2+[censored], self.cal, .025, 1.)
        self.assertEqual(n, 2)
        self.assertEqual(rates, [None]*3)

    def test_adverse_weather_increases_exposure(self):
        rows = [self.peer]*4
        normal = sim.risk_panel(self.q, rows, self.cal, .025, 1.)[0]
        fast = sim.risk_panel(self.q, rows, self.cal, .025, 1.2)[0]
        self.assertGreater(fast[1], normal[1])
        self.assertEqual(fast, sorted(fast, reverse=True))

    def test_separate_calibration_and_sparse_history(self):
        self.assertIsNone(sim.calibration(self.m, [self.peer]*2, self.q, None, True))
        calibrated, params = sim.calibration(self.m, [self.peer]*3, self.q, None, False)
        self.assertNotEqual(params["high"], params["lower_factor"])
        self.assertEqual(params["factor"], 1)
        self.assertNotEqual(calibrated.upper[0], self.m.upper[0])
        self.assertIsNone(sim.calibration(replace(self.m, lower={}), [self.peer]*3, self.q, None, True))

    def test_peak_ceiling_and_duration(self):
        opts = sim.options(replace(self.q, original=23.55), self.m, [self.peer]*4, None, True, 1.)
        self.assertEqual([r["minutes"] for r in opts], [50, 58, 62])
        self.assertEqual(opts[2]["reason"], "peak_cap")
        capped = sim.options(self.q, replace(self.m, maximum=57), [self.peer]*4, None, True, 1.)
        self.assertEqual(capped[1]["reason"], "runtime")

    def test_v15_prices_a_minimum_cycle(self):
        ref = dict(extra=0., risk=.4, minutes=50, reason="ok", low=22.65, margin=.2)
        small = dict(ref, extra=.2, minutes=58, risk=.2, low=22.8)
        large = dict(ref, extra=.3, minutes=62, risk=.1, low=22.9)
        cases = [ref, small, large]
        self.assertIs(sim.choose("V14", self.q, cases), small)
        self.assertIs(sim.choose("V15", self.q, cases), ref)
        self.assertIs(sim.choose("V15", replace(self.q, minimum=60), cases), large)
        self.assertIs(sim.choose("V15", self.q, [ref, dict(small, risk=0., reason="peak_cap")]), ref)

    def test_veto_cold_rebound_artifact(self):
        ref = dict(extra=0., risk=.6, minutes=50, reason="ok", low=22.9, margin=.2)
        small = dict(ref, extra=.2, minutes=58, risk=.1, low=22.71)
        for version in ("V14", "V15"):
            self.assertIs(sim.choose(version, self.q, [ref, small]), ref)

    def test_counterfactual_does_not_relabel_a_warm_restart(self):
        item = dict(deadline=2000, floor=22.5, target=23, restarts=1)
        new = dict(started_at=1750, cycle_id=2, target_temperature=23, start_reason="PREDICTIVE_START")
        result = sim.evidence(item, self.h, new, {2: dict(start_temperature=23.2)})
        self.assertTrue(result["restart"])
        self.assertFalse(result["aligned"])
        result = sim.evidence(item, self.h, new, {2: dict(start_temperature=22.6)})
        self.assertTrue(result["aligned"])

    def test_missing_tail_is_unknown(self):
        item = dict(deadline=3000, floor=22.5, target=23, restarts=0)
        self.h["below_target_cooling"]["samples"].pop()
        self.assertFalse(sim.evidence(item, self.h, None, {})["known"])

    def test_shift_sensitivity(self):
        self.assertAlmostEqual(sim.shift(.2, .025, 240, 1), 56)
        self.assertAlmostEqual(sim.shift(.2, .025, 240, 1, .5, 1.2), 28)
        self.assertEqual(sim.shift(0., .025, 240, 1), 0.)


if __name__ == "__main__":
    unittest.main()
