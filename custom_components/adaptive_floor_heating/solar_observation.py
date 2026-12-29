"""Observe solar temperature rises; related: curve_learning.py, runtime.py, curve_storage.py."""

from dataclasses import dataclass, field

from .curve_types import CurveResult

SOLAR_START_DELAY_SECONDS = 3600
SOLAR_RISE_MINIMUM_C = 0.1
SOLAR_RISE_MINIMUM_SPAN_SECONDS = 10 * 60
SOLAR_RISE_WINDOW_SECONDS = 3600

# Record three weather patterns without changing sunny-only prediction evidence.
# Related: runtime.py, departure_cooling.py, frontend/panel.js, curve_storage.py.
SOLAR_WEATHER_PATTERNS = {
    "sunny": "sunny",
    "partlycloudy": "cloudy", "cloudy": "cloudy", "fog": "cloudy",
    "windy-variant": "cloudy",
    "rainy": "rain_snow", "pouring": "rain_snow", "snowy": "rain_snow",
    "snowy-rainy": "rain_snow", "hail": "rain_snow",
    "lightning": "rain_snow", "lightning-rainy": "rain_snow",
}

# Collect one continuously covered early-rise window; related: runtime.py, curve_storage.py.
# Preserve weather and recent heating context for Issue #31; related: runtime.py, curve_api.py.
@dataclass
class SolarGainObservation:
    sunrise_at: float
    samples: list = field(default_factory=list)
    minimum_temperature: float | None = None
    minimum_at: float | None = None
    rise_candidate_at: float | None = None
    rise_candidate_temperature: float | None = None
    rise_started_at: float | None = None
    rise_detected_at: float | None = None
    rise_detected_temperature: float | None = None
    window_ended_at: float | None = None

    @property
    def starts_at(self) -> float:
        return self.sunrise_at + SOLAR_START_DELAY_SECONDS

    # Add optional weather diagnostics while preserving existing timing and sunny evidence.
    # Related: runtime.py, curve_storage.py, frontend/panel.js.
    def sample(self, now, temperature, elevation, sunny, *, weather_state=None, outdoor_temperature=None,
               heater_off_at=None, heater_peak_at=None, heater_peak_temperature=None):
        if self.window_ended_at is not None:
            return True
        sample = {
            "at": now, "temperature": temperature, "elevation": elevation, "sunny": sunny,
            "weather_state": weather_state, "weather_pattern": SOLAR_WEATHER_PATTERNS.get(weather_state),
            "outdoor_temperature": outdoor_temperature, "heater_off_at": heater_off_at,
            "heater_peak_at": heater_peak_at, "heater_peak_temperature": heater_peak_temperature,
        }
        self.samples.append(sample)
        if self.rise_started_at is None:
            if self.minimum_temperature is None or temperature < self.minimum_temperature:
                self.minimum_temperature, self.minimum_at = temperature, now
                self.rise_candidate_at = self.rise_candidate_temperature = None
            elif temperature > self.minimum_temperature:
                if self.rise_candidate_at is None:
                    self.rise_candidate_at = now
                    self.rise_candidate_temperature = temperature
                if (now - self.starts_at >= SOLAR_RISE_MINIMUM_SPAN_SECONDS
                        and temperature - self.minimum_temperature >= SOLAR_RISE_MINIMUM_C):
                    self.rise_started_at = self.rise_candidate_at
                    self.rise_detected_at = now
                    self.rise_detected_temperature = temperature
            else:
                self.rise_candidate_at = self.rise_candidate_temperature = None
        if (self.rise_started_at is not None
                and now - self.rise_started_at >= SOLAR_RISE_WINDOW_SECONDS):
            self.window_ended_at = now
            return True
        return False

    def result(self, now, mode, preset):
        rise_start_at = self.rise_started_at
        baseline = self.minimum_temperature
        ended_at = self.window_ended_at if self.window_ended_at is not None else now
        rise_samples = [sample for sample in self.samples if sample["at"] >= rise_start_at]
        buckets = {
            index: right["temperature"] - left["temperature"]
            for index, (left, right) in enumerate(zip(rise_samples, rise_samples[1:]))
            if right["at"] <= ended_at
        }
        # Keep the observed window end separate from an unconfirmed natural peak.
        observation = {
            "sunrise_at": self.sunrise_at,
            "rise_baseline_at": self.minimum_at,
            "rise_started_at": rise_start_at,
            "rise_detected_at": self.rise_detected_at,
            "rise_baseline_temperature": baseline,
            "rise_started_temperature": next(
                sample["temperature"] for sample in rise_samples if sample["at"] == rise_start_at
            ),
            "rise_detected_temperature": self.rise_detected_temperature,
            "window_ended_at": ended_at,
            "window_end_temperature": rise_samples[-1]["temperature"],
            "window_seconds": SOLAR_RISE_WINDOW_SECONDS,
        }
        return CurveResult(
            f"solar-{int(self.sunrise_at)}", "SOLAR_GAIN", "RISE_DETECTED", "NOT_APPLICABLE",
            "RISE_WINDOW_COMPLETE", mode, rise_start_at, None, None, ended_at,
            buckets, None, None, preset,
            start_temperature=next(sample["temperature"] for sample in rise_samples
                                   if sample["at"] == rise_start_at),
            solar_samples=self.samples, solar_observation=observation,
        )
