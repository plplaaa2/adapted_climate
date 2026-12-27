"""Track four five-minute heating curves; related: runtime.py, curve_storage.py, select.py."""

from __future__ import annotations

from math import exp, fsum, isfinite
import time

from .curve_memory import Bucket, CurveMemory, CURRENT_MAX_AGE, blended
from .off_response import MAX_OFF_PROFILES, predict_off, valid_profile
from .const import DEFAULT_PEAK_OBSERVATION_HOURS
# Use measured temperatures for control, retaining legacy keys for storage. Related: curve_storage.py.
from .peak_prediction import HEATING_OUTDOOR_GROUPS, heating_outdoor_bucket
from .outdoor_learning import outdoor_neighborhood, outdoor_weight, valid_outdoor
from .curve_types import BUCKET_SECONDS, CURVE_TYPES, BelowTargetCooling, CurveCycle, CurveResult, StopTargetSample
from .curve_tracker import MAX_COOLING_SECONDS, CurveTracker, heating_outdoor_mean
from .solar_observation import (
    SOLAR_START_DELAY_SECONDS, SOLAR_RISE_MINIMUM_C, SOLAR_RISE_MINIMUM_SPAN_SECONDS,
    SOLAR_RISE_WINDOW_SECONDS, SolarGainObservation,
)

MIN_RUNTIME_SAMPLES = 3
NEW_CYCLE_WEIGHT = 0.2
MAX_RESIDUAL_RISE = 5.0
MAX_BUCKET_DELTA = 3.0
HYBRID_BIN_MINUTES = 5
MAX_HYBRID_RUNTIME_MINUTES = 1440
MAX_HYBRID_INTERPOLATION_MINUTES = 10
MAX_RUNTIME_SUMMARY_RISE = 20.0
OUTDOOR_GROUPS = ("WARM", "NORMAL", "COLD", "VERY_COLD")
RUNTIME_SAMPLE_QUALITY = ("ACCEPTED", "INSUFFICIENT_BUCKETS", "CURVE_DEVIATION")
STOP_TARGET_TOLERANCE = 0.1
SHORTFALL_RELIEF_MINUTES = 2.0
DEVIATION_BUCKET_DELTA = 0.35
DEVIATION_TOTAL_MIN = 0.8
DEVIATION_TOTAL_PER_BUCKET = 0.12


# Summarize sustained cooling for cycle diagnostics; related: curve_storage.py and frontend/panel.js.
def cooling_decline_profile(buckets: dict[int, float]) -> dict:
    bucket_minutes = int(BUCKET_SECONDS / 60)
    window_size = 3
    window_hours = bucket_minutes * window_size / 60
    contiguous = []
    for index in range(len(buckets)):
        delta = buckets.get(index)
        if delta is None or not isfinite(delta):
            break
        contiguous.append(delta)

    profile = {"onset_minutes": None, "windows": []}
    if len(contiguous) < window_size:
        profile["status"] = "insufficient_data"
        return profile
    for index in range(len(contiguous) - window_size + 1):
        window = contiguous[index:index + window_size]
        if max(window) <= 0 and fsum(window) <= -.1 + 1e-9:
            break
    else:
        profile["status"] = "no_sustained_decline"
        return profile

    profile.update(status="observed", onset_minutes=index * bucket_minutes)
    previous_rate = None
    for start in range(index, len(contiguous) - window_size + 1, window_size):
        rate = -fsum(contiguous[start:start + window_size]) / window_hours
        acceleration = None if previous_rate is None else (rate - previous_rate) / window_hours
        profile["windows"].append({
            "start_minutes": start * bucket_minutes,
            "end_minutes": (start + window_size) * bucket_minutes,
            "drop_rate_c_per_hour": round(rate, 3),
            "drop_acceleration_c_per_hour2": None if acceleration is None else round(acceleration, 3),
        })
        previous_rate = rate
    return profile


# Measure confirmed stop performance separately from forecast accuracy; related: curve_storage.py, panel.js.
def stop_target_error(target: float | None, peak: float | None) -> float | None:
    if any(type(value) not in (int, float) or not isfinite(value) for value in (target, peak)):
        return None
    return peak - target


def stop_target_outcome(error: float | None) -> str | None:
    if error is None:
        return None
    # Treat float32 representations of an exact 0.1 C sensor step as on the boundary.
    if abs(error) <= STOP_TARGET_TOLERANCE + 1e-5:
        return "within"
    return "overshoot" if error > 0 else "undershoot"


# Grade confirmed outcomes separately from incomplete observations; related: curve_storage.py, runtime.py.
def heating_outcome(result: CurveResult) -> tuple[str | None, float | None]:
    target = result.target_peak_temperature
    if (result.curve_type == "COOLING" or result.invalid_reason not in (None, "INCOMPLETE_PEAK")
            or target is None or not isfinite(target) or result.off_at is None):
        return None, None
    if result.peak_at is not None and result.peak_temperature is not None:
        deficit = target - result.peak_temperature
        if deficit <= 1e-6:
            return "reached", 1.0
        return "missed", max(0.1, 1.0 - deficit)
    if (result.off_reason == "PREDICTIVE_STOP" and result.automatic_restart
            and result.observed_peak_temperature is not None
            and result.observed_peak_temperature < target - 1e-6):
        return "restarted_below_target", None
    return "partial", None


class CurveStandards:
    """Keep independent durable standard deltas for each curve and bucket."""

    def __init__(self, max_peak_wait_minutes: float = DEFAULT_PEAK_OBSERVATION_HOURS * 60) -> None:
        self.max_peak_wait_minutes = max_peak_wait_minutes
        self.buckets: dict[str, dict[int, tuple[float, int]]] = {
            curve: {} for curve in CURVE_TYPES
        }
        self.accepted: dict[str, int] = {curve: 0 for curve in CURVE_TYPES}
        self.rejected: dict[str, int] = {curve: 0 for curve in CURVE_TYPES}
        self.last_reason: str | None = None
        self.residual: dict[str, tuple[float, int]] = {}
        self.peak_delay: dict[str, tuple[float, int]] = {}
        self.off_profiles: dict[str, list[dict]] = {curve: [] for curve in CURVE_TYPES}
        self.off_profile_updated: dict[str, float] = {}
        self.memory = {curve: CurveMemory() for curve in CURVE_TYPES}
        self.prediction_source: str | None = None
        self.current_weight = 0.0
        # Predict the peak from actual heater runtime; related: curve_storage.py, runtime.py.
        # (heater minutes, eventual Peak rise, response lag, completion wall time)
        self.runtime_samples: list[tuple[float, float, float | None, float | None]] = []
        self.runtime_outcome_weights: dict[tuple, float] = {}
        self.runtime_curve_weights: dict[tuple, float] = {}
        # Keep average admission independent of prediction samples; related: curve_storage.py, runtime.py.
        self.runtime_average_samples: list[float] = []
        self.runtime_accepted_cycles = 0
        self.shortfall_samples: list[tuple[float, float, float, float | None, float]] = []
        self.held_shortfall_samples: list[tuple[float, float, float, float, float, float]] = []
        self.stop_target_samples: list[StopTargetSample] = []
        # Completed normal-cycle additive features; related: peak_prediction.py, curve_storage.py.
        self.peak_samples: list[dict] = []
        # Keep measured weather with the runtime sample; related: curve_storage.py and runtime.py.
        self.runtime_sample_weather: dict[tuple, float] = {}
        self.outdoor_cooling: dict[tuple[str, int], tuple[float, int]] = {}
        self.outdoor_cooling_memory = {group: CurveMemory() for group in OUTDOOR_GROUPS}
        self.hybrid_residual_memory = {group: CurveMemory() for group in ("GLOBAL", *HEATING_OUTDOOR_GROUPS)}
        self.runtime_rise_memory = {group: CurveMemory() for group in ("GLOBAL", *HEATING_OUTDOOR_GROUPS)}
        self.hybrid_duration_memory = {group: CurveMemory() for group in self.hybrid_residual_memory}
        self.runtime_duration_memory = {group: CurveMemory() for group in self.runtime_rise_memory}

    @staticmethod
    def outdoor_bucket(temperature: float | None) -> str | None:
        if temperature is None or not isinstance(temperature, (int, float)) or not isfinite(temperature):
            return None
        if temperature > 10:
            return "WARM"
        if temperature >= 0:
            return "NORMAL"
        if temperature >= -5:
            return "COLD"
        return "VERY_COLD"

    # Keep bounded OFF residual summaries by runtime and weather; related: curve_storage.py, runtime.py.
    def learn_hybrid_residual(self, sample: dict, *, groups=None) -> None:
        self._learn_off_summary(self.hybrid_residual_memory, self.hybrid_duration_memory,
                                sample, sample["peak"] - sample["off"], groups)

    def learn_runtime_rise(self, sample: dict, *, groups=None) -> None:
        rise = sample["peak"] - sample["start"]
        if 0 < rise <= MAX_RUNTIME_SUMMARY_RISE:
            self._learn_off_summary(self.runtime_rise_memory, self.runtime_duration_memory, sample, rise, groups)

    def _learn_off_summary(self, memories, durations, sample: dict, rise: float, groups) -> None:
        minutes, now = sample["minutes"], sample["completed"]
        index = round(minutes / HYBRID_BIN_MINUTES)
        for group in groups if groups is not None else ("GLOBAL", heating_outdoor_bucket(sample["outdoor"])):
            if group is None:
                continue
            duration = durations[group]
            current = duration.current.setdefault(index, Bucket(minutes))
            current.update(minutes, now)
            if memories[group].learn_conditioned_bucket(index, rise, now):
                duration.long_term.setdefault(index, Bucket(current.mean)).promote(current, now)

    def _summary_segments(self, memories, durations, outdoor, now, *, require_long_term):
        # Historic fixed-band summaries do not retain measured outdoor temperatures; related: curve_storage.py.
        for group in ("GLOBAL",):
            memory = memories[group]
            duration = durations[group]
            points = []
            for index in sorted(memory.current.keys() | memory.long_term.keys()):
                # Keep OFF seasonal predictions independent of unpromoted evidence; related: curve_storage.py.
                if require_long_term:
                    estimate = blended(None, memory.long_term.get(index), now)
                else:
                    estimate = memory.conditioned_estimate(index, now)
                if estimate is None:
                    continue
                weight = estimate[3]
                current, long_term = duration.current.get(index), duration.long_term.get(index)
                if (weight > 0 and current is None) or (weight < 1 and long_term is None):
                    continue
                minutes = weight * (current.mean if current else 0) + (1 - weight) * (long_term.mean if long_term else 0)
                if abs(minutes - index * HYBRID_BIN_MINUTES) <= HYBRID_BIN_MINUTES / 2 + 1e-6:
                    points.append((minutes, estimate[0]))
            yield group, [
                (left, right) for left, right in zip(points, points[1:])
                if 0 < right[0] - left[0] <= MAX_HYBRID_INTERPOLATION_MINUTES + 1e-6
            ]

    def predict_hybrid_summary(self, temperature: float, minutes: float,
                               outdoor: float | None, now: float, *,
                               require_long_term: bool = False) -> float | None:
        """Interpolate only within two qualified neighboring duration bins."""
        if not isfinite(temperature) or not isfinite(minutes) or not 10 <= minutes <= MAX_HYBRID_RUNTIME_MINUTES:
            return None
        for _, segments in self._summary_segments(
            self.hybrid_residual_memory, self.hybrid_duration_memory, outdoor, now,
            require_long_term=require_long_term,
        ):
            for (left, before), (right, after) in segments:
                if left <= minutes <= right:
                    return temperature + before + (minutes - left) * (after - before) / (right - left)
        return None

    # Invert stable observed rise only within a qualified runtime segment; related: runtime.py.
    def long_term_runtime_segment(self, rise: float, outdoor: float | None, now: float):
        for group, (left, before), (right, after) in self._long_term_runtime_segments(outdoor, now):
            if before <= rise <= after:
                return group, (left, before), (right, after)
        return None

    # Share supported seasonal runtime brackets with readiness diagnostics; related: runtime.py.
    def _long_term_runtime_segments(self, outdoor: float | None, now: float):
        for group, segments in self._summary_segments(
            self.runtime_rise_memory, self.runtime_duration_memory, outdoor, now, require_long_term=True,
        ):
            for (left, before), (right, after) in segments:
                if 0 < before < after:
                    yield group, (left, before), (right, after)

    def off_ready_models(self, now: float) -> list[str]:
        """Report cutoff models with learned support; related: runtime.py."""
        models = []
        if len(self.runtime_samples) >= MIN_RUNTIME_SAMPLES:
            points = self._runtime_curve()
            minimum = self.runtime_control_minimum(None)
            if points and minimum is not None and minimum <= points[-1][0] and points[-1][1] > 0:
                models.append("runtime")
        if next(self._long_term_runtime_segments(None, now), None) is not None:
            models.append("long_term_runtime")
        return models

    # Expire individual evidence without touching learned aggregates; related: curve_storage.py.
    def expire_cycle_samples(self, cutoff: float) -> None:
        self.peak_samples = [row for row in self.peak_samples if row["completed"] >= cutoff]
        self.runtime_samples = [row for row in self.runtime_samples if row[3] is None or row[3] >= cutoff]
        self.shortfall_samples = [row for row in self.shortfall_samples if row[4] >= cutoff]
        self.held_shortfall_samples = [row for row in self.held_shortfall_samples if row[5] >= cutoff]
        self.stop_target_samples = [row for row in self.stop_target_samples if row.ended >= cutoff]
        self._prune_runtime_weights()

    def load_runtime_samples(self, samples: list[tuple[float, ...]]) -> None:
        """Restore Peak samples, accepting legacy rows without a completion timestamp."""
        restored = []
        self.runtime_outcome_weights.clear()
        self.runtime_curve_weights.clear()
        self.runtime_sample_weather.clear()
        for sample in samples:
            if len(sample) not in (2, 3, 4, 5, 6, 7):
                continue
            minutes, rise = sample[:2]
            lag = sample[2] if len(sample) >= 3 and sample[2] != 0 else None
            # Four-field rows are legacy (minutes, rise, lag, completed_at).
            outdoor = sample[3] if len(sample) >= 5 else None
            completed_at = sample[4] if len(sample) >= 5 else (sample[3] if len(sample) == 4 else None)
            outcome_weight = sample[5] if len(sample) >= 6 else None
            curve_weight = sample[6] if len(sample) == 7 else None
            try:
                completed_at = None if completed_at is None else float(completed_at)
                outdoor = None if outdoor is None else float(outdoor)
            except (TypeError, ValueError):
                continue
            if (isfinite(minutes) and isfinite(rise) and (lag is None or isfinite(lag) and lag > 0)
                    and (outdoor is None or isfinite(outdoor))
                    and (completed_at is None or isfinite(completed_at) and completed_at >= 0)
                    and minutes > 0 and rise > 0):
                row = (float(minutes), float(rise), lag, completed_at)
                restored.append(row)
                if type(outcome_weight) in (float, int) and 0.1 <= outcome_weight <= 1:
                    self.runtime_outcome_weights[row] = outcome_weight
                if type(curve_weight) in (float, int) and 0.1 <= curve_weight <= 1:
                    self.runtime_curve_weights[row] = curve_weight
                if heating_outdoor_bucket(outdoor) is not None:
                    self.runtime_sample_weather[row] = outdoor
        self.runtime_samples = restored[-200:]
        self._prune_runtime_weights()

    def _prune_runtime_weights(self) -> None:
        """Retain weights only for live samples; related: curve_storage.py."""
        live = set(self.runtime_samples)
        self.runtime_outcome_weights = {row: weight for row, weight in self.runtime_outcome_weights.items() if row in live}
        self.runtime_curve_weights = {row: weight for row, weight in self.runtime_curve_weights.items() if row in live}
        self.runtime_sample_weather = {row: value for row, value in self.runtime_sample_weather.items() if row in live}

    @staticmethod
    def runtime_lag_from_buckets(buckets) -> float | None:
        """Find the first sustained measured rise; unknown is kept distinct from zero."""
        cumulative = 0.0
        totals = []
        for index, delta in sorted(buckets):
            cumulative += delta
            totals.append((index, cumulative))
        for position in range(max(0, len(totals) - 2)):
            if (totals[position + 2][0] == totals[position][0] + 2
                    and totals[position][1] >= 0.2
                    and min(value for _, value in totals[position:position + 3]) >= 0.1):
                return (totals[position][0] + 1) * BUCKET_SECONDS / 60
        return None

    @staticmethod
    def _runtime_lag(result: CurveResult) -> float | None:
        return CurveStandards.runtime_lag_from_buckets(result.buckets.items())

    def add_runtime_sample(self, result: CurveResult, reason: str) -> None:
        """Learn peak rise per confirmed heater minute from a complete warm cycle."""
        if (result.sunrise_saving or result.invalid_reason or reason not in RUNTIME_SAMPLE_QUALITY
                or result.curve_type not in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING")
                or result.preset == "away"
                or result.off_at is None or result.peak_at is None or result.start_temperature is None
                or result.peak_temperature is None or result.peak_at < result.off_at):
            return
        minutes = (result.off_at - result.started_at) / 60
        rise = result.peak_temperature - result.start_temperature
        if isfinite(minutes) and isfinite(rise) and minutes > 0 and rise > 0:
            sample = (minutes, rise, self._runtime_lag(result), result.ended_at)
            self.runtime_samples.append(sample)
            self.runtime_samples = self.runtime_samples[-200:]
            _, outcome_weight = heating_outcome(result)
            if outcome_weight is not None:
                self.runtime_outcome_weights[sample] = outcome_weight
            # Weight only the runtime-to-peak curve by target error; related: curve_storage.py.
            target = result.target_peak_temperature
            if target is not None and isfinite(target):
                self.runtime_curve_weights[sample] = max(0.1, 1.0 - abs(target - result.peak_temperature))
            if heating_outdoor_bucket(result.outdoor_mean) is not None:
                self.runtime_sample_weather[sample] = result.outdoor_mean
            self._prune_runtime_weights()

    # Select independently supported measured weather before weighting outcomes; related: peak_prediction.py.
    def _runtime_outdoor_samples(self, outdoor_temperature, *, selection=None):
        seen = set()
        samples = []
        for sample in self.runtime_samples:
            if sample[3] is not None and sample[3] in seen:
                continue
            if sample[3] is not None:
                seen.add(sample[3])
            samples.append(sample)
        return outdoor_neighborhood(samples, outdoor_temperature, self.runtime_sample_weather.get,
                                    identity=lambda row: row[3], selection=selection)

    def _runtime_weights(self, outdoor_temperature: float | None = None, now: float | None = None,
                         curve: bool = False) -> list[float]:
        """Favor recent completed cycles without discarding legacy timestamp-free samples."""
        now = time.time() if now is None else now
        local = self._runtime_outdoor_samples(outdoor_temperature)
        weights = []
        seen = set()
        for sample in self.runtime_samples:
            completed_at = sample[3]
            if completed_at is not None and completed_at in seen:
                weights.append(0.0)
                continue
            if completed_at is not None:
                seen.add(completed_at)
            age_weight = 1.0 if completed_at is None else exp(-max(0.0, now - completed_at) / (30 * 86400))
            weather_weight = 1.0
            if local is not None:
                weather = self.runtime_sample_weather.get(sample)
                weather_weight = (outdoor_weight(weather, outdoor_temperature)
                                  if sample in local else 0.0)
            outcome = self.runtime_outcome_weights.get(sample, 1.0)
            if curve:
                outcome = self.runtime_curve_weights.get(sample, outcome)
            weights.append(max(1e-6, age_weight) * outcome * weather_weight)
        return weights

    def _runtime_response(self, outdoor_temperature: float | None = None) -> tuple[float, float | None] | None:
        samples = self.runtime_samples
        if len(samples) < 3:
            return None
        weights = self._runtime_weights(outdoor_temperature)
        if sum(weight > 0 for weight in weights) < 3:
            return None
        total_weight = sum(weights)
        rate = sum((rise / max(1.0, minutes - (lag or 0))) * weight
                   for weight, (minutes, rise, lag, _) in zip(weights, samples)) / total_weight
        measured = [(sample[2], weight) for sample, weight in zip(samples, weights)
                    if sample[2] is not None and weight > 0]
        lag = (sum(value * weight for value, weight in measured) / sum(weight for _, weight in measured)
               if len(measured) >= 3 else None)
        return (rate, lag) if isfinite(rate) and rate > 0 else None

    # Use measured duration-to-peak outcomes; related: curve_storage.py, runtime.py.
    def _runtime_curve(self, outdoor_temperature: float | None = None, *,
                       curve_weights: bool = True) -> list[tuple[float, float]]:
        """Build the measured heater-runtime to eventual-peak-rise curve with an anchored origin."""
        grouped: dict[int, list[tuple[float, float, float]]] = {}
        weights = self._runtime_weights(outdoor_temperature, curve=curve_weights)
        if sum(weight > 0 for weight in weights) < MIN_RUNTIME_SAMPLES:
            return []
        for (minutes, rise, _lag, _), weight in zip(self.runtime_samples, weights):
            if weight > 0 and isfinite(minutes) and isfinite(rise) and minutes > 0 and rise > 0:
                grouped.setdefault(round(minutes / 5), []).append((minutes, rise, weight))
        if not grouped:
            return []
        points = []
        # Anchor at (0, 0) and (lag, 0) so short heating requests interpolate smoothly
        # instead of failing or producing steep unphysical extrapolations.
        response = self._runtime_response(outdoor_temperature)
        lag = response[1] if response is not None else None
        points.append((0.0, 0.0))
        if lag is not None and lag > 0 and lag < min(item[0] for group in grouped.values() for item in group):
            points.append((float(lag), 0.0))
        # Pool adjacent conflicting observations instead of propagating a single high rise forward.
        # Related: test_curve_learning.py and runtime.py cutoff support.
        blocks = []
        for _, rises in sorted(grouped.items()):
            total_weight = sum(weight for _, _, weight in rises)
            minutes = sum(duration * weight for duration, _, weight in rises) / total_weight
            blocks.append(([minutes], sum(rise * weight for _, rise, weight in rises), total_weight))
            while len(blocks) > 1:
                left, right = blocks[-2:]
                if left[1] / left[2] <= right[1] / right[2]:
                    break
                blocks[-2:] = [(left[0] + right[0], left[1] + right[1], left[2] + right[2])]
        for durations, weighted_rise, weight in blocks:
            points.extend((minutes, weighted_rise / weight) for minutes in durations)
        return points

    # Require more than one useful observation before trusting short runtime predictions; related: runtime.py.
    def runtime_control_minimum(self, outdoor: float | None) -> float | None:
        samples = sorted(self.runtime_samples, key=lambda row: row[0])
        support = 0.0
        for sample in samples:
            support += self.runtime_outcome_weights.get(sample, 1.0)
            if support >= 2.0:
                return sample[0]
        return None

    # Relax measured support without multiplying the model's requested runtime; related: runtime.py.
    def runtime_shutdown_limits(self, outdoor: float | None, start: float,
                                target: float, bias: float = 0.0) -> dict:
        measured = self.runtime_control_minimum(outdoor)
        average = (sum(self.runtime_average_samples) / len(self.runtime_average_samples)
                   if self.runtime_average_samples else None)
        count = self.runtime_accepted_cycles
        base = .2 if count < 10 else .1
        # Weather and forecast bias share a separate five-percent budget. Only an actual
        # reduction in calculated demand unlocks it; missing evidence grants no bonus.
        # Keep minimum-runtime relief on the original outcome weights; related: runtime.py.
        global_required = (self.required_heating_minutes(start, target, points=self._runtime_curve(curve_weights=False))
                           if average is not None and count >= 10 else None)
        conditioned = (self.required_heating_minutes(start, target - bias, outdoor,
                       points=self._runtime_curve(outdoor, curve_weights=False))
                       if global_required is not None else None)
        correction = (min(.05, max(0.0, (global_required - conditioned) / measured))
                      if measured and global_required is not None and conditioned is not None else 0.0)
        minimum = (max(measured * (1 - base - correction), (average or 0) * .6)
                   if measured is not None else None)
        if average is None:
            minimum = measured
        return {"minimum": minimum, "measured_minimum": measured,
                "average_minutes": average, "average_samples": len(self.runtime_average_samples),
                "average_floor": (average * .6 if average is not None else None),
                "accepted_cycles": count, "base_reduction": base, "correction_reduction": correction}

    # Allow one bounded reduction after repeated overshoot; related: curve_storage.py, runtime.py.
    # Corroborate held misses without changing single-miss relief; related: curve_storage.py, runtime.py.
    def _held_shortfall_minimum(self, start: float, target: float, outdoor: float | None,
                                started_at: float) -> float:
        if not valid_outdoor(outdoor):
            return 0.0
        matches = [
            row for row in self.held_shortfall_samples
            if 0 < started_at - row[5] <= 14 * 86400
            and abs(start - row[2]) <= .5 and abs(target - row[3]) <= .25
        ]
        matches = outdoor_neighborhood(matches, outdoor, lambda row: row[4],
                                       identity=lambda row: row[0], sparse_minimum=2) or []
        # Prioritize temperature similarity, then recency and a stable physical-stop key.
        matches.sort(key=lambda row: (
            abs(start - row[2]) / .5 + abs(target - row[3]) / .25 + abs(outdoor - row[4]) / 5,
            -row[5], row[0],
        ))
        for index, (off_at, minutes, baseline, goal, _, _) in enumerate(matches):
            for other in matches[index + 1:]:
                if off_at != other[0] and abs(baseline - other[2]) <= .5 and abs(goal - other[3]) <= .25:
                    return max(minutes, other[1]) + 5
        return 0.0

    def shortfall_minimum(self, start: float, target: float, outdoor: float | None, now: float,
                          *, started_at: float | None = None, relax: bool = True) -> float:
        """Keep the shortfall fallback and relax a single extension when later outcomes support it."""
        # Preserve individual misses and unconditioned safeguards. Related: predictive_off_control.py.
        candidates = [(minutes + 5, ended, weather) for minutes, baseline, goal, weather, ended in self.shortfall_samples
                      if 0 <= now - ended <= 14 * 86400 and abs(start - baseline) <= .5
                      and abs(target - goal) <= .25]
        matches = outdoor_neighborhood(candidates, outdoor, lambda row: row[2], sparse_minimum=1) or []
        matches.extend(row for row in candidates if not valid_outdoor(row[2]))
        minimum, failure_at, failure_outdoor = max(matches, key=lambda item: item[0], default=(0.0, 0.0, None))
        held_minimum = self._held_shortfall_minimum(start, target, outdoor, started_at if started_at is not None else now)
        if (not relax or len(matches) != 1 or not valid_outdoor(outdoor) or not valid_outdoor(failure_outdoor)
                or started_at is None or failure_at >= started_at):
            return max(minimum, held_minimum)
        recent = {}
        candidates = [sample for sample in self.stop_target_samples
                      if failure_at < sample.ended < started_at and started_at - sample.ended <= 14 * 86400
                      and abs(sample.start - start) <= .5 and abs(sample.target - target) <= .25]
        for sample in outdoor_neighborhood(candidates, outdoor, lambda item: item.outdoor,
                                           identity=lambda item: item.off_at, sparse_minimum=2) or []:
            recent.setdefault(sample.off_at, sample)
            if len(recent) == 2:
                break
        if (len(recent) == 2 and all(stop_target_outcome(sample.error) == "overshoot" for sample in recent.values())
                and any(sample.shortfall_extended for sample in recent.values())):
            minimum -= SHORTFALL_RELIEF_MINUTES
        return max(minimum, held_minimum)

    def _runtime_segment(self, value: float, *, inverse: bool,
                         points: list[tuple[float, float]]) -> tuple[float, float, float, float] | None:
        """Select a positive-slope measured segment, using endpoint segments outside range."""
        if len(points) < 2:
            return None
        for left, right in zip(points, points[1:]):
            x0, y0 = (left[1], left[0]) if inverse else left
            x1, y1 = (right[1], right[0]) if inverse else right
            if x1 > x0 and (not inverse or y1 > y0) and x0 <= value <= x1:
                return x0, y0, x1, y1
        segments = []
        for left, right in zip(points, points[1:]):
            x0, y0 = (left[1], left[0]) if inverse else left
            x1, y1 = (right[1], right[0]) if inverse else right
            if x1 > x0 and y1 > y0:
                segments.append((x0, y0, x1, y1))
        if not segments:
            return None
        return segments[0] if value < segments[0][0] else segments[-1]

    def required_heating_minutes(self, start_temperature: float, target_temperature: float,
                                 outdoor_temperature: float | None = None, *,
                                 points: list[tuple[float, float]] | None = None) -> float | None:
        """Invert observed runtime/peak samples instead of assuming one constant slope."""
        if (not isfinite(start_temperature) or not isfinite(target_temperature)
                or target_temperature <= start_temperature):
            return None
        if len(self.runtime_samples) < MIN_RUNTIME_SAMPLES:
            return None
        rise = target_temperature - start_temperature
        if points is None:
            points = self._runtime_curve(outdoor_temperature)
        segment = self._runtime_segment(rise, inverse=True, points=points)
        if segment is None:
            return None
        x0, y0, x1, y1 = segment
        return max(0.0, y0 + (rise - x0) * (y1 - y0) / (x1 - x0))

    def predicted_peak(self, start_temperature: float, heating_minutes: float,
                       outdoor_temperature: float | None = None, *,
                       points: list[tuple[float, float]] | None = None) -> float | None:
        """Interpolate measured eventual peaks for the requested heater runtime."""
        if (not isfinite(start_temperature) or not isfinite(heating_minutes)
                or heating_minutes <= 0):
            return None
        if len(self.runtime_samples) < MIN_RUNTIME_SAMPLES:
            return None
        if points is None:
            points = self._runtime_curve(outdoor_temperature)
        segment = self._runtime_segment(heating_minutes, inverse=False, points=points)
        if segment is None:
            return None
        x0, y0, x1, y1 = segment
        rise = y0 + (heating_minutes - x0) * (y1 - y0) / (x1 - x0)
        return start_temperature + max(0.0, rise)

    def load(self, rows: list[tuple[str, int, float, int]]) -> None:
        """Restore persisted aggregate rows without recreating old raw reports."""
        for curve, index, mean, count in rows:
            if (curve in self.buckets and isinstance(index, int) and index >= 0
                    and isfinite(mean) and count > 0):
                self.buckets[curve][index] = (float(mean), int(count))
                self.memory[curve].current[index] = Bucket(float(mean))

    def assess(self, result: CurveResult) -> tuple[bool, str]:
        """Reject interrupted or strongly divergent cycles before 8:2 learning."""
        # Only share verified post-peak cooling, never the heating response.
        # Related: curve_tracker.py, curve_storage.py.
        if result.sunrise_saving and (result.curve_type != "COOLING"
                or result.peak_at is None or not result.heating_hold
                or result.heating_hold.get("possible_solar_gain")):
            return False, "SUNRISE_SAVING"
        if result.invalid_reason:
            return False, result.invalid_reason
        if result.curve_type == "COOLING":
            if result.end_reason == "REPEATED_RISE":
                return False, "REPEATED_RISE"
            # An OFF preset edit or normal restart ends the hold, not valid cooling samples.
            # Related: runtime.py preset handling, curve_storage.py hold diagnostics.
            if result.heating_hold is not None and not result.heating_hold["completed"]:
                hold_exclusion = result.heating_hold["exclusion_reason"]
                if hold_exclusion != "MANUAL_PRESET_CHANGE" and not (
                        hold_exclusion == result.end_reason == "NEXT_ON") and not (
                        result.sunrise_saving and result.end_reason == hold_exclusion == "COOLING_RISE"):
                    return False, hold_exclusion
        if result.preset == "away":
            return False, "AWAY_CYCLE"
        for check in result.heating_learning_checks:
            if not check["passed"]:
                return False, check["code"]
        if result.curve_type in ("SOLAR_GAIN", "SUNRISE_HEATING"):
            if (len(result.buckets) < 2
                    or any(not isfinite(value) or abs(value) > MAX_BUCKET_DELTA
                           for value in result.buckets.values())):
                return False, "INSUFFICIENT_OR_INVALID_SUNRISE_BUCKETS"
            return True, "ACCEPTED"
        if len(result.buckets) < 2:
            return False, "INSUFFICIENT_BUCKETS"
        if (result.curve_type != "COOLING" and
                (result.residual_rise is None or not 0 <= result.residual_rise <= MAX_RESIDUAL_RISE)):
            return False, "INVALID_RESIDUAL_RISE"
        if (result.curve_type != "COOLING" and
                (result.off_at is None or result.peak_at is None
                 or result.peak_at < result.off_at
                 or (not (result.sunrise_peak_excess or {}).get("ends_observation")
                     and result.peak_at - result.off_at > self.max_peak_wait_minutes * 60))):
            return False, "INVALID_PEAK_DELAY"
        if any(not isfinite(value) or abs(value) > MAX_BUCKET_DELTA for value in result.buckets.values()):
            return False, "IMPLAUSIBLE_FIVE_MINUTE_DELTA"
        reference = self.buckets[result.curve_type]
        comparable = [
            (value, reference[index][0]) for index, value in result.buckets.items()
            if index in reference and reference[index][1] >= 3
        ]
        # Compare both shape and total displacement; a sustained open-window drop
        # should not move the permanent standard. Related: curve_storage.py.
        if len(comparable) >= 3:
            large = sum(abs(value - expected) > DEVIATION_BUCKET_DELTA for value, expected in comparable)
            drift = abs(sum(value - expected for value, expected in comparable))
            if large >= 3 or drift > max(DEVIATION_TOTAL_MIN, len(comparable) * DEVIATION_TOTAL_PER_BUCKET):
                return False, "CURVE_DEVIATION"
        return True, "ACCEPTED"

    def quality_details(self, result: CurveResult) -> list[dict]:
        """Record the actual checks without changing acceptance; related: curve_storage.py, curve_api.py."""
        checks = [
            {"code": "OBSERVATION_VALID", "actual": result.invalid_reason,
             "expected": "no_invalid_reason", "passed": not bool(result.invalid_reason)},
            {"code": "AWAY_CYCLE", "actual": result.preset,
             "expected": "not_away", "passed": result.preset != "away"},
            {"code": "INSUFFICIENT_BUCKETS", "actual": len(result.buckets),
             "min": 2, "unit": "buckets", "passed": len(result.buckets) >= 2},
        ]
        checks.extend(result.heating_learning_checks)
        if result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING"):
            delay = ((result.peak_at - result.off_at) / 60
                     if result.peak_at is not None and result.off_at is not None else None)
            checks.extend([
                {"code": "INVALID_RESIDUAL_RISE", "actual": result.residual_rise,
                 "min": 0, "max": MAX_RESIDUAL_RISE, "unit": "°C",
                 "passed": result.residual_rise is not None and 0 <= result.residual_rise <= MAX_RESIDUAL_RISE},
                {"code": "INVALID_PEAK_DELAY", "actual": delay,
                 "min": 0, "max": (None if (result.sunrise_peak_excess or {}).get("ends_observation")
                                    else self.max_peak_wait_minutes), "unit": "minutes",
                 "passed": delay is not None and delay >= 0 and (
                     bool((result.sunrise_peak_excess or {}).get("ends_observation"))
                     or delay <= self.max_peak_wait_minutes)},
            ])
        finite = all(isfinite(value) for value in result.buckets.values())
        maximum = max((abs(value) for value in result.buckets.values() if isfinite(value)), default=None)
        checks.append({"code": "IMPLAUSIBLE_FIVE_MINUTE_DELTA", "actual": maximum,
                       "min": 0, "max": MAX_BUCKET_DELTA, "unit": "°C",
                       "nonfinite": not finite,
                       "passed": finite and (maximum is None or maximum <= MAX_BUCKET_DELTA)})
        if result.curve_type in ("SOLAR_GAIN", "SUNRISE_HEATING"):
            return checks
        reference = self.buckets[result.curve_type]
        compared = [{"index": index, "actual": value, "reference": reference[index][0]}
                    for index, value in result.buckets.items()
                    if index in reference and reference[index][1] >= 3]
        large = sum(abs(row["actual"] - row["reference"]) > DEVIATION_BUCKET_DELTA for row in compared)
        drift = abs(sum(row["actual"] - row["reference"] for row in compared))
        drift_limit = max(DEVIATION_TOTAL_MIN, len(compared) * DEVIATION_TOTAL_PER_BUCKET)
        checks.append({"code": "CURVE_DEVIATION", "compared": compared,
                       "comparable_count": len(compared), "large_count": large,
                       "large_count_limit": 3, "bucket_difference_limit": DEVIATION_BUCKET_DELTA,
                       "actual": drift, "max": drift_limit, "unit": "°C",
                       "applicable": len(compared) >= 3,
                       "passed": len(compared) < 3 or (large < 3 and drift <= drift_limit)})
        return checks

    def add_off_profile(self, result: CurveResult) -> None:
        """Retain bounded complete OFF trajectories independently of raw retention; related: curve_storage.py."""
        if valid_profile(result.off_profile, max_peak_wait_minutes=self.max_peak_wait_minutes):
            profiles = self.off_profiles[result.curve_type]
            profiles.append(result.off_profile)
            del profiles[:-MAX_OFF_PROFILES]
            self.off_profile_updated[result.curve_type] = result.ended_at

    def predict_off_response(self, curve_type: str, elapsed: float, slope: float | None,
                             now: float | None = None, *, context: dict | None = None,
                             max_peak_wait_minutes: float | None = None):
        """Blend condition-matched Current/Long-term OFF responses; related: curve_memory.py."""
        max_peak_wait_minutes = (self.max_peak_wait_minutes if max_peak_wait_minutes is None
                                 else max_peak_wait_minutes)
        self.prediction_source = None
        self.current_weight = 0.0
        candidates = (curve_type, "WARM_HEATING") if curve_type == "PREDICTIVE_WARM_HEATING" else (curve_type,)
        for kind in candidates:
            memory = self.memory[kind]
            if memory.responses:
                prediction = memory.predict_response(
                    elapsed, slope, now, context=context,
                    max_peak_wait_minutes=max_peak_wait_minutes,
                )
                source, weight = memory.last_source, memory.last_weight
            else:
                # Compatible schema-2 profiles have observed dispersion, unlike old scalar rows.
                updated = self.off_profile_updated.get(kind)
                clock_now = time.time() if now is None else now
                prediction = (None if updated is not None and clock_now - updated >= CURRENT_MAX_AGE else
                              predict_off(self.off_profiles.get(kind, []), elapsed, slope,
                                          trajectory=True, context=context,
                                          max_peak_wait_minutes=max_peak_wait_minutes))
                source, weight = "current_legacy_profiles", 1.0
            if prediction is not None:
                self.prediction_source = f"{kind}:{source}"
                self.current_weight = weight
                return prediction
        return None

    # Integrate one continuously covered curve; related: runtime.py, curve_storage.py.
    def predict_cooling_delta(self, elapsed_minutes: float, horizon_minutes: float, *,
                              outdoor_group: str | None = None,
                              now: float | None = None) -> float | None:
        """Integrate learned cooling over the entire response horizon."""
        prediction = self.predict_cooling(elapsed_minutes, horizon_minutes, outdoor_group=outdoor_group, now=now)
        return prediction[0] if prediction is not None else None

    # Track the lowest cumulative change for early starts; related: runtime.py, frontend/panel.js.
    def predict_cooling(self, elapsed_minutes: float, horizon_minutes: float, *,
                        outdoor_group: str | None = None,
                        now: float | None = None,
                        lowest: bool = False, curve_weights: list | None = None,
                        ) -> tuple[float, tuple[str, ...]] | None:
        """Return the net or lowest cumulative delta with full-horizon support."""
        if (not isfinite(elapsed_minutes) or not isfinite(horizon_minutes)
                or elapsed_minutes < 0 or horizon_minutes <= 0):
            return None
        if outdoor_group is not None:
            memory = self.outdoor_cooling_memory.get(outdoor_group)
            if memory is None:
                return None
            now = time.time() if now is None else now
            # Use either summary or legacy data for the entire horizon, preserving upgrades.
            prediction = self._integrate_cooling(
                elapsed_minutes, horizon_minutes,
                lambda index: ((row[0], row[2], row[3]) if (row := memory.conditioned_estimate(index, now)) else None),
                lowest=lowest, curve_weights=curve_weights,
            )
            if prediction is not None:
                return prediction

        def supported_delta(index):
            source, weight = "legacy", None
            if outdoor_group is not None:
                row = self.outdoor_cooling.get((outdoor_group, index))
            else:
                row = self.estimate("COOLING", index)
                memory = self.memory["COOLING"]
                if row is not None and (index in memory.current or index in memory.long_term):
                    source, weight = memory.last_source, memory.last_weight
            return (row[0], source, weight) if row is not None and row[1] >= 3 else None

        return self._integrate_cooling(
            elapsed_minutes, horizon_minutes, supported_delta, lowest=lowest, curve_weights=curve_weights
        )

    # Shared eligibility for historical outdoor groups. Related: runtime.py and start_learning.py.
    def legacy_cooling_group(self, outdoor, peak_bins):
        group = self.outdoor_bucket(outdoor)
        return group if not peak_bins and (group == "COLD" or outdoor == 5) else None

    def cooling_ready_models(self, delay: float, now: float, *, legacy_group=None) -> list[str]:
        """Find learned cooling coverage for one complete response delay; related: runtime.py."""
        step = BUCKET_SECONDS / 60
        cooling = self.memory["COOLING"]
        indices = self.buckets.get("COOLING", {}).keys() | cooling.current.keys() | cooling.long_term.keys()
        models = []
        if any(self.predict_cooling(index * step, delay, now=now) is not None for index in indices):
            models.append("global_cooling")
        for group, memory in self.outdoor_cooling_memory.items():
            if group != legacy_group:
                continue
            legacy = {index for key, index in self.outdoor_cooling if key == group}
            indices = legacy | memory.current.keys() | memory.long_term.keys()
            if any(self.predict_cooling(index * step, delay, outdoor_group=group, now=now) is not None
                   for index in indices):
                models.append("outdoor_cooling")
                break
        return models

    @staticmethod
    def _integrate_cooling(elapsed_minutes, horizon_minutes, lookup, *,
                           lowest: bool = False, curve_weights: list | None = None,
                           ) -> tuple[float, tuple[str, ...]] | None:
        end = elapsed_minutes + horizon_minutes
        position = elapsed_minutes
        delta = 0.0
        minimum_delta = 0.0
        layers = set()
        weights = []
        while position < end:
            index = int(position / 5)
            row = lookup(index)
            if row is None or not isfinite(row[0]):
                return None
            change, layer, weight = row
            layers.add(layer)
            if curve_weights is not None:
                weights.append({"index": index, "curve_type": "COOLING", "current_weight": weight})
            next_position = min(end, (index + 1) * 5)
            delta += change * (next_position - position) / 5
            minimum_delta = min(minimum_delta, delta)
            position = next_position
        # Publish only a fully covered prediction; related: runtime.py, panel.js.
        if curve_weights is not None:
            curve_weights.extend(weights)
        return (minimum_delta if lowest else delta), tuple(sorted(layers))

    def apply(self, result: CurveResult) -> tuple[bool, str]:
        """Apply one accepted cycle once the storage transaction has accepted it."""
        accepted, reason = self.assess(result)
        if accepted:
            self.add_off_profile(result)
            standard = self.buckets[result.curve_type]
            for index, value in result.buckets.items():
                previous = standard.get(index)
                self.memory[result.curve_type].current.setdefault(index, Bucket(previous[0] if previous else value))
                mean = value if previous is None else (
                    previous[0] * (1 - NEW_CYCLE_WEIGHT) + value * NEW_CYCLE_WEIGHT
                )
                standard[index] = (mean, 1 if previous is None else previous[1] + 1)
                group = result.cooling_outdoor_groups.get(index) if result.curve_type == "COOLING" else None
                if group in self.outdoor_cooling_memory and index >= 0:
                    key = (group, index)
                    self.outdoor_cooling_memory[group].learn_conditioned_bucket(index, value, result.ended_at)
                    outdoor_mean, count = self.outdoor_cooling.get(key, (value, 0))
                    self.outdoor_cooling[key] = (
                        outdoor_mean + (value - outdoor_mean) * NEW_CYCLE_WEIGHT, count + 1
                    )
            memory = self.memory[result.curve_type]
            memory.learn_buckets(result.buckets, result.ended_at)
            if valid_profile(result.off_profile, max_peak_wait_minutes=self.max_peak_wait_minutes):
                memory.learn_response(result.off_profile, result.ended_at)
            self.accepted[result.curve_type] += 1
            if result.residual_rise is not None:
                previous = self.residual.get(result.curve_type)
                mean = (result.residual_rise if previous is None else
                        previous[0] * (1 - NEW_CYCLE_WEIGHT)
                        + result.residual_rise * NEW_CYCLE_WEIGHT)
                self.residual[result.curve_type] = (mean, 1 if previous is None else previous[1] + 1)
                delay = (result.peak_at - result.off_at) / 60
                old_delay = self.peak_delay.get(result.curve_type)
                delay_mean = (delay if old_delay is None else
                              old_delay[0] * (1 - NEW_CYCLE_WEIGHT) + delay * NEW_CYCLE_WEIGHT)
                self.peak_delay[result.curve_type] = (
                    delay_mean, 1 if old_delay is None else old_delay[1] + 1
                )
        else:
            self.rejected[result.curve_type] += 1
        self.last_reason = reason
        return accepted, reason

    def estimate(self, curve_type: str, index: int) -> tuple[float, int] | None:
        """Return a matching bucket, with Predictive Warm falling back to Warm."""
        memory = self.memory[curve_type]
        if index in memory.current or index in memory.long_term:
            prediction = memory.estimate(index)
            row = None if prediction is None else (prediction[0], 3)
            if prediction is not None:
                self.prediction_source = f"{curve_type}:{prediction[2]}"
                self.current_weight = prediction[3]
        else:
            row = self.buckets.get(curve_type, {}).get(index)
        if (row is None or row[1] < 3) and curve_type == "PREDICTIVE_WARM_HEATING":
            row = self.estimate("WARM_HEATING", index)
        return row

    def response_delay_minutes(self, curve_type: str) -> float | None:
        """Prefer measured ON-to-rise lag, then covered heating buckets; related: runtime.py."""
        response = self._runtime_response()
        if response is not None and response[1] is not None:
            return response[1]
        indices = set(self.buckets.get(curve_type, {})) | set(self.memory[curve_type].long_term)
        for index in range(max(indices, default=-1) + 1):
            row = self.estimate(curve_type, index)
            if row is None:
                break
            mean, count = row
            if count >= 3 and mean >= 0.05:
                return (index + 1) * BUCKET_SECONDS / 60
        if curve_type == "PREDICTIVE_WARM_HEATING":
            return self.response_delay_minutes("WARM_HEATING")
        return None

    def residual_rise(self, curve_type: str) -> float | None:
        """Only the measured OFF-to-peak rise can justify an early heater stop."""
        value = self.residual.get(curve_type)
        if (value is None or value[1] < 3) and curve_type == "PREDICTIVE_WARM_HEATING":
            return self.residual_rise("WARM_HEATING")
        return value[0] * min(1.0, value[1] / 12) if value is not None and value[1] >= 3 else None

    def peak_delay_minutes(self, curve_type: str) -> float | None:
        value = self.peak_delay.get(curve_type)
        if (value is None or value[1] < 3) and curve_type == "PREDICTIVE_WARM_HEATING":
            return self.peak_delay_minutes("WARM_HEATING")
        return value[0] if value is not None and value[1] >= 3 else None

    def matches_active(self, cycle: CurveCycle) -> bool:
        """Require the active five-minute shape to resemble this curve's standard."""
        def differences(curve_type: str) -> list[float]:
            comparable = []
            for index, value in cycle.heating_buckets.items():
                row = self.estimate(curve_type, index)
                if row is not None and row[1] >= 3:
                    comparable.append(abs(value - row[0]))
            return comparable
        comparable = differences(cycle.curve_type)
        if len(comparable) < 3 and cycle.curve_type == "PREDICTIVE_WARM_HEATING":
            comparable = differences("WARM_HEATING")
        return len(comparable) >= 3 and sum(comparable) / len(comparable) <= 0.2
