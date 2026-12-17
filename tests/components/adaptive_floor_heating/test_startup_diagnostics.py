"""Verify startup diagnostic combinations; related: startup_diagnostics.py, runtime.py."""

import unittest

from custom_components.adaptive_floor_heating import startup_diagnostics


class StartupDiagnosticsTests(unittest.TestCase):
    def test_startup_status_and_waiting_for_each_readiness_combination(self):
        for sensor_ready, heater_ready, expected in (
            (False, False, "waiting_for_sensor_and_heater"),
            (False, True, "waiting_for_sensor"),
            (True, False, "waiting_for_heater"),
            (True, True, "settling"),
        ):
            with self.subTest(sensor_ready=sensor_ready, heater_ready=heater_ready):
                self.assertEqual(startup_diagnostics.startup_status(True, sensor_ready, heater_ready), expected)
                self.assertEqual(startup_diagnostics.startup_waiting(True, sensor_ready, heater_ready),
                                 not (sensor_ready and heater_ready))
                self.assertIsNone(startup_diagnostics.startup_status(False, sensor_ready, heater_ready))
                self.assertFalse(startup_diagnostics.startup_waiting(False, sensor_ready, heater_ready))

    def test_waiting_entities_excludes_confirmed_heaters_and_expired_grace(self):
        args = (False, False, "sensor.room", ["switch.a", "switch.b"], {"switch.a": True})
        self.assertEqual(startup_diagnostics.startup_waiting_entities(True, *args),
                         ["sensor.room", "switch.b"])
        self.assertEqual(startup_diagnostics.startup_waiting_entities(False, *args), [])
