"""Pure thermostat decisions and input recovery; related: runtime.py, const.py."""

from dataclasses import dataclass
from math import isfinite
from typing import Any

from .const import (
    CONF_NATURAL_COOLING_START_HOUR, DEFAULT_NATURAL_COOLING_START_HOUR,
    CONF_MIN_OFF_MULTIPLIER, DEFAULT_MIN_OFF_MULTIPLIER, MAX_MIN_OFF_MULTIPLIER,
    CONF_CLIMATE_COMMAND_WAIT, DEFAULT_CLIMATE_COMMAND_WAIT, MAX_CLIMATE_COMMAND_WAIT,
    CONF_COLD_TOLERANCE, CONF_HOT_TOLERANCE, CONF_MIN_OFF, CONF_MIN_ON,
    CONF_HEAT_HOT_TOLERANCE, DEFAULT_HEAT_HOT_TOLERANCE,
    CONF_SENSOR_TIMEOUT, DEFAULT_MIN_OFF, DEFAULT_MIN_ON, DEFAULT_SENSOR_TIMEOUT,
    CONF_HEATER_UNAVAILABLE_GRACE, DEFAULT_HEATER_UNAVAILABLE_GRACE, MAX_HEATER_UNAVAILABLE_GRACE,
    CONF_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES, DEFAULT_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES,
    MAX_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES,
    CONF_INITIAL_MAX_ON_MINUTES, MIN_INITIAL_MAX_ON_MINUTES, MAX_INITIAL_MAX_ON_MINUTES,
    DEFAULT_INITIAL_MAX_ON_MINUTES,
    CONF_PEAK_OBSERVATION_HOURS, DEFAULT_PEAK_OBSERVATION_HOURS,
    MIN_PEAK_OBSERVATION_HOURS, MAX_PEAK_OBSERVATION_HOURS,
    DEFAULT_AWAY_TEMPERATURE, DEFAULT_HOME_TEMPERATURE, DEFAULT_PREDICTION_MODE, DEFAULT_TARGET, DEFAULT_TOLERANCE,
    MAX_TARGET, MIN_TARGET,
    CONF_HOME_TEMPERATURE, CONF_AWAY_TEMPERATURE,
    OVERHEAT_RESET, OVERHEAT_TEMPERATURE,
)


@dataclass(frozen=True)
class Settings:
    """Validated, immutable control parameters in Celsius and seconds."""

    cold_tolerance: float = DEFAULT_TOLERANCE
    hot_tolerance: float = DEFAULT_TOLERANCE
    heat_hot_tolerance: float = DEFAULT_HEAT_HOT_TOLERANCE
    minimum_on_time: int = DEFAULT_MIN_ON
    minimum_off_time: int = DEFAULT_MIN_OFF
    sensor_timeout: int = DEFAULT_SENSOR_TIMEOUT
    peak_observation_hours: int = DEFAULT_PEAK_OBSERVATION_HOURS
    home_temperature: float = DEFAULT_HOME_TEMPERATURE
    away_temperature: float = DEFAULT_AWAY_TEMPERATURE
    heater_unavailable_grace: int = DEFAULT_HEATER_UNAVAILABLE_GRACE
    initial_maximum_on_minutes: int = DEFAULT_INITIAL_MAX_ON_MINUTES
    # Climate confirmation delay. Related: config_flow.py, runtime.py.
    climate_command_wait: int = DEFAULT_CLIMATE_COMMAND_WAIT
    # Preserve the legacy double wait for existing entries. Related: runtime.py, config_flow.py.
    minimum_off_multiplier: float = DEFAULT_MIN_OFF_MULTIPLIER
    # Minutes inside daylight. Related: runtime.py, config_flow.py.
    sunrise_delay_minutes: int = 60
    sunset_advance_minutes: int = 60
    # Diagnostic collection only; related: natural_cooling.py, config_flow.py.
    natural_cooling_start_hour: int = DEFAULT_NATURAL_COOLING_START_HOUR
    # Zero keeps manual reset after an external override; related: runtime.py, config_flow.py.
    external_override_auto_recovery_minutes: int = DEFAULT_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES

    @classmethod
    def from_options(cls, options: dict[str, Any]) -> "Settings":
        """Reject invalid settings before starting any actuator."""
        values = {}
        for key, lower, upper, integer in (
            (CONF_NATURAL_COOLING_START_HOUR, 12, 18, True),
            ("sunrise_delay_minutes", 0, 180, True),
            ("sunset_advance_minutes", 0, 180, True),
            (CONF_COLD_TOLERANCE, 0.1, 2.0, False),
            (CONF_HOT_TOLERANCE, 0.1, 2.0, False),
            (CONF_HEAT_HOT_TOLERANCE, 0.0, 2.0, False),
            (CONF_MIN_ON, 0, 3600, True),
            (CONF_INITIAL_MAX_ON_MINUTES, MIN_INITIAL_MAX_ON_MINUTES, MAX_INITIAL_MAX_ON_MINUTES, True),
            (CONF_MIN_OFF, 0, 3600, True),
            (CONF_MIN_OFF_MULTIPLIER, 0, MAX_MIN_OFF_MULTIPLIER, False),
            (CONF_SENSOR_TIMEOUT, 60, 3600, True),
            (CONF_CLIMATE_COMMAND_WAIT, 1, MAX_CLIMATE_COMMAND_WAIT, True),
            (CONF_HEATER_UNAVAILABLE_GRACE, 0, MAX_HEATER_UNAVAILABLE_GRACE, True),
            (CONF_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES, 0,
             MAX_EXTERNAL_OVERRIDE_AUTO_RECOVERY_MINUTES, True),
            (CONF_PEAK_OBSERVATION_HOURS, MIN_PEAK_OBSERVATION_HOURS,
             MAX_PEAK_OBSERVATION_HOURS, True),
            (CONF_HOME_TEMPERATURE, MIN_TARGET, MAX_TARGET, False),
            (CONF_AWAY_TEMPERATURE, MIN_TARGET, MAX_TARGET, False),
        ):
            value = options.get(key, getattr(cls(), key))
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not isfinite(value) or not lower <= value <= upper
                    or (key == CONF_MIN_OFF_MULTIPLIER and value != round(value, 1))
                    or (integer and value != int(value))):
                raise ValueError(key)
            values[key] = int(value) if integer else float(value)
            if key in (CONF_HOME_TEMPERATURE, CONF_AWAY_TEMPERATURE):
                values[key] = round(values[key], 1)
        return cls(**values)


@dataclass(frozen=True)
class Decision:
    """Desired heater state, explanation, and optional monotonic deadline."""

    heating: bool
    state: str
    deadline: float | None = None


def temperature_celsius(value: Any, unit: str | None, device_class: str | None) -> float | None:
    """Convert only finite temperature measurements; never use a cached fallback."""
    if device_class != "temperature" or unit not in ("°C", "°F") or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not isfinite(result):
        return None
    result = (result - 32) * 5 / 9 if unit == "°F" else result
    return result if isfinite(result) else None


class ThermostatController:
    """Keep thermostat intent separate from observed actuator state."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.mode = "off"
        self.preset = "home"
        self.target = DEFAULT_TARGET
        self.faults: set[str] = set()
        self.auto_external_override = False
        self.temperature: float | None = None
        self.last_report: float | None = None
        self.sensor_fault = False
        self.startup_off_seen = False
        self.stopping = False
        self.prediction_on = False
        self.prediction_mode = DEFAULT_PREDICTION_MODE

    # Accept the shared checked sensor snapshot; related: runtime.py and test_controller.py.
    def report_temperature(self, temperature: float | None, now: float) -> None:
        """Apply the runtime's validated snapshot, including its fallback decision."""
        self.temperature = temperature
        self.last_report = now if temperature is not None else None
        self.sensor_fault = temperature is None
        if temperature is not None and temperature >= OVERHEAT_TEMPERATURE:
            self.faults.add("overheat")

    def sensor_ready(self, now: float) -> bool:
        """Use the latest checked snapshot; runtime owns sensor validity timing."""
        return self.last_report is not None and not self.sensor_fault

    def set_target(self, value: Any) -> None:
        """Validate target changes without implicitly changing HVAC mode."""
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not isfinite(value) or not MIN_TARGET <= value <= MAX_TARGET):
            raise ValueError("Target temperature must be between 18 and 30°C")
        self.target = round(float(value), 1)

    # Clear external override independently of restart cooldown; related: runtime.py, storage.py.
    def set_mode(self, mode: str, now: float, heater: bool | None, changed_at: float) -> None:
        """Clear an eligible fault when the user selects HEAT or AUTO."""
        if mode not in ("off", "heat", "auto"):
            raise ValueError("Only OFF, HEAT and AUTO are supported")
        if mode in ("heat", "auto") and self.faults:
            resume_external = self.faults == {"external_override"}
            if (not self.sensor_ready(now) or heater is not False
                    or (not resume_external and now - changed_at < self.settings.minimum_off_time)
                    or ("overheat" in self.faults and self.temperature > OVERHEAT_RESET)):
                raise ValueError("Wait for valid temperature, confirmed OFF and the minimum OFF time")
            self.faults.clear()
            self.auto_external_override = False
        self.mode = mode

    # Apply the same band to thermostat, forecasts and learning. Related: runtime.py, predictive_off_control.py.
    def start_tolerance(self, mode: str | None = None) -> float:
        mode = self.mode if mode is None else mode
        tolerance = self.settings.cold_tolerance
        if mode == "auto" and self.prediction_on:
            reduction = {"eco": 0.0, "balanced": 0.1, "comfort": 0.2}.get(self.prediction_mode, 0.0)
            tolerance = max(0.0, round(tolerance - reduction, 4))
        return tolerance

    def stop_tolerance(self, mode: str | None = None) -> float:
        mode = self.mode if mode is None else mode
        if mode == "heat":
            return self.settings.heat_hot_tolerance
        return self.settings.hot_tolerance

    def stop_target(self, mode: str | None = None, *, sunrise: bool = False) -> float:
        return self.target if sunrise else self.target + self.stop_tolerance(mode)

    # Accept an AUTO stop target from daylight saving; related: runtime.py.
    def decide(self, now: float, heater: bool | None, changed_at: float,
               minimum_off_deadline: float | None = None, *,
               heating_stop_target: float | None = None,
               startup_settle: bool = False,
               startup_hold: bool = False) -> Decision:
        """Apply safety first, then hysteresis and minimum transition times.

        ``minimum_off_deadline`` may extend, but never shorten, the configured
        minimum OFF time after a measured heating run.
        """
        ready = self.sensor_ready(now)
        if self.temperature is not None and self.temperature >= OVERHEAT_TEMPERATURE:
            self.faults.add("overheat")
        if self.faults or self.sensor_fault or (heater is None and not startup_settle):
            return Decision(False, "FAULT")
        if self.stopping or self.mode == "off":
            return Decision(False, "OFF")
        if not ready or heater is None or not self.startup_off_seen:
            if (startup_hold and heater is True and self.startup_off_seen
                    and self.temperature is not None):
                stop_target = (self.stop_target()
                               if heating_stop_target is None else heating_stop_target)
                if self.temperature >= stop_target:
                    return Decision(False, "IDLE")
                return Decision(True, "STARTUP_HOLD")
            return Decision(False, "STARTUP")
        if heater:
            stop_target = self.stop_target() if heating_stop_target is None else heating_stop_target
            if self.temperature >= stop_target:
                end = changed_at + self.settings.minimum_on_time
                return Decision(True, "WAIT_MIN_ON", end) if now < end else Decision(False, "IDLE")
            return Decision(True, "HEATING")
        if self.temperature <= self.target - self.start_tolerance():
            end = changed_at + self.settings.minimum_off_time
            if minimum_off_deadline is not None and isfinite(minimum_off_deadline):
                end = max(end, minimum_off_deadline)
            return Decision(False, "WAIT_MIN_OFF", end) if now < end else Decision(True, "HEATING")
        return Decision(False, "IDLE")
