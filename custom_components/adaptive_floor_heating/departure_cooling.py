"""Morning cooling analysis and start deferral. Related: runtime.py, start_learning.py."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from statistics import mean

from .start_learning import below_prediction, finite


# Match recorded sunny mornings. Use the latest observed delay to cover a late rise.
# Related: solar_observation.py, curve_storage.py.
def solar_deadline(history, sunrise, outdoor):
    if not finite(sunrise) or not finite(outdoor):
        return None
    delays = {}
    for record in history:
        obs = record.get("solar_observation") or {}
        day, rise = obs.get("sunrise_at"), obs.get("rise_started_at")
        if not finite(day) or not finite(rise) or not 0 < sunrise - day <= 90 * 86400:
            continue
        if not 3600 <= rise - day <= 8 * 3600:
            continue
        sample = next((s for s in record.get("solar_samples", ()) if s.get("at") == rise), {})
        temp = sample.get("outdoor_temperature")
        peak, off = sample.get("heater_peak_at"), sample.get("heater_off_at")
        if (sample.get("sunny") != 1 or not finite(temp) or abs(temp - outdoor) > 5
                or (finite(off) and off > day and (not finite(peak) or peak < off or peak >= rise))):
            continue
        delays[day] = rise - day
    if len(delays) < 3:
        return None
    return sunrise + max(delays.values())


# Only a pending predictive start can be deferred. Related: runtime.py, controller.py.
def safe_until(bins, below, now, deadline, temperature, target, threshold, delay, slope, outdoor):
    remaining = (deadline - now) / 60
    floor = max(target - .5, threshold)
    if (below is None or not 0 < remaining < delay or temperature <= floor
            or abs(below.lower_temperature - threshold) > 1e-5 or not below.samples
            or not 0 <= now - below.started_at - below.samples[-1]["seconds"] <= 330):
        return None
    elapsed = (now - below.started_at) / 60
    forecast = forecast_remaining(bins, temperature, elapsed, remaining)
    if forecast is None:
        return None
    corrected = below_prediction(bins, elapsed, remaining, outdoor)
    if corrected is None:
        return None
    minimum = min(forecast.minimum, temperature + corrected["cooling_delta"])
    if finite(slope):
        minimum = min(minimum, temperature + slope * remaining / 60)
    if minimum < floor + .05 - 1e-6:
        return None
    return dict(minimum=round(minimum, 3), at_deadline=forecast.at_deadline,
                samples=forecast.minimum_samples, floor=floor)


@dataclass(frozen=True)
class HoldResult:
    status: str
    off_to_target_minutes: float | None = None
    off_to_lower_minutes: float | None = None


# Separate observed crossings from interrupted holds; related: curve_tracker.py.
def analyze_hold(hold: dict) -> HoldResult:
    """Use elapsed seconds, independent of timestamp formatting in diagnostic exports."""
    if (not hold.get("completed") or hold.get("exclusion_reason")
            or hold.get("preset") != "home"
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
    previous_temperature = None
    for sample in samples:
        seconds = sample.get("seconds")
        temperature = sample.get("temperature")
        if not finite(seconds) or not finite(temperature) or seconds < 0:
            return HoldResult("missing", crossing)
        if (seconds > 30 if previous is None else not 0 < seconds - previous <= 330):
            return HoldResult("gap", crossing)
        # Historical saving traces must not cross a rebound. Related: start_learning.py.
        if (hold.get("sunrise_saving") and previous_temperature is not None
                and temperature > previous_temperature + 1e-6):
            return HoldResult("rise", crossing)
        previous_temperature = temperature
        previous = seconds
    reason = observation.get("end_reason")
    if reason == "COOLING_RISE":
        return HoldResult("rise", crossing)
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


# Freeze one forecast per local deadline. Related: runtime.py, storage.py, climate.py.
class DepartureObserver:
    """Compare real cooling samples without scheduling heater commands."""

    def __init__(self, history=None):
        self.pending = None
        self.status = "waiting"
        self.history = []
        fields = ("deadline", "issued", "minimum", "predicted", "actual_minimum", "actual", "measured_at")
        if isinstance(history, list):
            for row in history[-30:]:
                if isinstance(row, dict) and all(finite(row.get(k)) for k in fields):
                    self.history.append({k: row[k] for k in fields})

    def cancel(self):
        if self.pending:
            self.status = "interrupted"
            self.pending = None

    def summary(self):
        errors = [abs(r["actual"] - r["predicted"]) for r in self.history]
        return dict(status=self.status, count=len(errors), last=self.history[-1] if errors else None,
                    mae=round(mean(errors), 3) if errors else None,
                    forecast=dict(self.pending) if self.pending else None)

    def report(self, now, temperature, below, bins, clock, zone, target, *, planned_at=None):
        if not finite(temperature) or below is None:
            self.cancel()
            return
        p = self.pending
        if p:
            if (p["cycle"] != below.cycle_id or p["target"] != target
                    or not 0 <= now - p["last"] <= 330):
                self.cancel()
                return
            p["last"] = now
            p["actual_minimum"] = min(p["actual_minimum"], temperature)
            # Accept a real reading within half a five-minute sampling interval.
            if now >= p["deadline"] - 150:
                self.pending = None
                if now - p["deadline"] > 150:
                    self.status = "missed"
                    return
                result = {k: p[k] for k in ("issued", "deadline", "minimum", "predicted", "actual_minimum")}
                self.history = self.history[-29:] + [dict(result, actual=temperature, measured_at=now)]
                self.status = "compared"
            return
        local = datetime.fromtimestamp(now, zone)
        deadline = datetime.combine(local.date(), clock, zone)
        if deadline.timestamp() <= now:
            deadline += timedelta(days=1)
        stamp = deadline.timestamp() if planned_at is None else planned_at
        if self.history and self.history[-1]["deadline"] >= stamp:
            return
        remaining = (stamp - now) / 60
        if remaining < 5 or remaining > 5 * len(bins):
            self.status = "insufficient"
            return
        result = forecast_remaining(bins, temperature, (now - below.started_at) / 60, remaining)
        if result is None:
            self.status = "insufficient"
            return
        self.pending = dict(issued=now, last=now, deadline=stamp, cycle=below.cycle_id,
                            target=target, actual_minimum=temperature, minimum=result.minimum,
                            predicted=result.at_deadline, samples=result.minimum_samples)
        self.status = "observing"
