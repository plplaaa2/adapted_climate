"""Check bounded diagnostic evidence and legacy isolation; related: extension_history.py, storage.py."""

from copy import deepcopy
import unittest

from custom_components.adaptive_floor_heating.extension_history import (
    ExtensionHistory, MAX_REVIEWS, valid_extension_history,
)
from custom_components.adaptive_floor_heating.storage import decode_state


def example_history():
    history = ExtensionHistory()
    history.ensure("cycle-1", 100)
    history.append(dict(at=2860, elapsed_minutes=46, interval=9, status="applied",
                        reason="DYNAMIC_EXTENSION", path="dynamic", decision="HEATING",
                        previous_plan=46, planned_minutes=51, granted_minutes=5,
                        curve_points=[[45, 1.35], [50, 1.5], [55, 1.65]]))
    return history.snapshot()


class ExtensionHistoryTests(unittest.TestCase):
    # Preserve attempts and plan changes while excluding polling. Related: runtime.py, panel.js.
    def test_polling_and_interpolation_do_not_consume_review_history(self):
        history = ExtensionHistory()
        history.ensure("cycle-1", 100)
        row = dict(example_history()["reviews"][0], status="not_evaluated",
                   reason="OUTSIDE_REVIEW_WINDOW", granted_minutes=0)
        for index in range(300):
            self.assertFalse(history.append(dict(row, at=3000+index,
                forecast=dict(predicted_peak=22+index/100))))
        self.assertEqual(history.snapshot()["reviews"], [])
        self.assertTrue(history.append(dict(row, command="off", decision="MAXIMUM_RUNTIME_LIMIT")))
        change = dict(at=3000, reason="RESERVATION_CREATED", before=None,
                      after=dict(planned_minutes=51))
        self.assertTrue(history.append(dict(row, plan_changes=[change])))
        attempt = dict(row, status="blocked", reason="NO_NEW_REPORT",
                       dynamic_reason="NO_NEW_REPORT", forecast=dict(predicted_peak=23))
        self.assertTrue(history.append(attempt))
        self.assertFalse(history.append(dict(attempt, at=3015, forecast=dict(predicted_peak=23.1))))
        restored = ExtensionHistory(history.snapshot())
        self.assertFalse(restored.append(attempt))
        self.assertTrue(restored.append(dict(attempt, interval=11)))
        self.assertTrue(restored.append(dict(attempt, interval=11, reason="NO_NEW_INTERVAL")))
        self.assertTrue(restored.append(dict(attempt, interval=11, temperature_report_at=3100)))
        self.assertEqual(restored.snapshot()["dropped"], 0)

    # Optional nested evidence never changes valid intent or the legacy history format. Related: storage.py.
    def test_nested_diagnostics_and_pending_plan_validation(self):
        from custom_components.adaptive_floor_heating.extension_history import restored_plan_changes
        change = dict(at=100, reason="SUNRISE_REPRICED", cycle_id="cycle-1",
                      before=dict(planned_minutes=65), after=dict(planned_minutes=30))
        history = ExtensionHistory(example_history())
        row = dict(history.snapshot()["reviews"][0], interval=10,
                   forecast=dict(outdoor_correction=.1, reaction_correction=-.05),
                   saving=dict(candidates=[dict(minutes=35, required_peak=23.1)]),
                   common=dict(reason="STALE_REPORT"), plan_changes=[change])
        self.assertTrue(history.append(row))
        self.assertTrue(valid_extension_history(history.snapshot()))
        self.assertFalse(history.append(dict(row)))
        drift = deepcopy(row)
        drift["forecast"]["outdoor_correction"] += .0000001
        self.assertFalse(history.append(drift))
        self.assertEqual(history.snapshot()["reviews"][-1]["forecast"]["outdoor_correction"], .1)
        self.assertEqual(restored_plan_changes([change]), [change])
        self.assertIsNone(restored_plan_changes([dict(change, before=[]) ]))
        self.assertIsNone(restored_plan_changes([change] * 33))
        self.assertIsNone(restored_plan_changes([dict(change, at=10**1000)]))
        row["forecast"]["outdoor_correction"] = float("nan")
        with self.assertRaises(ValueError):
            history.append(row)

    def test_dedup_restore_bounds_and_cycle_isolation(self):
        saved = example_history()
        history = ExtensionHistory(saved)
        row = dict(saved["reviews"][0], at=2861, elapsed_minutes=46.01)
        self.assertFalse(history.append(row))
        row["reason"] = "NOT_DUE"
        row["status"] = "not_evaluated"
        self.assertFalse(history.append(row))
        row["status"] = "blocked"
        self.assertTrue(history.append(row))
        for index in range(MAX_REVIEWS + 3):
            history.append(dict(row, interval=index + 10))
        snapshot = history.snapshot()
        self.assertEqual(len(snapshot["reviews"]), MAX_REVIEWS)
        self.assertEqual(snapshot["dropped"], 5)
        snapshot["reviews"][0]["curve_points"][0][1] = 99
        self.assertNotEqual(history.snapshot()["reviews"][0]["curve_points"][0][1], 99)
        self.assertEqual(saved, example_history())
        self.assertIsNone(history.snapshot("other"))
        history.ensure("next-cycle", 4000)
        self.assertEqual(history.snapshot()["reviews"], [])
        self.assertEqual(history.snapshot()["dropped"], 0)

    def test_invalid_or_unbounded_evidence_is_optional(self):
        for change in (dict(version=True), dict(reviews=[{}]), dict(dropped=-1),
                       dict(reviews=example_history()["reviews"] * (MAX_REVIEWS + 1)),
                       dict(started_at=float("nan")), dict(started_at=10**1000)):
            with self.subTest(change=list(change)):
                data = dict(example_history(), **change)
                self.assertFalse(valid_extension_history(data))
                self.assertIsNone(ExtensionHistory(data).snapshot())
        history = ExtensionHistory(example_history())
        with self.assertRaises(ValueError):
            history.append(dict(example_history()["reviews"][0], granted_minutes=float("inf")))
        self.assertEqual(history.snapshot(), example_history())

    def test_storage_roundtrip_and_corrupt_diagnostics_preserve_intent(self):
        history = example_history()
        control = dict(action="keep_plan", reason=None, comparable_cycles=6,
                       planned_minutes=51, forecast_available=True, extension_history=history)
        forecast = dict(off_control=control, predicted_peak=23.4)
        off = dict(off_at=3160, predictions={"curve": 23.4}, confidences={"curve": None},
                   comparison_counts={"curve": 0}, selected_model="curve", off_control=control)
        comparison = dict(actual_peak=23.5, predictions={"curve": 23.4}, errors={"curve": -.1},
                          off_control=control)
        plan = dict(model="runtime", planned_minutes=51, planned_off_at=3160,
                    off_learning_source="global", outdoor_temperature=None, stop_forecast=forecast)
        state = dict(schema_version=1, target=23, mode="auto", faults=[],
                     last_off_prediction=off, last_peak_comparison=comparison,
                     operating_state=dict(held_on=True, maximum_on_deadline=4000,
                         runtime_off_plan=plan, extension_history=history,
                         predictive_stop=dict(cycle_id="cycle-1", target=23.5, forecast=forecast,
                                              sunrise_saving=False)))
        original = deepcopy(state)
        restored = decode_state(state)
        self.assertEqual(restored["last_off_prediction"]["off_control"]["extension_history"], history)
        self.assertEqual(restored["last_peak_comparison"]["off_control"]["extension_history"], history)
        self.assertEqual(restored["operating_state"]["extension_history"], history)
        history["reviews"][0]["granted_minutes"] = float("nan")
        restored = decode_state(state)
        self.assertEqual((restored["mode"], restored["target"], restored["faults"]), ("auto", 23, []))
        self.assertIsNone(restored["operating_state"]["extension_history"])
        records = [restored["last_off_prediction"], restored["last_peak_comparison"],
                   restored["operating_state"]["runtime_off_plan"]["stop_forecast"],
                   restored["operating_state"]["predictive_stop"]["forecast"]]
        for record in records:
            self.assertNotIn("extension_history", record["off_control"])
        self.assertEqual(restored["operating_state"]["runtime_off_plan"]["planned_minutes"], 51)
        self.assertEqual(restored["operating_state"]["maximum_on_deadline"], 4000)
        # Missing legacy evidence stays missing rather than becoming a fabricated zero grant.
        original["last_off_prediction"]["off_control"].pop("extension_history")
        original["operating_state"].pop("extension_history")
        legacy = decode_state(original)
        self.assertNotIn("extension_history", legacy["last_off_prediction"]["off_control"])
        self.assertIsNone(legacy["operating_state"]["extension_history"])
