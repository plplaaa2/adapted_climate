"""Verify hybrid decomposition, missing/out-of-range evidence and persistence; related: peak_prediction.py, storage.py."""

from copy import deepcopy
import unittest
from unittest.mock import patch
from custom_components.adaptive_floor_heating.peak_prediction import ForecastCalibration, forecast, sample, valid_forecast
from custom_components.adaptive_floor_heating import peak_prediction
from custom_components.adaptive_floor_heating.storage import _decode_off_prediction, decode_state


def training(outdoors=True):
    return [sample(20, 20.2, 21.2 + .02*t, (55, 60, 65)[i % 3], t if outdoors else None, 100+i)
            for i, t in enumerate((-10, -5, 0, 5, 10, 15))]


def predict(rows=None, **changes):
    args = dict(start=20, temperature=20.2, minutes=60, outdoor=0, now=1000)
    args.update(changes)
    return forecast(training() if rows is None else rows, **args)


class HybridPeakTests(unittest.TestCase):
    # Prefer valid display evidence without mutating control or rewriting legacy records.
    # Related: peak_prediction.py, storage.py and runtime.py frozen OFF snapshots.
    def test_primary_snapshot_prefers_hybrid_and_preserves_runtime(self):
        from custom_components.adaptive_floor_heating.peak_prediction import primary_peak_snapshot, valid_peak_snapshot
        hybrid = predict()
        runtime = dict(model="runtime", source="prediction", predicted_peak=24.8, generated_at=1000)
        live = dict(off_model="runtime", predicted_peak=24.8, generated_at=1000,
                    residual_preview=hybrid, runtime_forecast=runtime)
        original = deepcopy(live)
        primary = primary_peak_snapshot(live)
        self.assertEqual(primary, dict(model="hybrid", source="residual_preview",
                                      predicted_peak=hybrid["predicted_peak"], generated_at=1000))
        self.assertEqual(live, original)
        for bad in (None, {}, {**hybrid, "predicted_peak": 99}):
            self.assertEqual(primary_peak_snapshot({**live, "residual_preview": bad}), runtime)
        for bad in (float("nan"), float("inf"), True, 10**400):
            self.assertFalse(valid_peak_snapshot({**runtime, "predicted_peak": bad}))
        saved = dict(off_at=1000, predictions={"curve": 24.8}, confidences={"curve": None},
                     comparison_counts={"curve": 0}, selected_model="curve", off_model="runtime")
        self.assertEqual(_decode_off_prediction(saved), saved)
        enriched = {**saved, "primary_forecast": primary, "runtime_forecast": runtime}
        self.assertEqual(_decode_off_prediction(enriched), enriched)
        self.assertEqual(_decode_off_prediction({**saved, "primary_forecast": {"broken": True}}), saved)

    # Reject every malformed numeric path without float-conversion exceptions or legacy rewrites.
    # Related: peak_prediction.py valid_forecast and storage.py _decode_off_prediction.
    def test_forecast_validation_bounds_numbers_before_float_conversion(self):
        hybrid = predict()
        weighted = {"kind": "weighted_residual_v1", "temperature": 20, "base_residual": 1,
                    "predicted_peak": 21, "sample_count": 3, "nearby_samples": 3, "weight_sum": 3}
        additive = {**hybrid, "kind": "additive_v1", "error_correction": 0}
        corrected = {**hybrid, "common_curve_minutes": 10, "common_curve_expected_rise": .1,
                     "common_curve_actual_rise": .2, "common_curve_correction": .1,
                     "common_curve_samples": 3, "predicted_peak": hybrid["predicted_peak"]+.1}
        invalid = (10**400, -(10**400), float("inf"), float("-inf"), float("nan"), True, "invalid")
        for original in (hybrid, weighted, additive, corrected):
            untouched = deepcopy(original)
            self.assertTrue(valid_forecast(original))
            for key, number in original.items():
                if type(number) not in (int, float):
                    continue
                for bad in invalid:
                    with self.subTest(kind=original["kind"], field=key, value_type=type(bad).__name__):
                        value = {**original, key: bad}
                        self.assertFalse(valid_forecast(value))
            self.assertEqual(original, untouched)

    # Check archived evidence and live corrections. Related: peak_prediction.py, history.py.
    def test_early_hold_and_restore(self):
        row = dict(sample(21, 22, 22.1, 69, -6, 100), delay=13)
        profile = peak_prediction.peak_profile(
            [dict(row, completed=i, delay=80, peak=23) for i in range(3)], 69, 100)
        self.assertIsNone(peak_prediction.control_hold(row, [row]))
        self.assertEqual(peak_prediction.control_hold(row, [row], profile=profile), "UNSUPPORTED_EARLY_PEAK")
        self.assertIsNone(peak_prediction.control_hold(row, [dict(row, completed=i) for i in (1, 2)],
                                                        profile=profile))
        value = predict()
        value.update(common_curve_minutes=45, common_curve_expected_rise=.3,
                     common_curve_actual_rise=.1, common_curve_correction=-.2, common_curve_samples=5)
        self.assertFalse(valid_forecast(value))
        value["predicted_peak"] -= .2
        self.assertTrue(valid_forecast(value))

    # Ignore tomorrow's sunrise and preserve exact threshold equality. Related: curve_storage.py.
    def test_archived_morning_excess(self):
        evidence = dict(ends_observation=True, mean_absolute_error=.3, predicted_peak=24,
                        threshold=.5, sunrise_at=90000)
        check = peak_prediction.solar_excess
        self.assertFalse(check(evidence, [90000], 5000, 9000, 25))
        self.assertFalse(check(evidence, [1000], 5000, 9000, 24.5))
        self.assertTrue(check(evidence, [1000], 5000, 9000, 24.51))
        self.assertFalse(check(dict(evidence, mean_absolute_error=.51), [1000], 5000, 9000, 25))

    # A sparse cold neighborhood must not manufacture a weather coefficient. Related: outdoor_learning.py.
    def test_sparse_weather_resists_single_duration_outlier(self):
        rows = [sample(20, 21, peak, minutes, 5, i) for i, (minutes, peak) in
                enumerate([(50, 22), (55, 22), (60, 24), (65, 22), (70, 22)])]
        result = predict(rows, outdoor=-10)
        self.assertEqual(result["outdoor_status"], "untrained")
        self.assertEqual(result["outdoor_correction"], 0)
        self.assertAlmostEqual(result["base_residual"], 2.7)

    # Preserve ordinary control and reject future or unbracketed peaks. Related: peak_prediction.py.
    def test_short_sunrise_fallback(self):
        rows = [sample(22.7, 22.2, 22.8, m, 1, i + 10) for i, m in enumerate((30.42, 35, 40))]
        short = [sample(22.6, 22.6, 22.8, 25, 6, 20), sample(22.7, 22.6, 23.3, 30, 8, 21)]
        args = dict(start=22.7, temperature=22.2, outdoor=1, now=100, minutes=26.13)
        evidence = {}
        run = peak_prediction.forecast_with_sunrise
        self.assertIsNone(run(rows, [], evidence=evidence, **args))
        self.assertEqual(evidence["reason"], "NO_DURATION_BRACKET")
        self.assertIsNone(run(rows, [dict(short[0], completed=101), short[1]], **args))
        result = run(rows, short, evidence=evidence, **args)
        self.assertIsNone(evidence["reason"])
        self.assertEqual(result, forecast(rows + short, **args))
        self.assertLess(result["predicted_peak"], 23)
        self.assertIsNone(run(rows, short, **dict(args, minutes=24)))
        self.assertIsNone(run(rows, short, **dict(args, minutes=41)))
        self.assertIsNone(run([], short, **args))
        args["minutes"] = 33
        self.assertEqual(run(rows, short, **args), forecast(rows, **args))

    # Check radius thresholds, missing readings and common fallback; related: peak_prediction.py.
    def test_weather_neighborhood_thresholds_and_fallback(self):
        select = peak_prediction.outdoor_neighborhood
        for radius in (1, 1.5, 2.5):
            rows = [radius] * 5 + [5.01, None]
            self.assertEqual(select(rows, 0, lambda row: row), [radius] * 5)
        self.assertEqual(select([5, 5, 5, 5.01, None], 0, lambda row: row), [5, 5, 5])
        self.assertIsNone(select([5, 5, None], 0, lambda row: row))
        self.assertIsNone(select([0] * 5, None, lambda row: row))

    # Verify distinct days, sparse safeguards and invalid weather. Related: outdoor_learning.py, departure_cooling.py.
    def test_shared_weather_selection(self):
        from custom_components.adaptive_floor_heating.departure_cooling import solar_deadline
        select = peak_prediction.outdoor_neighborhood
        info = {}
        rows = [(-.1, i) for i in range(5)] + [(4, 8), (True, 9), (float("nan"), 10)]
        self.assertEqual(select(rows, .1, lambda r: r[0], selection=info), rows[:5])
        self.assertEqual(info, {"outdoor_radius": 1, "outdoor_selected_samples": 5})
        self.assertIsNone(select(rows[:1] * 5, .1, lambda r: r[0], identity=lambda r: r[1], selection=info))
        self.assertEqual(info, {})
        days = []
        for temp, i in rows[:6]:
            day = (i + 1) * 86400
            rise = day + (7200 if temp == 4 else 4000)
            days.append({"solar_observation": {"sunrise_at": day, "rise_started_at": rise},
                         "solar_samples": [{"at": rise, "sunny": 1, "outdoor_temperature": temp}]})
        today = 12 * 86400
        self.assertEqual(solar_deadline(days, today, .1), today + 4000)
        self.assertEqual(solar_deadline(days[1:], today, .1), today + 7200)

    # Live residuals use the shared curve. Legacy records still decode. Related: peak_prediction.py.
    def test_common_weather_fallback_and_legacy_weighted_record(self):
        rows = [sample(20, 20.2, 21, minutes, 20, 100 + i)
                for i, minutes in enumerate((55, 60, 65))]
        common, distant = predict(rows, outdoor=None), predict(rows, outdoor=0)
        self.assertAlmostEqual(common["predicted_peak"], distant["predicted_peak"])
        self.assertEqual(common["nearby_samples"], 3)
        self.assertIsNone(predict([rows[0]] * 5, minutes=55, outdoor=20))
        saved = dict(kind="weighted_residual_v1", temperature=20.2, base_residual=.8,
                     predicted_peak=21, sample_count=3, nearby_samples=3, weight_sum=2)
        self.assertTrue(valid_forecast(saved))
        self.assertFalse(valid_forecast(dict(saved, predicted_peak=22)))

    def test_calibration_reuses_unchanged_samples_and_matches_uncached_fit(self):
        rows = [sample(22, 22.1 + (i % 5) * .03, 22.8 + (i % 7) * .05,
                       25 + (i % 20) * 2, -5 + i % 16, 100 + i) for i in range(60)]
        cache = ForecastCalibration()
        expected = [predict(rows, minutes=40, now=now) for now in (1000, 90000)]
        with patch.object(peak_prediction, "_fit_calibration", wraps=peak_prediction._fit_calibration) as fit:
            for now, original in zip((1000, 90000), expected):
                result = predict(rows, minutes=40, now=now, calibration=cache)
                self.assertEqual(result["calibration_samples"], original["calibration_samples"])
                self.assertAlmostEqual(result["predicted_peak"], original["predicted_peak"], places=10)
            self.assertEqual(fit.call_count, 1)
            predict(rows[1:], minutes=40, calibration=cache)
            self.assertEqual(fit.call_count, 2)

    def test_hybrid_interpolates_duration_specific_rise_and_refuses_short_extrapolation(self):
        rows = [sample(22, 22, 22 + rise, minutes, None, 100 + i)
                for i, (minutes, rise) in enumerate(((20, .6), (30, .8), (40, 1.6)))]
        hybrid = predict(rows, start=22, temperature=22, minutes=25)
        self.assertEqual(hybrid["kind"], "hybrid_v1")
        self.assertAlmostEqual(hybrid["base_residual"], .7)
        self.assertTrue(valid_forecast(hybrid))
        self.assertIsNone(predict(rows, minutes=19))

    def test_sum_and_future_label_independence(self):
        rows = training()
        before = deepcopy(rows)
        value = predict(rows)
        self.assertTrue(valid_forecast(value))
        self.assertEqual(rows, before)
        self.assertEqual(predict(rows+[sample(20, 20.2, 24, 60, -30, 2000)]), value)
        self.assertGreaterEqual(value['predicted_peak'], value['temperature'])

    # Verify adaptive boundaries and fallback to shared evidence; related: peak_prediction.py.
    def test_weather_uses_nearest_supported_neighborhood(self):
        rows = [sample(20, 20.2, peak, minutes, outdoor, 100 + i * 2 + j)
                for i, minutes in enumerate((55, 60, 65))
                for j, (peak, outdoor) in enumerate(((20.8, -0.1), (21.6, 0)))]
        cold, warm = predict(rows, outdoor=-0.01), predict(rows, outdoor=4.99)
        self.assertEqual(cold["outdoor_status"], "learned")
        self.assertEqual(predict(rows, outdoor=-5.11)["outdoor_correction"], 0)
        self.assertEqual(warm["outdoor_status"], "learned")
        # Separate selected rows from all outdoor records; related: peak_prediction.py, panel.js.
        self.assertEqual((cold["outdoor_radius"], cold["outdoor_selected_samples"]), (1, 6))
        self.assertEqual((warm["outdoor_radius"], warm["outdoor_selected_samples"], warm["outdoor_samples"]), (5, 3, 6))
        self.assertTrue(valid_forecast(warm))
        self.assertTrue(valid_forecast({k: v for k, v in warm.items() if k not in ("outdoor_radius", "outdoor_selected_samples")}))
        self.assertEqual(predict(rows, outdoor=5.01)["outdoor_status"], "untrained")
        self.assertLessEqual(abs(cold["outdoor_correction"]), .3)
        self.assertTrue(valid_forecast(predict(outdoor=-60, temperature=22)))

    def test_unknown_conditions_remain_unknown_and_insufficient_samples_fall_back(self):
        self.assertEqual(predict(outdoor=None)['outdoor_status'], 'missing')
        value = predict(training(False))
        self.assertEqual(value['outdoor_status'], 'untrained')
        self.assertEqual(value['outdoor_correction'], 0)
        evidence = {}
        self.assertIsNone(predict(training()[:2], evidence=evidence))
        self.assertEqual(evidence["reason"], "TOO_FEW_CYCLES")
        rows = [sample(20, 20.2, 21, 60, 5, i) for i in (10, 20, 30)]
        self.assertIsNone(predict(rows, evidence=evidence))
        self.assertEqual(evidence["reason"], "NO_DURATION_BRACKET")
        self.assertIsNone(predict(minutes=10))
        self.assertIsNone(predict(temperature=float('nan')))

    def test_correction_caps_and_durable_breakdown_reject_corruption(self):
        value = predict(temperature=23, outdoor=-50)
        self.assertTrue(valid_forecast(value))
        self.assertLessEqual(abs(value['predicted_peak']-value['temperature']-value['base_residual']), .500001)
        saved = dict(off_at=1000, predictions={'curve': value['predicted_peak']}, confidences={'curve': None},
                     comparison_counts={'curve': 0}, selected_model='curve', peak_forecast=value)
        self.assertEqual(_decode_off_prediction(saved), saved)
        self.assertNotIn("error_correction", value)
        old = {**value, "error_correction": .2, "predicted_peak": value["predicted_peak"] + .2}
        self.assertTrue(valid_forecast(old))
        legacy = {**saved, "off_model": "additive", "peak_forecast": {**value, "kind": "additive_v1", "error_correction": 0}}
        self.assertEqual(_decode_off_prediction(legacy), legacy)
        corrupt = deepcopy(saved)
        corrupt['peak_forecast']['predicted_peak'] += 1
        self.assertIsNone(_decode_off_prediction(corrupt))

    def test_new_feedback_is_separate_from_legacy_bias(self):
        state = dict(schema_version=1, target=23, mode='off', faults=[], preset='home',
                     prediction_mode='balanced', additive_feedback={'bias': .2, 'errors': [-.1]})
        restored = decode_state(state)
        self.assertEqual(restored['additive_feedback'], state['additive_feedback'])
        self.assertEqual(restored['prediction_bias']['curve'], 0)
        state["hybrid_feedback"] = {"bias": .3, "errors": [.1]}
        self.assertEqual(decode_state(state)["hybrid_feedback"], {"bias": 0, "errors": [.1]})
        state['additive_feedback']['bias'] = float('nan')
        self.assertEqual(decode_state(state)['additive_feedback'], {'bias': 0.0, 'errors': []})
