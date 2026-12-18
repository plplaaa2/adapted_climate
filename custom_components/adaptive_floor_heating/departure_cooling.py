"""Offline morning cooling analysis. Related: curve_tracker.py, start_learning.py."""

from dataclasses import dataclass
from math import isfinite
from statistics import mean

from .start_learning import finite


@dataclass(frozen=True)
class HoldResult:
    status: str
    off_to_target_minutes: float | None = None
    off_to_lower_minutes: float | None = None


# Separate observed crossings from interrupted holds; related: curve_tracker.py.
def analyze_hold(hold: dict) -> HoldResult:
    """Use elapsed seconds, independent of timestamp formatting in diagnostic exports."""
    if (not hold.get("completed") or hold.get("exclusion_reason")
            or hold.get("preset") != "home" or hold.get("sunrise_saving")
            or hold.get("possible_solar_gain")):
        return HoldResult("excluded")
    total, on = hold.get("hold_seconds"), hold.get("boiler_on_seconds")
    if not finite(total) or not finite(on) or not 0 < on <= total:
        return HoldResult("missing")
    crossing = (total - on) / 60
    observation = hold.get("below_target_cooling") or {}
    samples = observation.get("samples") or []
    lower = observation.get("lower_temperature")
    if not samples or not finite(lower):
        return HoldResult("missing", crossing)
    previous = None
    for sample in samples:
        seconds = sample.get("seconds")
        temperature = sample.get("temperature")
        if not finite(seconds) or not finite(temperature) or seconds < 0:
            return HoldResult("missing", crossing)
        if (seconds > 30 if previous is None else not 0 < seconds - previous <= 330):
            return HoldResult("gap", crossing)
        previous = seconds
    reason = observation.get("end_reason")
    if reason == "LOWER_REACHED":
        if temperature > lower + 1e-5:
            return HoldResult("missing", crossing)
        return HoldResult("reached", crossing, crossing + seconds / 60)
    return HoldResult("restarted" if reason == "NEXT_ON" else "interrupted", crossing)


@dataclass(frozen=True)
class CoolingForecast:
    minimum: float
    at_deadline: float
    minimum_samples: int


# Use only previously collected below-target bins; related: start_learning.cooling_bins.
def forecast_remaining(bins: dict, temperature: float, elapsed_minutes: float,
                       remaining_minutes: float) -> CoolingForecast | None:
    """Estimate the remaining interval from the current reading, including rebounds."""
    if (not all(map(finite, (temperature, elapsed_minutes, remaining_minutes)))
            or elapsed_minutes < 0 or remaining_minutes <= 0):
        return None
    position = elapsed_minutes
    end = position + remaining_minutes
    if not isfinite(end) or end <= position:
        return None
    minimum = temperature
    support = None
    while position < end:
        index = int(position // 5)
        rows = bins.get(index, ())
        if len(rows) < 3 or any(not finite(row[0]) for row in rows):
            return None
        support = len(rows) if support is None else min(support, len(rows))
        stop = min(end, (index + 1) * 5)
        temperature += mean(row[0] for row in rows) * (stop - position) / 5
        minimum = min(minimum, temperature)
        position = stop
    return CoolingForecast(round(minimum, 4), round(temperature, 4), support)
