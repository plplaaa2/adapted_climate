"""Shadow ON forecasts. Related: start_minimum.py, runtime.py, curve_storage.py."""
from types import SimpleNamespace
import unittest

from custom_components.adaptive_floor_heating.curve_learning import CurveStandards
from custom_components.adaptive_floor_heating.history import TemperatureSample
from custom_components.adaptive_floor_heating.start_learning import StartTrace, delay_context, start_summary
from custom_components.adaptive_floor_heating.start_minimum import minimum_errors, minimum_forecast


class StartMinimumTests(unittest.TestCase):
    def setUp(self):
        self.context = delay_context(23, 22.7, 22.5)
        self.row = dict(temperature=22.7, at=10000, threshold=22.5, predicted_minimum=22.6,
                        delay_estimate=dict(context=self.context, estimated_minutes=10))
        model = CurveStandards()
        model.buckets["COOLING"] = {0: (-.05, 3), 1: (-.05, 3)}
        self.store = SimpleNamespace(model=model, start_records=[],
                                     below_bins={i: [(-.15, None)]*3 for i in range(2)})

    def forecast(self, values=(), **kwargs):
        points = [TemperatureSample(1800-i*300, v) for i, v in enumerate(reversed(values))]
        return minimum_forecast(self.row, self.store, points[::-1], 1800, 0, **kwargs)

    def test_two_passive_curves_get_one_vote(self):
        model = self.store.model
        original = model.prediction_source, model.memory["COOLING"].last_source
        cold = self.forecast(below_at=10000, peak_at=10000)
        self.assertEqual(cold["status"], "single")
        self.assertAlmostEqual(cold["predicted_minimum"], 22.5)
        hybrid = self.forecast([22.8, 22.75, 22.7], below_at=10000, peak_at=10000)
        self.assertEqual(hybrid["status"], "hybrid")
        self.assertAlmostEqual(hybrid["predicted_minimum"], 22.55)
        self.assertFalse(hybrid["threshold_crossed"])
        self.assertEqual((model.prediction_source, model.memory["COOLING"].last_source), original)

    def test_matched_on_and_weather_require_complete_support(self):
        self.row["outdoor_temperature"] = 3
        self.context["outdoor"] = 3
        records = self.store.start_records
        for at in (1, 2, 3, 10001):
            records.append((at, dict(delay_context=self.context, _on_deltas=(-.1, -.1, -.2))))
        records.append((4, dict(delay_context=dict(self.context, outdoor=15), _on_deltas=(0, 0, 0))))
        records.append((5, dict(delay_context=self.context, _on_deltas=(-1,))))
        records.append((6, dict(delay_context=dict(self.context, group="recovery"), _on_deltas=(0, 0, 0))))
        self.row["delay_estimate"]["estimated_minutes"] = 12.5
        h = self.forecast([23.3, 23, 22.7], below_at=10000, peak_at=10000)
        self.assertEqual(h["status"], "hybrid")
        self.assertEqual(h["observed_samples"], 3)
        self.assertAlmostEqual(h["deltas"]["observed_on"], -.3)
        self.assertEqual(set(h["deltas"]), {"observed_on", "trend"})
        self.assertTrue(h["threshold_crossed"])
        self.assertEqual(h["sources"]["below_target"], "incomplete")
        self.assertEqual(h["sources"]["peak"], "incomplete")
        self.store.below_bins[2] = [(-.15, None)]*3
        robust = self.forecast([23.3, 23, 22.7], below_at=10000)
        self.assertAlmostEqual(robust["predicted_minimum"], 22.325)

    def test_rebound_noise_gaps_and_stale_reports(self):
        self.assertIn("trend", self.forecast([23.1, 23, 22.9, 22.8, 22.7, 22.8])["deltas"])
        for values in ([22.7, 22.8, 22.7], [22.7, 22.7, 22.6],
                       [23.2, 23.1, 23, 22.9, 22.7, 22.8, 22.9]):
            self.assertEqual(self.forecast(values)["status"], "unavailable")
        points = [TemperatureSample(t, 23-t/6000) for t in (0, 300, 1500, 1800)]
        for samples, reason in ((points, "gap"), (points[:2], "stale")):
            out = minimum_forecast(self.row, self.store, samples, 1800, 0)
            self.assertEqual(out["sources"]["trend"], reason)
        self.row["delay_estimate"]["estimated_minutes"] = None
        self.assertIsNone(self.forecast(peak_at=10000))

    def test_crossings_and_matched_errors(self):
        trace = StartTrace()
        row = dict(self.row, command="none", enabled=True, status="waiting", preset="home", target=23)
        self.assertTrue(trace.observe(dict(row, minimum_estimate={"threshold_crossed": False})))
        self.assertTrue(trace.observe(dict(row, at=10001, minimum_estimate={"threshold_crossed": True})))
        row["minimum_estimate"] = dict(status="hybrid", predicted_minimum=22.4)
        errors = minimum_errors(row, 22.3)
        self.assertEqual(errors, {"candidate_error": -.1, "baseline_error": -.3})
        row["predicted_minimum"] = None
        unpaired = minimum_errors(row, 22.2)
        self.assertIsNone(unpaired["baseline_error"])
        records = [(1, {"minimum_comparison": pair}) for pair in (errors, unpaired)]
        self.assertEqual(start_summary(records)["minimum_shadow"],
                         {"comparisons": 1, "baseline_mae": .3, "candidate_mae": .1})
        self.assertIsNone(minimum_errors(row, None))
        self.assertIsNone(minimum_errors({"last_forecast": row}, 22.4))
