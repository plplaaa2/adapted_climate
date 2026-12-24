"""Deterministic thermostat invariants; related: controller.py and storage.py."""

import unittest

from custom_components.adaptive_floor_heating.controller import Settings, ThermostatController, temperature_celsius
from custom_components.adaptive_floor_heating.storage import decode_state


class ControllerTests(unittest.TestCase):
    def model(self, temperature=22.5):
        model = ThermostatController(Settings())
        model.mode, model.target = "heat", 23.0
        model.startup_off_seen = True
        model.report_temperature(temperature, 0)
        return model

    # Exercise independent overrides and both mode gates. Related: controller.py.
    def test_regular_tolerances(self):
        model = self.model(22.75)
        model.mode = "auto"
        model.report_temperature(22.75, 1800)
        self.assertFalse(model.decide(1800, False, 0).heating)
        model.settings = Settings(cold_tolerance=.4, hot_tolerance=.3)
        self.assertEqual(model.start_tolerance(), .4)
        self.assertEqual(model.stop_target(), 23.3)
        model.settings = Settings(hot_tolerance=.6)
        model.preset = "away"
        self.assertEqual(model.start_tolerance(), .5)
        self.assertEqual(model.stop_target(), 23.6)
        model.preset, model.mode = "home", "heat"
        self.assertEqual(model.start_tolerance(), .5)
        self.assertEqual(model.stop_target(), 23)

    def test_auto_prediction_mode_start_tolerance(self):
        model = self.model(22.6)
        model.mode = "auto"
        model.prediction_on = True
        for prediction_mode, expected_tolerance, should_heat in (
            ("eco", 0.5, False),
            ("balanced", 0.4, True),
            ("comfort", 0.3, True),
        ):
            with self.subTest(prediction_mode=prediction_mode):
                model.prediction_mode = prediction_mode
                self.assertEqual(model.start_tolerance(), expected_tolerance)
                self.assertEqual(model.decide(1800, False, 0).heating, should_heat)
        model.prediction_on = False
        model.prediction_mode = "comfort"
        self.assertEqual(model.start_tolerance(), 0.5)
        self.assertFalse(model.decide(1800, False, 0).heating)
        model.prediction_on = True
        model.mode = "heat"
        self.assertEqual(model.start_tolerance(), 0.5)
        model.mode = "auto"
        model.settings = Settings(cold_tolerance=0.1)
        self.assertEqual(model.start_tolerance(), 0.0)

    def test_initial_off_and_startup_gate(self):
        model = ThermostatController(Settings())
        model.report_temperature(18, 0)
        self.assertFalse(model.decide(600, False, 0).heating)
        model.mode = "heat"
        self.assertEqual(model.decide(600, False, 0).state, "STARTUP")

    def test_minimum_off_exact_boundary(self):
        model = ThermostatController(Settings.from_options({"minimum_off_time": 2400}))
        model.mode, model.target, model.startup_off_seen = "heat", 23.0, True
        model.report_temperature(22.5, 2399)
        self.assertEqual(model.decide(2399, False, 0).state, "WAIT_MIN_OFF")
        self.assertTrue(model.decide(2400, False, 0).heating)

    def test_run_based_minimum_off_extends_configured_floor(self):
        model = self.model(22)
        # A 30-minute confirmed run requires a 60-minute coast even though
        # the configured base cooldown is only 30 minutes.
        for now in (800, 1600, 1799):
            model.report_temperature(22, now)
        self.assertEqual(
            model.decide(1_799, False, 0, minimum_off_deadline=3_600).state,
            "WAIT_MIN_OFF",
        )
        for now in (2500, 3300, 3600):
            model.report_temperature(22, now)
        self.assertTrue(model.decide(3_600, False, 0, minimum_off_deadline=3_600).heating)

    def test_minimum_on_exact_boundary(self):
        model = self.model(23.5)
        model.report_temperature(23.5, 800)
        self.assertTrue(model.decide(899, True, 0).heating)
        self.assertFalse(model.decide(900, True, 0).heating)

    def test_default_start_and_stop_offsets_are_half_a_degree(self):
        model = ThermostatController(Settings(minimum_on_time=0, minimum_off_time=0))
        model.mode, model.target, model.startup_off_seen = "heat", 23.0, True
        model.report_temperature(22.5, 0)
        self.assertTrue(model.decide(1, False, 0).heating)
        # Normal HEAT stops exactly at target; AUTO keeps its 0.5°C base band.
        model.report_temperature(23.0, 2)
        self.assertFalse(model.decide(3, True, 1).heating)
        model.mode = "auto"
        model.report_temperature(23.49, 4)
        self.assertTrue(model.decide(5, True, 1).heating)
        model.report_temperature(23.5, 6)
        self.assertFalse(model.decide(7, True, 1).heating)

    def test_stop_threshold_policies_match_original_mode_formulas(self):
        model = ThermostatController(Settings(minimum_on_time=0, minimum_off_time=0,
                                              hot_tolerance=0.4, heat_hot_tolerance=0.2))
        model.target, model.startup_off_seen = 23.0, True
        for mode, tolerance in (("heat", .2), ("auto", .4)):
            with self.subTest(mode=mode):
                model.mode = mode
                self.assertEqual(model.stop_tolerance(), tolerance)
                self.assertEqual(model.stop_target(), 23.0 + tolerance)
                self.assertEqual(model.stop_target("auto"), 23.0 + .4)
                self.assertEqual(model.stop_target("auto", sunrise=True), 23.0)
                model.report_temperature(model.stop_target() - .01, 1)
                self.assertTrue(model.decide(1, True, 0).heating)
                model.report_temperature(model.stop_target(), 2)
                self.assertFalse(model.decide(2, True, 0).heating)

    def test_band_retains_observed_state(self):
        model = self.model(23.0)
        self.assertTrue(model.decide(600, True, 0).heating)
        self.assertFalse(model.decide(600, False, 0).heating)

    def test_off_and_overheat_override_minimum_on(self):
        model = self.model(22)
        model.set_mode("off", 1, True, 0)
        self.assertFalse(model.decide(1, True, 0).heating)
        model.mode = "heat"
        model.report_temperature(35, 2)
        self.assertFalse(model.decide(2, True, 0).heating)
        self.assertIn("overheat", model.faults)

    # The runtime owns missing-check timing; related: runtime.py and test_runtime.py.
    def test_checked_snapshot_controls_fault_and_recovery(self):
        model = self.model()
        self.assertTrue(model.sensor_ready(10000))
        model.report_temperature(None, 1)
        self.assertFalse(model.sensor_ready(1))
        model.report_temperature(22, 10)
        self.assertTrue(model.sensor_ready(10))

    def test_sensor_recovery_does_not_clear_latches(self):
        model = self.model(35)
        model.report_temperature(None, 1)
        model.report_temperature(33, 10)
        model.report_temperature(33, 40)
        self.assertIn("overheat", model.faults)
        with self.assertRaises(ValueError):
            model.set_mode("heat", 40, False, 1)
        for now in (800, 1600, 1801):
            model.report_temperature(33, now)
        model.set_mode("heat", 1801, False, 1)
        self.assertFalse(model.faults)

    # Other faults and invalid sensors retain their recovery guards; related: runtime.py.
    def test_auto_recovery_still_checks_fault_origin_and_sensor(self):
        cases = (
            (True, {"external_override", "overheat"}, 22),
            (True, {"external_override"}, None),
        )
        for auto_override, faults, temperature in cases:
            with self.subTest(auto_override=auto_override, faults=faults, temperature=temperature):
                model = self.model(temperature)
                model.mode = "off"
                model.auto_external_override = auto_override
                model.faults = faults.copy()
                with self.assertRaises(ValueError):
                    model.set_mode("auto", 1, False, 0)
                self.assertEqual(model.mode, "off")
                self.assertEqual(model.faults, faults)

    def test_external_override_recovery_for_auto_and_heat(self):
        for mode in ("auto", "heat"):
            with self.subTest(mode=mode):
                model = self.model(22)
                model.mode = "off"
                model.faults = {"external_override"}
                model.set_mode(mode, 1, False, 0)
                self.assertFalse(model.faults)
                self.assertEqual(model.decide(1, False, 0).state, "WAIT_MIN_OFF")

    def test_target_change_preserves_mode_and_minimum_time(self):
        model = self.model(23)
        model.set_target(20)
        self.assertEqual(model.mode, "heat")
        self.assertEqual(model.decide(5, True, 0).state, "WAIT_MIN_ON")
        for value in (True, float("nan"), 4, 31, "23"):
            with self.assertRaises(ValueError):
                model.set_target(value)

    def test_temperature_conversion_and_invalid_values(self):
        self.assertEqual(temperature_celsius("68", "°F", "temperature"), 20)
        for value, unit, kind in (("NaN", "°C", "temperature"), ("inf", "°C", "temperature"),
                                  ("unavailable", "°C", "temperature"), ("20", "K", "temperature"),
                                  ("20", "°C", "humidity"), (True, "°C", "temperature")):
            self.assertIsNone(temperature_celsius(value, unit, kind))

    def test_initial_maximum_on_minutes_validates_boundaries(self):
        key = "initial_maximum_on_minutes"
        self.assertEqual(Settings.from_options({}).initial_maximum_on_minutes, 60)
        for value in (30, 60, 180):
            self.assertEqual(Settings.from_options({key: value}).initial_maximum_on_minutes, value)
        for value in (29, 181, 90.5):
            with self.assertRaises(ValueError):
                Settings.from_options({key: value})

    def test_settings_reject_invalid_values(self):
        defaults = Settings()
        self.assertEqual((defaults.home_temperature, defaults.away_temperature), (23.0, 18.0))
        self.assertEqual((defaults.cold_tolerance, defaults.hot_tolerance), (0.5, 0.5))
        self.assertEqual(defaults.heat_hot_tolerance, 0.0)
        configured = Settings.from_options({"home_temperature": 24.5, "away_temperature": 18.5})
        self.assertEqual((configured.home_temperature, configured.away_temperature), (24.5, 18.5))
        for data in ({"minimum_on_time": -1}, {"minimum_off_time": 1.5}, {"sensor_timeout": 0},
                     {"cold_tolerance": float("nan")}, {"hot_tolerance": True},
                     {"heat_hot_tolerance": -0.1},
                     {"home_temperature": 17.9}, {"away_temperature": 30.1}):
            with self.assertRaises(ValueError):
                Settings.from_options(data)

    def test_saved_state_validation(self):
        valid = {"schema_version": 1, "mode": "heat", "target": 23, "faults": ["overheat"]}
        self.assertEqual(decode_state(valid)["mode"], "heat")
        self.assertEqual(decode_state(valid)["preset"], "home")
        self.assertEqual(decode_state({**valid, "mode": "auto"})["mode"], "auto")
        migrated = decode_state({**valid, "auto_control": True})
        self.assertEqual(migrated["mode"], "auto")
        self.assertEqual(
            decode_state({**valid, "target": 23, "preset_temperature": 23}, home_temperature=24)["target"],
            24,
        )
        self.assertEqual(
            decode_state({**valid, "target": 22, "preset_temperature": 23}, home_temperature=24)["target"],
            22,
        )
        for data in (None, {}, {**valid, "schema_version": 2}, {**valid, "target": float("nan")},
                     {**valid, "mode": "fan_only"}, {**valid, "faults": ["unknown_fault"]},
                     {**valid, "auto_control": 1}):
            with self.assertRaises(ValueError):
                decode_state(data)
