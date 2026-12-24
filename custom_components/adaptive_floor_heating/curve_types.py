"""Shared curve data types; related: curve_learning.py, solar_observation.py, history.py."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite

from .history import PeakTracker, TemperatureHistory

# Keep five-minute observation intervals consistent; related: curve_learning.py.
BUCKET_SECONDS = 300.0
CURVE_TYPES = (
    "WARM_HEATING", "PREDICTIVE_WARM_HEATING", "COOLING", "SOLAR_GAIN", "SUNRISE_HEATING",
)


@dataclass
class CurveCycle:
    """One observed heating episode with a separate post-peak cooling segment."""

    id: str
    started_at: float
    start_reason: str
    mode: str
    curve_type: str
    baseline: float
    last_temperature: float
    last_tick: float
    next_tick: float
    off_at: float | None = None
    off_temperature: float | None = None
    off_reason: str = "UNKNOWN"
    peak_at: float | None = None
    peak_temperature: float | None = None
    candidate_peak_at: float | None = None
    candidate_peak_temperature: float | None = None
    cooling_baseline: float | None = None
    cooling_last_temperature: float | None = None
    cooling_last_tick: float | None = None
    cooling_next_tick: float | None = None
    target_peak_temperature: float | None = None
    cooling_previous_report_temperature: float | None = None
    cooling_previous_report_at: float | None = None
    cooling_first_rise_temperature: float | None = None
    invalid_reason: str | None = None
    heating_buckets: dict[int, float] = field(default_factory=dict)
    cooling_buckets: dict[int, float] = field(default_factory=dict)
    heating_saved: bool = False
    preset: str = "home"
    on_history: TemperatureHistory = field(default_factory=TemperatureHistory)
    off_reports: list[tuple[float, float]] = field(default_factory=list)
    slope_at_off: float | None = None
    off_context: dict | None = None
    peak_tracker: PeakTracker | None = None
    sunrise_peak_excess: dict | None = None
    outdoor_temperature: float | None = None
    heating_outdoor_reports: list[tuple[float, float | None, float]] = field(default_factory=list)
    outdoor_mean: float | None = None
    outdoor_end: float | None = None
    cooling_outdoor_reports: list[tuple[float, float | None, float]] = field(default_factory=list)
    sunrise_saving: bool = False
    sunrise_prediction: dict | None = None
    hold_settings: dict | None = None
    hold_crossing: tuple[float, float | None, float] | None = None
    below_target_started: bool = False
    hold_maximum: tuple[float, float] | None = None
    hold_exclusion: str | None = None
    # Preserve the OFF threshold inputs from runtime.py for curve_storage.py.
    off_setpoint: float | None = None
    off_stop_tolerance: float | None = None
    minimum_heating_seconds: float | None = None
    # Freeze the acknowledged ON request across restart. Related: curve_tracker.py.
    start_request: dict | None = None
    # Diagnostic evidence only. Related: runtime.py, curve_tracker.py.
    start_trace: dict | None = None

    def heating_learning_checks(self) -> tuple[dict, ...]:
        """Use confirmed ON coverage only; related: runtime.py and curve_storage.py."""
        if self.minimum_heating_seconds is None:
            return ()
        minimum = self.minimum_heating_seconds
        duration = self.off_at - self.started_at if self.off_at is not None else None
        required = max(2, int(minimum // BUCKET_SECONDS) - 1)
        count = (sum((index + 1) * BUCKET_SECONDS <= duration + 1e-6 for index in self.heating_buckets)
                 if duration is not None else 0)
        return (
            {"code": "HEATING_RUNTIME_BELOW_MINIMUM", "actual": duration / 60 if duration is not None else None,
             "min": minimum / 60, "unit": "minutes", "passed": duration is not None and duration + 1e-6 >= minimum},
            {"code": "INSUFFICIENT_ON_BUCKETS", "actual": count, "min": required,
             "unit": "buckets", "passed": count >= required},
        )


# Keep actual OFF measurements in five-minute intervals; related: runtime.py, curve_storage.py.
@dataclass
class BelowTargetCooling:
    cycle_id: str
    started_at: float
    lower_temperature: float
    minimum_temperature: float
    samples: list[dict] = field(default_factory=list)
    # Keep the rise guard across reloads. Related: curve_tracker.py.
    sunrise_saving: bool = False

    def report(self, now: float, temperature: float, outdoor_temperature: float | None) -> bool:
        seconds = now - self.started_at
        if self.samples and seconds <= self.samples[-1]["seconds"]:
            return False
        sample = {"seconds": seconds, "temperature": temperature, "outdoor_temperature": outdoor_temperature}
        if len(self.samples) > 1 and seconds // BUCKET_SECONDS == self.samples[-1]["seconds"] // BUCKET_SECONDS:
            self.samples[-1] = sample
        else:
            self.samples.append(sample)
        self.minimum_temperature = min(self.minimum_temperature, temperature)
        return temperature <= self.lower_temperature + 1e-6

    def dump(self) -> dict:
        """Serialize below-target cooling progress for restart persistence."""
        return {
            "cycle_id": self.cycle_id, "started_at": self.started_at,
            "lower_temperature": self.lower_temperature,
            "minimum_temperature": self.minimum_temperature,
            "samples": [dict(sample) for sample in self.samples],
            "sunrise_saving": self.sunrise_saving,
        }

    @classmethod
    def restore(cls, data: dict) -> "BelowTargetCooling":
        if (not isinstance(data, dict) or not isinstance(data.get("cycle_id"), str)
                or not data["cycle_id"] or not isinstance(data.get("samples"), list)):
            raise ValueError("Invalid BelowTargetCooling payload")
        for key in ("started_at", "lower_temperature", "minimum_temperature"):
            value = data.get(key)
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"Invalid BelowTargetCooling {key}")
        samples = []
        for sample in data["samples"]:
            if (not isinstance(sample, dict)
                    or type(sample.get("seconds")) not in (int, float) or not isfinite(sample["seconds"])
                    or type(sample.get("temperature")) not in (int, float) or not isfinite(sample["temperature"])
                    or (sample.get("outdoor_temperature") is not None
                        and (type(sample["outdoor_temperature"]) not in (int, float)
                             or not isfinite(sample["outdoor_temperature"])))):
                raise ValueError("Invalid BelowTargetCooling sample")
            samples.append({
                "seconds": float(sample["seconds"]),
                "temperature": float(sample["temperature"]),
                "outdoor_temperature": (float(sample["outdoor_temperature"])
                                        if sample.get("outdoor_temperature") is not None else None),
            })
        return cls(
            data["cycle_id"], float(data["started_at"]),
            float(data["lower_temperature"]), float(data["minimum_temperature"]), samples,
            data.get("sunrise_saving") is True,
        )


@dataclass(frozen=True)
class CurveResult:
    """Persistable result from one complete curve segment."""

    cycle_id: str
    curve_type: str
    start_reason: str
    off_reason: str
    end_reason: str
    mode: str
    started_at: float
    off_at: float | None
    peak_at: float | None
    ended_at: float
    buckets: dict[int, float]
    residual_rise: float | None
    invalid_reason: str | None
    preset: str = "home"
    off_profile: dict | None = None
    # Preserve measured context for accepted and rejected segments; related: curve_storage.py.
    start_temperature: float | None = None
    off_temperature: float | None = None
    peak_temperature: float | None = None
    slope_at_off: float | None = None
    peak_confirmation_drop: float | None = None
    peak_confirmation_reports: int | None = None
    sunrise_peak_excess: dict | None = None
    peak_confirmation_extra_drop: float | None = None
    # Outdoor temperature at confirmed ON for the runtime/peak model.
    outdoor_temperature: float | None = None
    target_peak_temperature: float | None = None
    observed_peak_temperature: float | None = None
    automatic_restart: bool = False
    cooling_outdoor_groups: dict[int, str] = field(default_factory=dict)
    sunrise_saving: bool = False
    sunrise_prediction: dict | None = None
    heating_hold: dict | None = None
    outdoor_mean: float | None = None
    outdoor_end: float | None = None
    solar_samples: list | None = None
    solar_observation: dict | None = None
    off_setpoint: float | None = None
    off_stop_tolerance: float | None = None
    heating_learning_checks: tuple[dict, ...] = ()
    # Carry the originating prediction into cycle analysis. Related: curve_storage.py.
    start_request: dict | None = None
    # Time-weighted weather per complete cooling interval. Related: curve_tracker.py.
    cooling_weather: dict[int, float] = field(default_factory=dict)
    # Keep threshold starts out of predictive training. Related: curve_storage.py.
    start_trace: dict | None = None


@dataclass(frozen=True)
class StopTargetSample:
    off_at: str
    ended: float
    start: float
    target: float
    outdoor: float | None
    error: float
    shortfall_extended: bool
