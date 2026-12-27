"""Morning cooling analysis and start deferral. Related: runtime.py, start_learning.py."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil, isfinite
from statistics import mean

from .outdoor_learning import outdoor_neighborhood, valid_outdoor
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
        if (sample.get("sunny") != 1 or not valid_outdoor(temp)
                or (finite(off) and off > day and (not finite(peak) or peak < off or peak >= rise))):
            continue
        delays[day] = (rise - day, temp)
    peers = outdoor_neighborhood(delays.values(), outdoor, lambda row: row[1])
    return sunrise + max(row[0] for row in peers) if peers else None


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


# Estimate the loss from a confirmed peak, stopping at the first missing interval.
# Related: curve_tracker.py, curve_storage.py, predictive_off_control.py.
def _loss_until(hold, minutes):
    lag = hold["lag"]
    crossing = (hold["hold_seconds"] - hold["boiler_on_seconds"]) / 60
    if not 0 <= lag <= crossing or minutes < lag:
        return None
    peak = hold["peak"]
    target = hold["target_temperature"]
    if peak < target or hold["boiler_on_seconds"] <= 0:
        return None
    value = low = peak
    for index in range(ceil((minutes - lag) / 5)):
        change = hold["cooling"].get(index)
        if not finite(change):
            break
        value += change
        low = min(low, value)
    else:
        if minutes < crossing:
            return peak - low
    # A completed downward crossing supplies a conservative bound above setpoint
    # even after raw bins expire. Never extend below it without actual readings.
    low = min(low, target)
    if minutes < crossing:
        return peak - low
    observation = hold.get("below_target_cooling") or {}
    previous = None
    for sample in observation.get("samples", []):
        at, temp = sample.get("seconds"), sample.get("temperature")
        if not finite(at) or not finite(temp) or at < 0:
            return None
        if (at > 30 if previous is None else not 0 < at - previous <= 330):
            return None
        if temp > low + 1e-5:
            return None
        low, previous = temp, at
        if at >= (minutes - crossing) * 60 - 1e-5:
            return peak - low
    return None


# Share comparable histories between policy selection and actual cutoff.
# Related: runtime.py, predictive_off_control.py, curve_storage.py.
def _comparable(h, start, outdoor, sunrise):
    return (h.get("completed") and h.get("peak_confirmed") and not h.get("possible_solar_gain")
            and not h.get("exclusion_reason") and bool(h.get("sunrise_saving")) == sunrise
            and all(finite(h.get(k)) for k in ("start", "off", "peak", "lag",
                    "hold_seconds", "boiler_on_seconds", "target_temperature"))
            and abs(h["start"] - start) <= .5)


# Select weather after matching each candidate's run and peak. Related: predictive_off_control.py.
def _local_holds(rows, outdoor):
    if not finite(outdoor):
        return rows
    return outdoor_neighborhood(rows, outdoor, lambda h: h.get("outdoor")) or []


# Invert tenths of a degree and validate each duration against the full post-stop trace.
# Related: runtime.py, predictive_off_control.py.
def morning_runtime(holds, model, start, target, outdoor, remaining, elapsed, floor, minimum, *, setpoint):
    points = model._runtime_curve(outdoor)
    if not points or not model.runtime_samples or start >= target or remaining <= 0:
        return None
    lower = max(minimum, elapsed, min(row[0] for row in model.runtime_samples))
    upper = min(points[-1][0], elapsed + remaining)
    if lower > upper:
        return None
    peers = [h for h in holds if _comparable(h, start, outdoor, False)]
    if len(peers) < 3:
        return None
    for tenth in range(ceil(setpoint * 10 - 1e-6), int(target * 10 + 1e-6) + 1):
        candidate = tenth / 10
        if not points[0][1] - 1e-6 <= candidate - start <= points[-1][1] + 1e-6:
            continue
        duration = model.required_heating_minutes(start, candidate, outdoor, points=points)
        if not finite(duration):
            continue
        minutes = max(lower, duration)
        if minutes > upper + 1e-6:
            continue
        horizon = remaining - (minutes - elapsed)
        peak = model.predicted_peak(start, minutes, outdoor, points=points)
        if not finite(peak) or peak > target + 1e-6 or horizon <= 0:
            continue
        runs, losses = [], []
        matched = [h for h in peers if abs(h["boiler_on_seconds"] / 60 - minutes) <= max(5, minutes * .2)
                   and abs(h["peak"] - peak) <= .5]
        for h in _local_holds(matched, outdoor):
            run = h["boiler_on_seconds"] / 60
            loss = _loss_until(h, horizon)
            if loss is None:
                runs.clear()
                break
            runs.append(run)
            losses.append(loss)
        if len(runs) < 3 or not min(runs) <= minutes <= max(runs):
            continue
        required = ceil((floor + .05 + max(losses)) * 10 - 1e-6) / 10
        if candidate >= required and peak >= candidate - 1e-6:
            return dict(minutes=minutes, required_peak=candidate, predicted_peak=round(peak, 3),
                        minimum=round(candidate - max(losses), 3), samples=len(runs))
    return None


# Check coverage before warm-up. Only last_run may authorize early OFF.
# Related: runtime.py, curve_learning.py.
def regular_coverage(holds, model, start, target, outdoor, remaining, elapsed):
    points = model._runtime_curve(outdoor)
    if not points or not 0 < target - start <= points[-1][1]:
        return False
    duration = model.required_heating_minutes(start, target, outdoor, points=points)
    if not finite(duration):
        return False
    horizon = remaining - max(0, duration - elapsed)
    matches = [h for h in holds if _comparable(h, start, outdoor, False)
               and abs(h["peak"] - target) <= .5
               and abs(h["boiler_on_seconds"] / 60 - duration) <= max(5, duration * .2)
               and _loss_until(h, horizon) is not None]
    return len(_local_holds(matches, outdoor)) >= 3

# Compare now, the next five-minute review and the intact reservation.
# Future candidates are advisory only. Related: predictive_off_control.py.
def last_run(holds, *, elapsed, planned, remaining, temperature, start, outdoor,
             floor, peak, peak_at, sunrise=False):
    if (not all(map(finite, (elapsed, planned, remaining, temperature, start, floor, peak)))
            or not 0 < elapsed <= planned or remaining <= 0 or temperature < floor + .05):
        return None
    baseline = peak_at(elapsed)
    if not finite(baseline):
        return None
    candidates = []
    for duration in sorted({elapsed, min(elapsed + 5, planned), planned}):
        horizon = remaining - (duration - elapsed)
        projected = peak_at(duration)
        if horizon <= 0 or not finite(projected):
            continue
        estimate = min(peak, baseline) + projected - baseline
        losses, runtimes = [], []
        matched = []
        for h in holds:
            if not _comparable(h, start, outdoor, sunrise):
                continue
            run = h["boiler_on_seconds"] / 60
            if (abs(run - duration) > max(5, duration * .2)
                    or abs(h["off"] - temperature) > .5 or abs(h["peak"] - estimate) > .5):
                continue
            matched.append(h)
        for h in _local_holds(matched, outdoor):
            run = h["boiler_on_seconds"] / 60
            loss = _loss_until(h, horizon)
            if loss is None:
                # A truncated nearby trace cannot be counted as a successful long hold.
                losses.clear()
                break
            losses.append(loss)
            runtimes.append(run)
        if len(losses) < 3 or not min(runtimes) <= duration <= max(runtimes):
            continue
        required = ceil((floor + .05 + max(losses)) * 10 - 1e-6) / 10
        candidates.append(dict(minutes=duration, predicted_peak=estimate, required_peak=required,
                               minimum=round(min(temperature, estimate - max(losses)), 3),
                               samples=len(losses), safe=estimate >= required))
    if not candidates:
        return None
    return dict(candidates=candidates, stop_now=candidates[0]["minutes"] == elapsed and candidates[0]["safe"])


# Freeze one forecast per local deadline. Related: runtime.py, storage.py, climate.py.
# Persist optional observation state without affecting any heating command. Related: runtime.py, storage.py, panel.js.
def restored_departure_state(state):
    from .extension_history import copy_evidence
    state = copy_evidence(state)
    if (not isinstance(state, dict) or set(state) != {"status", "pending", "events", "sequence", "dropped"}
            or state["status"] not in ("waiting", "observing", "interrupted", "missed", "insufficient", "compared")
            or type(state["sequence"]) is not int or state["sequence"] < 0
            or type(state["dropped"]) is not int or state["dropped"] < 0
            or not isinstance(state["events"], list) or len(state["events"]) > 30
            or state["sequence"] != state["dropped"] + len(state["events"])
            or any(not isinstance(row, dict) or type(row.get("sequence")) is not int
                   or not 0 < row["sequence"] <= state["sequence"]
                   or not finite(row.get("at")) or not isinstance(row.get("reason"), str)
                   for row in state["events"])):
        return None
    if any(row["sequence"] != state["dropped"]+index+1 for index, row in enumerate(state["events"])):
        return None
    pending = state["pending"]
    if pending is not None:
        numbers = {"issued", "last", "deadline", "target", "actual_minimum", "minimum", "predicted", "samples"}
        if (not isinstance(pending, dict) or set(pending) != numbers | {"cycle"}
                or not isinstance(pending["cycle"], str) or not pending["cycle"]
                or not all(finite(pending[k]) for k in numbers)
                or not 0 <= pending["issued"] <= pending["last"] <= pending["deadline"] + 330
                or pending["deadline"] < pending["issued"] or pending["samples"] < 1):
            return None
    return state


class DepartureObserver:
    """Compare real cooling samples without scheduling heater commands."""

    def __init__(self, history=None, *, state=None):
        self.pending = None
        self.status = "waiting"
        self.history = []
        self.events = []
        self.sequence = self.dropped = 0
        fields = ("deadline", "issued", "minimum", "predicted", "actual_minimum", "actual", "measured_at")
        if isinstance(history, list):
            for row in history[-30:]:
                if isinstance(row, dict) and all(finite(row.get(k)) for k in fields):
                    self.history.append({k: row[k] for k in fields})
        restored = restored_departure_state(state)
        if restored is not None:
            self.status, self.pending = restored["status"], restored["pending"]
            self.events, self.sequence, self.dropped = restored["events"], restored["sequence"], restored["dropped"]

    # Record observation edges and real reports with bounded evidence. Related: operation_history_storage.py.
    def _record(self, now, reason, forecast=None, comparison=None):
        from .extension_history import copy_evidence
        self.sequence += 1
        self.events.append(dict(at=now, sequence=self.sequence, reason=reason, status=self.status,
                                forecast=copy_evidence(forecast), comparison=copy_evidence(comparison)))
        if len(self.events) > 30:
            self.events.pop(0)
            self.dropped += 1

    def snapshot(self):
        from copy import deepcopy
        return deepcopy(dict(status=self.status, pending=self.pending, events=self.events,
                             sequence=self.sequence, dropped=self.dropped))

    def events_since(self, sequence):
        from copy import deepcopy
        return deepcopy([row for row in self.events if row["sequence"] > sequence])

    def cancel(self, reason="CANCELLED", *, at=None):
        if self.pending:
            import time
            forecast = self.pending
            self.status = "interrupted"
            self.pending = None
            self._record(time.time() if at is None else at, reason, forecast)

    def summary(self, *, include_history=False):
        errors = [abs(r["actual"] - r["predicted"]) for r in self.history]
        result = dict(status=self.status, count=len(errors), last=self.history[-1] if errors else None,
                      mae=round(mean(errors), 3) if errors else None,
                      forecast=dict(self.pending) if self.pending else None)
        if include_history:
            result.update(history=[dict(row) for row in self.history], events=self.events_since(0), dropped=self.dropped)
        return result

    def report(self, now, temperature, below, bins, clock, zone, target, *, planned_at=None):
        if not finite(temperature) or below is None:
            self.cancel("TEMPERATURE_UNAVAILABLE" if not finite(temperature) else "COOLING_HOLD_ENDED", at=now)
            return
        p = self.pending
        if p:
            if (p["cycle"] != below.cycle_id or p["target"] != target
                    or not 0 <= now - p["last"] <= 330):
                self.cancel("CYCLE_CHANGED" if p["cycle"] != below.cycle_id else
                            "TARGET_CHANGED" if p["target"] != target else "REPORT_GAP", at=now)
                return
            p["last"] = now
            p["actual_minimum"] = min(p["actual_minimum"], temperature)
            # Accept a real reading within half a five-minute sampling interval.
            if now >= p["deadline"] - 150:
                self.pending = None
                if now - p["deadline"] > 150:
                    self.status = "missed"
                    self._record(now, "DEADLINE_MISSED", p)
                    return
                result = {k: p[k] for k in ("issued", "deadline", "minimum", "predicted", "actual_minimum")}
                self.history = self.history[-29:] + [dict(result, actual=temperature, measured_at=now)]
                self.status = "compared"
                self._record(now, "COMPARED", p, self.history[-1])
            else:
                self._record(now, "REPORT", p)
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
            if self.status != "insufficient":
                self.status = "insufficient"
                self._record(now, "HORIZON_UNSUPPORTED")
            self.status = "insufficient"
            return
        result = forecast_remaining(bins, temperature, (now - below.started_at) / 60, remaining)
        if result is None:
            if self.status != "insufficient":
                self.status = "insufficient"
                self._record(now, "COOLING_EVIDENCE_UNAVAILABLE")
            self.status = "insufficient"
            return
        self.pending = dict(issued=now, last=now, deadline=stamp, cycle=below.cycle_id,
                            target=target, actual_minimum=temperature, minimum=result.minimum,
                            predicted=result.at_deadline, samples=result.minimum_samples)
        self.status = "observing"
        self._record(now, "ISSUED", self.pending)
