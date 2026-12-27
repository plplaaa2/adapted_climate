"""Track heating and cooling cycles; related: curve_learning.py, curve_types.py, runtime.py."""

from __future__ import annotations

from dataclasses import replace
from math import isfinite
from uuid import uuid4

from .const import DEFAULT_PEAK_OBSERVATION_HOURS, MAX_CLOCK_SKEW_SECONDS
from .curve_types import BUCKET_SECONDS, CURVE_TYPES, BelowTargetCooling, CurveCycle, CurveResult
from .history import PeakTracker, TemperatureHistory
from .off_response import valid_profile
from .peak_prediction import heating_outdoor_bucket

# Bound cooling observation time; related: curve_learning.py, runtime.py.
MAX_COOLING_SECONDS = 3 * 3600


# Integrate a fully covered ON interval; related: runtime.py, curve_learning.py.
def heating_outdoor_mean(reports, start: float, end: float) -> float | None:
    covered = start
    weighted = 0.0
    for index, (at, value, expiry) in enumerate(reports):
        next_at = reports[index + 1][0] if index + 1 < len(reports) else end
        left, right = max(at, start), min(next_at, expiry, end)
        if right <= left:
            continue
        if left > covered or heating_outdoor_bucket(value) is None:
            return None
        weighted += (right - left) * value
        covered = right
        if covered == end:
            break
    return weighted / (end - start) if end > start and covered == end else None


class CurveTracker:
    """Use confirmed switch transitions and held HA sensor state for 5-minute bins."""

    def __init__(self, max_peak_wait_seconds: float = DEFAULT_PEAK_OBSERVATION_HOURS * 3600, *,
                 minimum_heating_seconds: float | None = None) -> None:
        self.max_peak_wait_seconds = max_peak_wait_seconds
        self.minimum_heating_seconds = minimum_heating_seconds
        self.cycle: CurveCycle | None = None
        self.heater: bool | None = None
        self.temperature: float | None = None
        self.last_off_at: float | None = None
        self.pending: list[CurveResult] = []
        self._below_target_cooling: BelowTargetCooling | None = None
        self._pending_below_target_cooling: list[tuple[str, dict]] = []
        self._cooling_tail: CurveTracker | None = None
        self._skip_until_report = False
        self.preset = "home"

    def set_preset(self, preset: str, now: float) -> None:
        """Invalidate an active curve when its target-temperature preset changes."""
        if preset == self.preset:
            return
        self.invalidate_hold("MANUAL_PRESET_CHANGE")
        if self.heater is not False:
            self.invalidate("MANUAL_PRESET_CHANGE")
        self.preset = preset

    def seed(self, heater: bool | None, temperature: float | None, now: float, *,
             confirmed_off_at: float | None = None) -> None:
        """A restart establishes state but never invents an earlier ON boundary."""
        self.heater = heater
        self.temperature = (
            temperature if temperature is not None and isfinite(temperature)
            and -10 <= temperature <= 50 else None
        )
        self.last_off_at = (confirmed_off_at if heater is False and confirmed_off_at is not None
                            and confirmed_off_at <= now else None)

    def invalidate(self, reason: str) -> None:
        if self.cycle is not None:
            self.cycle.invalid_reason = reason

    # Preserve the existing peak observer across target edits; related: runtime.py.
    def invalidate_hold(self, reason: str) -> None:
        cycle = self.cycle
        if cycle is not None and cycle.hold_settings is not None and cycle.hold_exclusion is None:
            cycle.hold_exclusion = reason
        if self._cooling_tail is not None:
            self._cooling_tail.invalidate_hold(reason)

    # Capture the crossing from actual reports; related: runtime.py, curve_storage.py.
    def report_temperature(self, temperature: float | None, now: float, *,
                           outdoor_temperature: float | None = None, peak_profile=None) -> None:
        """Advance held state to event time, then apply the actual new sensor state."""
        if self._skip_until_report:
            self._skip_until_report = False
            if self.cycle is not None:
                valid = (temperature if temperature is not None and isfinite(temperature)
                         and -10 <= temperature <= 50 else None)
                self._skip_missed_ticks(self.cycle, now, valid)
        self.advance(now, confirm_peak=False)
        if self._cooling_tail is not None:
            self._cooling_tail.report_temperature(temperature, now, outdoor_temperature=outdoor_temperature)
            self._drain_cooling_tail()
        self.temperature = (
            temperature if temperature is not None and isfinite(temperature)
            and -10 <= temperature <= 50 else None
        )
        self._report_below_target_cooling(now, self.temperature, outdoor_temperature)
        cycle = self.cycle
        if cycle is None:
            return
        if self.temperature is None:
            self.last_off_at = None
            cycle.invalid_reason = "SENSOR_UNAVAILABLE"
            if cycle.peak_at is not None:
                self._finish_cooling(now, "SENSOR_UNAVAILABLE")
                self.cycle = None
            elif cycle.heating_saved:
                self._finish_late_hold(now, "SENSOR_UNAVAILABLE")
            return
        if cycle.off_at is None:
            cycle.on_history.add(now, self.temperature)
        # Stop before the first rebound, including before solar observation starts.
        # Related: curve_learning.py, start_learning.py, solar_observation.py.
        if (cycle.sunrise_saving and cycle.peak_at is not None
                and cycle.cooling_previous_report_temperature is not None
                and self.temperature > cycle.cooling_previous_report_temperature + 1e-6):
            self._finish_cooling(now, "COOLING_RISE")
            self.cycle = None
            return
        if cycle.hold_maximum is not None and self.temperature > cycle.hold_maximum[1]:
            cycle.hold_maximum = (now, self.temperature)
        if cycle.off_at is not None and cycle.hold_settings is not None:
            previous_at, previous_value = (
                (cycle.cooling_previous_report_at, cycle.cooling_previous_report_temperature)
                if cycle.peak_at is not None else
                cycle.off_reports[-1] if cycle.off_reports else (None, None)
            )
            target = cycle.hold_settings["target_temperature"]
            if (previous_at is not None and now > previous_at and previous_value is not None
                    and previous_value > target + 1e-6 and self.temperature <= target + 1e-6
                    and cycle.hold_crossing is None):
                cycle.hold_crossing = (now, outdoor_temperature, self.temperature)
            if cycle.peak_at is not None:
                self._start_below_target_cooling(cycle, now, outdoor_temperature)
                if self._finish_target_cooling(cycle, now):
                    return
        if cycle.off_at is not None and cycle.peak_at is None:
            previous = cycle.off_reports[-1] if cycle.off_reports else None
            # Measure excess independently of peak confirmation; related: runtime.py, curve_storage.py.
            excess = cycle.sunrise_peak_excess
            if (excess is not None and now >= excess["sunrise_at"]
                    and (previous is None or now > previous[0])):
                difference = self.temperature - excess["predicted_peak"]
                maximum = excess.get("maximum_excess")
                excess["maximum_excess"] = difference if maximum is None else max(maximum, difference)
                if difference >= excess.get("threshold", 1.0) - 1e-6 and "first_at" not in excess:
                    # Reliable OFF forecasts end observation only on strict excess; related: runtime.py.
                    if not excess.get("ends_observation") or difference > excess.get("threshold", 0.5) + 1e-9:
                        excess.update(first_at=now, first_temperature=self.temperature)
                if excess.get("ends_observation") and "first_at" in excess:
                    cycle.invalid_reason = "SUNRISE_PEAK_EXCESS"
                    self._finish_heating(now, "SUNRISE_PEAK_EXCESS")
                    self.cycle = None
                    return
            if len(cycle.off_reports) < 4096:
                if previous is None or now > previous[0]:
                    cycle.off_reports.append((now, self.temperature))
            else:
                cycle.invalid_reason = "OBSERVATION_OVERFLOW"
            # Shared confirmation avoids ending learning on an initial dip or one noisy decline.
            # Related: history.py PeakTracker and runtime.py measured Peak comparisons.
            confirmed = cycle.peak_tracker is not None and cycle.peak_tracker.report(
                self.temperature, now, profile=peak_profile,
                off_temperature=cycle.off_temperature)
            if (cycle.hold_crossing is not None and cycle.peak_tracker is not None
                    and cycle.peak_tracker.peak_at > cycle.hold_crossing[0]):
                cycle.hold_crossing = None
            if confirmed and cycle.peak_tracker.peak_at >= cycle.off_at:
                cycle.peak_at = cycle.peak_tracker.peak_at
                cycle.peak_temperature = cycle.peak_tracker.peak_temperature
                cycle.cooling_baseline = cycle.peak_temperature
                cycle.cooling_last_temperature = cycle.peak_temperature
                cycle.cooling_last_tick = cycle.peak_at
                cycle.cooling_next_tick = cycle.peak_at + BUCKET_SECONDS
                cycle.cooling_previous_report_temperature = self.temperature
                cycle.cooling_previous_report_at = now
                self._finish_heating(now, "PEAK_CONFIRMED")
                # Reject a rebound hidden in delayed peak confirmation. Related: curve_learning.py.
                end_of_cooling = None
                if cycle.sunrise_saving:
                    previous = cycle.peak_temperature
                    for at, value in cycle.off_reports:
                        if at <= cycle.peak_at:
                            continue
                        if value > previous + 1e-6:
                            end_of_cooling = at
                            break
                        previous = value
                # Retroactive cooling ticks retain the old held value, not the later decline.
                # Related: curve_storage.py; actual report timestamps must not be backdated.
                # Rebuild cooling bins from held actual reports during confirmation, never backdate a drop.
                stop_target = self._cooling_stop_target(cycle)
                stop_crossing_at = None
                if stop_target is not None:
                    for at, value in cycle.off_reports:
                        if at >= cycle.peak_at and value <= stop_target + 1e-6:
                            stop_crossing_at = at
                            break
                end = stop_crossing_at if stop_crossing_at is not None else now
                early_rise = end_of_cooling is not None and end_of_cooling <= end
                if early_rise:
                    end = end_of_cooling
                if cycle.hold_settings is None:
                    end = min(end, cycle.peak_at + MAX_COOLING_SECONDS)
                while cycle.cooling_next_tick <= end:
                    held = cycle.peak_temperature
                    for at, value in cycle.off_reports:
                        if at >= cycle.cooling_next_tick:
                            break
                        if at >= cycle.peak_at:
                            held = value
                    index = int((cycle.cooling_next_tick - cycle.peak_at) / BUCKET_SECONDS) - 1
                    cycle.cooling_buckets[index] = round(held - cycle.cooling_last_temperature, 3)
                    cycle.cooling_last_temperature = held
                    cycle.cooling_last_tick = cycle.cooling_next_tick
                    cycle.cooling_next_tick += BUCKET_SECONDS
                if cycle.hold_settings is not None:
                    self._start_below_target_cooling(cycle, now, outdoor_temperature)
                if early_rise:
                    self._finish_cooling(end, "COOLING_RISE")
                    self.cycle = None
                    return
                if stop_crossing_at is not None:
                    self._finish_cooling(
                        stop_crossing_at,
                        "SUNRISE_COOLING_TARGET" if cycle.sunrise_saving else "TARGET_REACHED",
                    )
                    self.cycle = None
                    return
            if cycle.peak_tracker is not None:
                cycle.candidate_peak_at = cycle.peak_tracker.peak_at
                cycle.candidate_peak_temperature = cycle.peak_tracker.peak_temperature
                # Continue observing rebounds until Peak or another termination; related: history.py, runtime.py.
            if cycle.hold_settings is None and self._finish_sunrise_cooling(now, cycle):
                return
            self.advance(now)
        elif cycle.peak_at is not None:
            if cycle.hold_settings is None and self._finish_sunrise_cooling(now, cycle):
                return
            previous_report = cycle.cooling_previous_report_temperature
            if (cycle.cooling_previous_report_at is None
                    or now > cycle.cooling_previous_report_at):
                if previous_report is not None and self.temperature > previous_report + 1e-9:
                    first_rise = cycle.cooling_first_rise_temperature
                    if first_rise is not None and self.temperature > first_rise + 1e-9:
                        self._finish_cooling(now, "REPEATED_RISE")
                        self.cycle = None
                        return
                    if first_rise is None:
                        # Keep the first rebound as the reference across later dips.
                        cycle.cooling_first_rise_temperature = self.temperature
                cycle.cooling_previous_report_temperature = self.temperature
                cycle.cooling_previous_report_at = now

    def switch(self, heater: bool | None, now: float, *, start_reason: str = "UNKNOWN",
               off_reason: str = "UNKNOWN", mode: str = "UNKNOWN",
               off_context: dict | None = None, off_slope: float | None = None,
               response_observed: bool | None = None,
               outdoor_temperature: float | None = None, target_peak_temperature: float | None = None,
               sunrise_saving: bool = False, sunrise_prediction: dict | None = None,
               sunrise_peak_excess: dict | None = None, hold_settings: dict | None = None,
               outdoor_expires_at: float | None = None, off_setpoint: float | None = None,
               off_stop_tolerance: float | None = None) -> None:
        """Create or end an episode only at a confirmed aggregate switch transition."""
        # Invalidate before advancing a rejected outage; related: runtime.py.
        if heater is not None:
            self.advance(now)
        previous = self.heater
        if heater is not False:
            reason = "NEXT_ON" if heater else "HEATER_UNAVAILABLE"
            self._finish_below_target_cooling(now, reason)
            if self._cooling_tail is not None:
                self._cooling_tail.close_incomplete(now, reason)
                self._drain_cooling_tail()
        if heater is None:
            self.invalidate("HEATER_UNAVAILABLE")
            if self.cycle is not None and self.cycle.hold_settings is not None:
                self.close_incomplete(now, "HEATER_UNAVAILABLE")
            self.last_off_at = None
            self.heater = None
            return
        if heater is previous:
            return
        if heater:
            self.last_off_at = None
            if self.cycle is not None:
                if self.cycle.peak_at is not None:
                    self._finish_cooling(now, "NEXT_ON")
                else:
                    self._finish_heating(now, "NEXT_ON_BEFORE_PEAK", automatic_restart=(
                        start_reason == "THRESHOLD_START" and len(self.cycle.off_reports) > 1
                        and target_peak_temperature is not None
                        and self.cycle.target_peak_temperature == target_peak_temperature))
                self.cycle = None
            if self.temperature is not None and previous is False:
                kind = ("PREDICTIVE_WARM_HEATING" if start_reason == "PREDICTIVE_START"
                        else "WARM_HEATING")
                self.cycle = CurveCycle(
                    str(uuid4()), now, start_reason, mode, kind, self.temperature,
                    self.temperature, now, now + BUCKET_SECONDS,
                )
                self.cycle.preset = self.preset
                self.cycle.minimum_heating_seconds = self.minimum_heating_seconds
                self.cycle.hold_settings = hold_settings
                if hold_settings is not None:
                    self.cycle.hold_maximum = (now, self.temperature)
                self.cycle.outdoor_temperature = outdoor_temperature
                if outdoor_expires_at is not None:
                    self.cycle.heating_outdoor_reports.append((now, outdoor_temperature, outdoor_expires_at))
                self.cycle.on_history.add(now, self.temperature)
                if self.preset == "away":
                    self.cycle.invalid_reason = "AWAY_CYCLE"
        else:
            self.last_off_at = now if previous is True else None
            if self.cycle is not None and previous is True:
                self.cycle.outdoor_mean = self.heating_weather(now)
                self.cycle.heating_outdoor_reports.clear()
                self.cycle.outdoor_end = outdoor_temperature
                self.cycle.off_at = now
                self.cycle.off_temperature = self.temperature
                self.cycle.off_reason = off_reason
                self.cycle.target_peak_temperature = target_peak_temperature
                self.cycle.off_setpoint = off_setpoint
                self.cycle.off_stop_tolerance = off_stop_tolerance
                self.cycle.sunrise_saving = sunrise_saving
                self.cycle.sunrise_prediction = sunrise_prediction
                self.cycle.sunrise_peak_excess = sunrise_peak_excess
                # Use the shared held-state five-minute regression for new OFF evidence; related: history.py, runtime.py.
                self.cycle.slope_at_off = self.cycle.on_history.slope(now, held_states=True)
                if off_context is not None:
                    self.cycle.off_context = off_context
                    self.cycle.slope_at_off = off_slope
                if self.temperature is not None:
                    self.cycle.off_reports = [(now, self.temperature)]
                    self.cycle.peak_tracker = PeakTracker(
                        now, now, self.temperature, self.temperature,
                        (response_observed if response_observed is not None else
                         self.temperature - self.cycle.baseline >= 0.1 - 1e-9)
                    )
                self.cycle.candidate_peak_at = now
                self.cycle.candidate_peak_temperature = self.temperature
                if self.temperature is None:
                    self.cycle.invalid_reason = "SENSOR_UNAVAILABLE"
        self.heater = heater

    def advance(self, now: float, *, confirm_peak: bool = True) -> None:
        """Close elapsed five-minute bins without inventing new sensor reports."""
        cycle = self.cycle
        if cycle is None or not isfinite(now):
            return
        if self._skip_until_report:
            return
        heating_limit = cycle.peak_at
        # Keep ON-to-Peak buckets through the configured horizon; related: history.py.
        # Freeze the MAE-selected horizon at OFF; related: runtime.py.
        sunrise_end = bool((cycle.sunrise_peak_excess or {}).get("ends_observation"))
        bucket_limit = (float("inf") if sunrise_end else
                        cycle.off_at + self.max_peak_wait_seconds
                        if cycle.off_at is not None else cycle.started_at + self.max_peak_wait_seconds)
        while (cycle.next_tick <= now and cycle.next_tick <= bucket_limit
               and (heating_limit is None or cycle.next_tick <= heating_limit)):
            if self.temperature is not None:
                index = int((cycle.next_tick - cycle.started_at) / BUCKET_SECONDS) - 1
                cycle.heating_buckets[index] = round(self.temperature - cycle.last_temperature, 3)
                cycle.last_temperature = self.temperature
            else:
                cycle.invalid_reason = "SENSOR_UNAVAILABLE"
            cycle.last_tick = cycle.next_tick
            cycle.next_tick += BUCKET_SECONDS
        if cycle.peak_at is not None and cycle.cooling_next_tick is not None:
            cooling_limit = cycle.peak_at + MAX_COOLING_SECONDS
            end = now if cycle.hold_settings is not None else min(now, cooling_limit)
            while cycle.cooling_next_tick <= end and cycle.off_at is not None:
                if self.temperature is not None and cycle.cooling_last_temperature is not None:
                    index = int((cycle.cooling_next_tick - cycle.peak_at) / BUCKET_SECONDS) - 1
                    cycle.cooling_buckets[index] = round(self.temperature - cycle.cooling_last_temperature, 3)
                    cycle.cooling_last_temperature = self.temperature
                else:
                    cycle.invalid_reason = "SENSOR_UNAVAILABLE"
                cycle.cooling_last_tick = cycle.cooling_next_tick
                cycle.cooling_next_tick += BUCKET_SECONDS
            if cycle.hold_settings is None and now >= cooling_limit:
                self._finish_cooling(cooling_limit, "THREE_HOUR_TIMEOUT")
                self.cycle = None
                return
        limit = (cycle.off_at + self.max_peak_wait_seconds
                 if cycle.peak_at is None and cycle.off_at is not None and not sunrise_end else None)
        if limit is not None and now >= limit and not cycle.heating_saved:
            self._finish_heating(now, "PEAK_TIMEOUT")
            if cycle.hold_settings is not None and cycle.invalid_reason is None:
                # Continue cooling evidence after the control observer expires; related: runtime.py.
                tail = CurveTracker(self.max_peak_wait_seconds)
                tail.seed(False, self.temperature, now, confirmed_off_at=cycle.off_at)
                tail.cycle = cycle
                self._cooling_tail = tail
            self.cycle = None

    def _off_profile(self, cycle: CurveCycle) -> dict | None:
        """Sample held OFF reports on a five-minute grid and retain the exact last peak report."""
        if (cycle.off_at is None or cycle.off_temperature is None or cycle.peak_at is None
                or cycle.peak_temperature is None or cycle.slope_at_off is None
                or cycle.peak_at < cycle.off_at):
            return None
        duration = cycle.peak_at - cycle.off_at
        reports = [(at, value) for at, value in cycle.off_reports if at <= cycle.peak_at]
        times = list(range(0, int(duration), int(BUCKET_SECONDS))) + [duration]
        points = []
        index = 0
        for elapsed in times:
            while index + 1 < len(reports) and reports[index + 1][0] <= cycle.off_at + elapsed:
                index += 1
            points.append([elapsed / 60, reports[index][1] - cycle.off_temperature])
        profile = {
            "duration": (cycle.off_at - cycle.started_at) / 60,
            "slope": cycle.slope_at_off,
            "rise": cycle.peak_temperature - cycle.off_temperature,
            "points": points,
        }
        if duration == 0 and cycle.peak_temperature == cycle.off_temperature:
            profile["points"] = [[0, 0]]
        if cycle.off_context is not None:
            profile["context"] = cycle.off_context
        return profile if valid_profile(
            profile, max_peak_wait_minutes=(float("inf") if
                (cycle.sunrise_peak_excess or {}).get("ends_observation") else self.max_peak_wait_seconds / 60)
        ) else None

    # Keep the saving ON profile independent of the qualified residual; related: runtime.py, curve_storage.py.
    def _sunrise_heating_result(self, cycle, original):
        if not cycle.sunrise_saving or cycle.off_at is None:
            return None
        buckets = {index: value for index, value in cycle.heating_buckets.items()
                   if cycle.started_at + (index + 1) * BUCKET_SECONDS <= cycle.off_at}
        residual = original.residual_rise
        target = cycle.target_peak_temperature
        peak = cycle.peak_temperature
        if (original.invalid_reason is not None or target is None or peak is None
                or not target - .1 <= peak <= target + .5 or residual is None or residual < 0):
            residual = None
        return replace(original, curve_type="SUNRISE_HEATING", sunrise_saving=False,
                       buckets=buckets, residual_rise=residual, off_profile=None,
                       heating_hold=None, invalid_reason=cycle.invalid_reason)

    def _finish_heating(self, now: float, reason: str, *, automatic_restart: bool = False) -> None:
        cycle = self.cycle
        if cycle is None or cycle.heating_saved:
            return
        cycle.heating_saved = True
        heating_buckets = {
            index: value for index, value in cycle.heating_buckets.items()
            if cycle.peak_at is None
            or cycle.started_at + (index + 1) * BUCKET_SECONDS <= cycle.peak_at
        }
        self.pending.append(CurveResult(
            cycle.id, cycle.curve_type, cycle.start_reason, cycle.off_reason, reason,
            cycle.mode, cycle.started_at, cycle.off_at, cycle.peak_at, now,
            heating_buckets,
            (cycle.peak_temperature - cycle.off_temperature
             if cycle.peak_temperature is not None and cycle.off_temperature is not None else None),
            cycle.invalid_reason or (
                "SUNRISE_PEAK_EXCESS" if (cycle.sunrise_peak_excess or {}).get("first_at") is not None
                and cycle.sunrise_peak_excess["first_at"] <= now else
                "INCOMPLETE_PEAK" if cycle.peak_at is None else None
            ),
            cycle.preset, self._off_profile(cycle),
            cycle.baseline, cycle.off_temperature, cycle.peak_temperature, cycle.slope_at_off,
            peak_confirmation_drop=(cycle.peak_temperature - cycle.peak_tracker.previous_temperature
                                    if cycle.peak_at is not None and cycle.peak_tracker is not None
                                    and cycle.peak_tracker.previous_temperature is not None else None),
            peak_confirmation_reports=cycle.peak_tracker.decline_reports if cycle.peak_tracker else None,
            sunrise_peak_excess=cycle.sunrise_peak_excess,
            peak_confirmation_extra_drop=cycle.peak_tracker.confirmation_extra_drop if cycle.peak_tracker else None,
            outdoor_temperature=cycle.outdoor_temperature,
            outdoor_mean=cycle.outdoor_mean,
            outdoor_end=cycle.outdoor_end,
            target_peak_temperature=cycle.target_peak_temperature,
            off_setpoint=cycle.off_setpoint,
            off_stop_tolerance=cycle.off_stop_tolerance,
            observed_peak_temperature=cycle.candidate_peak_temperature,
            automatic_restart=automatic_restart,
            sunrise_saving=cycle.sunrise_saving,
            sunrise_prediction=cycle.sunrise_prediction,
            heating_learning_checks=cycle.heating_learning_checks(),
            start_request=cycle.start_request,
            # Pass confirmed diagnostics through to curve_storage.py.
            # Keep interrupted holds out of feedback. Related: start_feedback.py, curve_storage.py.
            start_trace=(dict(cycle.start_trace, hold_exclusion=cycle.hold_exclusion)
                         if cycle.start_trace and cycle.hold_exclusion else cycle.start_trace),
            heating_hold=(self._hold_record(cycle, reason) if cycle.peak_at is None
                          and (reason != "PEAK_TIMEOUT" or cycle.invalid_reason) else None),
        ))
        saving = self._sunrise_heating_result(cycle, self.pending[-1])
        if saving is not None:
            self.pending.append(saving)

    # Use the measured mean through the current decision time; related: runtime.py.
    def heating_weather(self, now: float) -> float | None:
        cycle = self.cycle
        if cycle is None:
            return None
        if cycle.off_at is not None:
            return cycle.outdoor_mean
        if now <= cycle.started_at:
            return cycle.outdoor_temperature
        return heating_outdoor_mean(cycle.heating_outdoor_reports, cycle.started_at, now)

    # Pair cooling bins with outdoor reports on the same timeline; related: runtime.py.
    def report_cooling_outdoor(self, now: float, value: float | None, expires_at: float) -> None:
        if self._cooling_tail is not None:
            self._cooling_tail.report_cooling_outdoor(now, value, expires_at)
        cycle = self.cycle
        if cycle is not None and cycle.off_at is not None and self.heater is False:
            cycle.cooling_outdoor_reports.append((now, value, expires_at))
        elif cycle is not None and self.heater is True:
            cycle.heating_outdoor_reports.append((now, value, expires_at))

    @staticmethod
    def _cooling_outdoor_groups(cycle: CurveCycle, weather=None) -> dict[int, str]:
        reports = cycle.cooling_outdoor_reports
        if not reports or cycle.peak_at is None:
            return {}
        groups = {}
        report_index = 0
        for index in sorted(cycle.cooling_buckets):
            cursor = cycle.peak_at + index * BUCKET_SECONDS
            end = cursor + BUCKET_SECONDS
            weighted = 0.0
            while cursor < end:
                while report_index + 1 < len(reports) and reports[report_index + 1][0] <= cursor:
                    report_index += 1
                at, value, expires_at = reports[report_index]
                next_at = reports[report_index + 1][0] if report_index + 1 < len(reports) else end
                stop = min(end, next_at)
                if at > cursor or value is None or expires_at < stop:
                    break
                weighted += value * (stop - cursor)
                cursor = stop
            if cursor == end:
                # Resolve the shared model lazily; related: curve_learning.py.
                from .curve_learning import CurveStandards

                group = CurveStandards.outdoor_bucket(weighted / BUCKET_SECONDS)
                if group is not None:
                    groups[index] = group
                    # Retain measured temperatures for adaptive neighborhoods. Related: curve_storage.py.
                    if weather is not None:
                        weather[index] = weighted / BUCKET_SECONDS
        return groups

    # Stop recording at the measured threshold tied to this OFF decision; related: runtime.py.
    # A delayed solar confirmation owns its original onset, not detection time.
    # Related: runtime.py, solar_observation.py, start_learning.py.
    def stop_saving_cooling_at_rise(self, onset: float) -> None:
        if self._cooling_tail is not None:
            self._cooling_tail.stop_saving_cooling_at_rise(onset)
            self._drain_cooling_tail()
        cycle = self.cycle
        if (cycle is not None and cycle.sunrise_saving and cycle.peak_at is not None
                and onset >= cycle.peak_at):
            cycle.cooling_buckets = {
                i: delta for i, delta in cycle.cooling_buckets.items()
                if cycle.peak_at + (i + 1) * BUCKET_SECONDS < onset
            }
            self._finish_cooling(onset, "COOLING_RISE")
            self.cycle = None
        below = self._below_target_cooling
        if below is not None and below.sunrise_saving and onset >= below.started_at:
            below.samples = [s for s in below.samples if below.started_at + s["seconds"] < onset]
            if below.samples:
                below.minimum_temperature = min(s["temperature"] for s in below.samples)
            self._finish_below_target_cooling(onset, "COOLING_RISE")

    def _cooling_stop_target(self, cycle: CurveCycle) -> float | None:
        if cycle.hold_settings is not None:
            target = cycle.hold_settings["target_temperature"]
            tolerance = cycle.hold_settings.get("cold_tolerance")
            return target - tolerance if tolerance is not None else target
        if cycle.sunrise_saving and cycle.target_peak_temperature is not None:
            return cycle.target_peak_temperature - 0.5
        return None

    def _finish_sunrise_cooling(self, now: float, cycle: CurveCycle) -> bool:
        stop_target = self._cooling_stop_target(cycle)
        if (cycle.sunrise_saving and cycle.peak_at is not None and self.temperature is not None
                and stop_target is not None
                and self.temperature <= stop_target + 1e-9):
            self._finish_cooling(now, "SUNRISE_COOLING_TARGET")
            self.cycle = None
            return True
        return False

    def _start_below_target_cooling(self, cycle: CurveCycle, now: float, outdoor_temperature: float | None) -> None:
        if (cycle.below_target_started or cycle.hold_settings is None
                or cycle.hold_crossing is None or cycle.peak_at is None
                or cycle.hold_crossing[0] < cycle.peak_at):
            return
        cycle.below_target_started = True
        crossing_at, crossing_outdoor, crossing_temperature = cycle.hold_crossing
        tolerance = cycle.hold_settings.get("cold_tolerance")
        if (self.heater is False and cycle.invalid_reason is None and tolerance is not None
                and not (cycle.sunrise_saving and (cycle.sunrise_peak_excess or {}).get("first_at") is not None)):
            lower_temperature = cycle.hold_settings["target_temperature"] - tolerance
            self._below_target_cooling = BelowTargetCooling(
                cycle.id, crossing_at, lower_temperature, crossing_temperature,
                sunrise_saving=cycle.sunrise_saving,
            )
            self._report_below_target_cooling(crossing_at, crossing_temperature, crossing_outdoor)
            # Replay reports already received while waiting to confirm the peak; related: history.py.
            for at, temperature in cycle.off_reports:
                if self._below_target_cooling is None:
                    break
                if at > crossing_at:
                    outdoor = outdoor_temperature if at == now else None
                    self._report_below_target_cooling(at, temperature, outdoor)

    # Close cooling at target minus cold_tolerance; related: runtime.py, curve_storage.py.
    def _finish_target_cooling(self, cycle: CurveCycle, now: float) -> bool:
        stop_target = self._cooling_stop_target(cycle)
        if stop_target is None or cycle.peak_at is None or self.temperature is None:
            return False
        if self.temperature <= stop_target + 1e-6:
            self._finish_cooling(
                now,
                "SUNRISE_COOLING_TARGET" if cycle.sunrise_saving else "TARGET_REACHED",
            )
            self.cycle = None
            return True
        return False

    def _report_below_target_cooling(self, now: float, temperature: float | None,
                                     outdoor_temperature: float | None) -> None:
        cooling = self._below_target_cooling
        if cooling is None:
            return
        if temperature is None:
            self._finish_below_target_cooling(now, "SENSOR_UNAVAILABLE")
        # Do not admit the rising sample into a saved cooling interval. Related: start_learning.py.
        elif cooling.sunrise_saving and temperature > cooling.minimum_temperature + 1e-6:
            self._finish_below_target_cooling(now, "COOLING_RISE")
        elif cooling.report(now, temperature, outdoor_temperature):
            self._finish_below_target_cooling(now, "LOWER_REACHED")

    def _finish_below_target_cooling(self, now: float, reason: str) -> None:
        cooling = self._below_target_cooling
        if cooling is None:
            return
        self._below_target_cooling = None
        self._pending_below_target_cooling.append((cooling.cycle_id, {
            "started_at": cooling.started_at, "ended_at": now, "end_reason": reason,
            "lower_temperature": cooling.lower_temperature, "minimum_temperature": cooling.minimum_temperature,
            "samples": cooling.samples,
        }))

    @staticmethod
    def _hold_record(cycle: CurveCycle, reason: str) -> dict | None:
        if cycle.hold_settings is None:
            return None
        invalid_reason = cycle.hold_exclusion or cycle.invalid_reason
        completed = reason == "TARGET_REACHED" and invalid_reason is None and cycle.hold_crossing is not None
        ended_at, outdoor_end = cycle.hold_crossing[:2] if completed else (None, None)
        outdoor_start = cycle.outdoor_temperature
        paired = outdoor_start is not None and outdoor_end is not None
        return {
            **cycle.hold_settings,
            "cycle_id": cycle.id, "started_at": cycle.started_at, "off_at": cycle.off_at,
            "ended_at": ended_at,
            "hold_seconds": ended_at - cycle.started_at if completed else None,
            "boiler_on_seconds": cycle.off_at - cycle.started_at if cycle.off_at is not None else None,
            "outdoor_start": outdoor_start, "outdoor_end": outdoor_end,
            "outdoor_mean": (outdoor_start + outdoor_end) / 2 if paired else None,
            "outdoor_change": outdoor_end - outdoor_start if paired else None,
            "peak_temperature": cycle.hold_maximum[1] if cycle.hold_maximum else None,
            "peak_at": cycle.hold_maximum[0] if cycle.hold_maximum else None,
            "peak_confirmed": cycle.peak_at is not None,
            "start_reason": cycle.start_reason, "preset": cycle.preset,
            "completed": completed, "exclusion_reason": None if completed else invalid_reason or reason,
            "sunrise_saving": cycle.sunrise_saving,
            "possible_solar_gain": (cycle.sunrise_peak_excess or {}).get("first_at") is not None,
        }

    def _finish_cooling(self, now: float, reason: str, *, include_unconfirmed: bool = False) -> None:
        cycle = self.cycle
        if cycle is None or (cycle.peak_at is None and not include_unconfirmed):
            return
        weather = {}
        self.pending.append(CurveResult(
            cycle.id, "COOLING", cycle.start_reason, cycle.off_reason, reason,
            cycle.mode, cycle.started_at, cycle.off_at, cycle.peak_at, now,
            dict(cycle.cooling_buckets), None, cycle.invalid_reason, cycle.preset,
            start_temperature=cycle.baseline, off_temperature=cycle.off_temperature,
            peak_temperature=cycle.peak_temperature, slope_at_off=cycle.slope_at_off,
            peak_confirmation_drop=(cycle.peak_temperature - cycle.peak_tracker.previous_temperature
                                    if cycle.peak_temperature is not None and cycle.peak_tracker is not None
                                    and cycle.peak_tracker.previous_temperature is not None else None),
            peak_confirmation_reports=cycle.peak_tracker.decline_reports if cycle.peak_tracker else None,
            peak_confirmation_extra_drop=cycle.peak_tracker.confirmation_extra_drop if cycle.peak_tracker else None,
            cooling_outdoor_groups=self._cooling_outdoor_groups(cycle, weather), cooling_weather=weather,
            target_peak_temperature=cycle.target_peak_temperature if cycle.sunrise_saving else None,
            sunrise_saving=cycle.sunrise_saving,
            heating_learning_checks=cycle.heating_learning_checks(),
            heating_hold=self._hold_record(cycle, reason),
        ))

    def take_results(self) -> list[CurveResult]:
        results, self.pending = self.pending, []
        return results

    def take_below_target_cooling(self) -> list[tuple[str, dict]]:
        results, self._pending_below_target_cooling = self._pending_below_target_cooling, []
        return results

    def _drain_cooling_tail(self) -> None:
        tail = self._cooling_tail
        self.pending.extend(tail.take_results())
        self._pending_below_target_cooling.extend(tail.take_below_target_cooling())
        if tail.cycle is None and tail._below_target_cooling is None:
            self._cooling_tail = None

    def _finish_late_hold(self, now: float, reason: str) -> None:
        cycle = self.cycle
        if cycle is not None and cycle.heating_saved and cycle.peak_at is None:
            self._finish_cooling(now, reason, include_unconfirmed=True)
            self.cycle = None

    def close_incomplete(self, now: float, reason: str) -> None:
        """Keep a restart boundary out of learned standards while retaining raw bins."""
        self._finish_below_target_cooling(now, reason)
        if self._cooling_tail is not None:
            self._cooling_tail.close_incomplete(now, reason)
            self._drain_cooling_tail()
        if self.cycle is None:
            return
        self.cycle.invalid_reason = reason
        if not self.cycle.heating_saved:
            self._finish_heating(now, reason)
        elif self.cycle.peak_at is None:
            self._finish_late_hold(now, reason)
        if self.cycle is not None and self.cycle.peak_at is not None:
            self._finish_cooling(now, reason)
        self.cycle = None

    @staticmethod
    def _skip_missed_ticks(cycle: CurveCycle, now: float, temperature: float | None) -> None:
        """Skip bucket ticks elapsed during a restart gap without fabricating deltas."""
        skipped_heating = False
        while cycle.next_tick <= now and (cycle.peak_at is None or cycle.next_tick <= cycle.peak_at):
            cycle.last_tick = cycle.next_tick
            cycle.next_tick += BUCKET_SECONDS
            skipped_heating = True
        if skipped_heating and temperature is not None:
            cycle.last_temperature = temperature
        skipped_cooling = False
        if cycle.peak_at is not None and cycle.cooling_next_tick is not None:
            while cycle.cooling_next_tick <= now:
                cycle.cooling_last_tick = cycle.cooling_next_tick
                cycle.cooling_next_tick += BUCKET_SECONDS
                skipped_cooling = True
            if skipped_cooling and temperature is not None:
                cycle.cooling_last_temperature = temperature

    @staticmethod
    def _dump_cycle(cycle: CurveCycle) -> dict:
        return {
            "id": cycle.id, "started_at": cycle.started_at, "start_reason": cycle.start_reason,
            "mode": cycle.mode, "curve_type": cycle.curve_type,
            "baseline": cycle.baseline, "last_temperature": cycle.last_temperature,
            "last_tick": cycle.last_tick, "next_tick": cycle.next_tick,
            "off_at": cycle.off_at, "off_temperature": cycle.off_temperature,
            "off_reason": cycle.off_reason, "peak_at": cycle.peak_at,
            "peak_temperature": cycle.peak_temperature,
            "candidate_peak_at": cycle.candidate_peak_at,
            "candidate_peak_temperature": cycle.candidate_peak_temperature,
            "cooling_baseline": cycle.cooling_baseline,
            "cooling_last_temperature": cycle.cooling_last_temperature,
            "cooling_last_tick": cycle.cooling_last_tick,
            "cooling_next_tick": cycle.cooling_next_tick,
            "target_peak_temperature": cycle.target_peak_temperature,
            "cooling_previous_report_temperature": cycle.cooling_previous_report_temperature,
            "cooling_previous_report_at": cycle.cooling_previous_report_at,
            "cooling_first_rise_temperature": cycle.cooling_first_rise_temperature,
            "invalid_reason": cycle.invalid_reason,
            "heating_buckets": {str(k): v for k, v in cycle.heating_buckets.items()},
            "cooling_buckets": {str(k): v for k, v in cycle.cooling_buckets.items()},
            "heating_saved": cycle.heating_saved, "preset": cycle.preset,
            "on_history": cycle.on_history.dump(),
            "off_reports": [[at, val] for at, val in cycle.off_reports],
            "slope_at_off": cycle.slope_at_off, "off_context": cycle.off_context,
            "peak_tracker": cycle.peak_tracker.dump() if cycle.peak_tracker is not None else None,
            "sunrise_peak_excess": cycle.sunrise_peak_excess,
            "outdoor_temperature": cycle.outdoor_temperature,
            "heating_outdoor_reports": [[at, val, exp] for at, val, exp in cycle.heating_outdoor_reports],
            "outdoor_mean": cycle.outdoor_mean, "outdoor_end": cycle.outdoor_end,
            "cooling_outdoor_reports": [[at, val, exp] for at, val, exp in cycle.cooling_outdoor_reports],
            "sunrise_saving": cycle.sunrise_saving, "sunrise_prediction": cycle.sunrise_prediction,
            "hold_settings": cycle.hold_settings,
            "start_request": cycle.start_request,
            # Retain the ON history across restarts. Related: curve_types.py, runtime.py.
            "start_trace": cycle.start_trace,
            "hold_crossing": list(cycle.hold_crossing) if cycle.hold_crossing is not None else None,
            "below_target_started": cycle.below_target_started,
            "hold_maximum": list(cycle.hold_maximum) if cycle.hold_maximum is not None else None,
            "hold_exclusion": cycle.hold_exclusion,
            "off_setpoint": cycle.off_setpoint, "off_stop_tolerance": cycle.off_stop_tolerance,
            "minimum_heating_seconds": cycle.minimum_heating_seconds,
        }

    @staticmethod
    def _restore_cycle(data: dict) -> CurveCycle:
        if not isinstance(data, dict):
            raise ValueError("Invalid CurveCycle payload")
        def req_num(key: str) -> float:
            val = data.get(key)
            if type(val) not in (int, float) or not isfinite(val):
                raise ValueError(f"Invalid CurveCycle {key}")
            return float(val)
        def opt_num(key: str) -> float | None:
            val = data.get(key)
            if val is None:
                return None
            if type(val) not in (int, float) or not isfinite(val):
                raise ValueError(f"Invalid CurveCycle {key}")
            return float(val)
        def buckets(key: str) -> dict[int, float]:
            raw = data.get(key, {})
            if not isinstance(raw, dict):
                raise ValueError(f"Invalid CurveCycle {key}")
            out = {}
            for k, v in raw.items():
                idx = int(k)
                if idx < 0 or type(v) not in (int, float) or not isfinite(v):
                    raise ValueError(f"Invalid bucket in {key}")
                out[idx] = float(v)
            return out
        def outdoor_reports(key: str) -> list[tuple[float, float | None, float]]:
            raw = data.get(key, [])
            if not isinstance(raw, list):
                raise ValueError(f"Invalid {key}")
            out = []
            for row in raw:
                if (not isinstance(row, (list, tuple)) or len(row) != 3
                        or type(row[0]) not in (int, float) or not isfinite(row[0])
                        or (row[1] is not None and (type(row[1]) not in (int, float) or not isfinite(row[1])))
                        or type(row[2]) not in (int, float) or not isfinite(row[2])):
                    raise ValueError(f"Invalid outdoor report in {key}")
                out.append((float(row[0]), float(row[1]) if row[1] is not None else None, float(row[2])))
            return out
        for key in ("id", "start_reason", "mode", "curve_type", "off_reason", "preset"):
            if not isinstance(data.get(key), str) or not data[key]:
                raise ValueError(f"Invalid CurveCycle {key}")
        if data["curve_type"] not in CURVE_TYPES:
            raise ValueError("Unknown curve_type")
        if type(data.get("heating_saved", False)) is not bool or type(data.get("sunrise_saving", False)) is not bool:
            raise ValueError("Invalid CurveCycle flags")
        raw_off = data.get("off_reports", [])
        if not isinstance(raw_off, list):
            raise ValueError("Invalid off_reports")
        off_reports = []
        for row in raw_off:
            if (not isinstance(row, (list, tuple)) or len(row) != 2
                    or any(type(v) not in (int, float) or not isfinite(v) for v in row)):
                raise ValueError("Invalid off_reports entry")
            off_reports.append((float(row[0]), float(row[1])))
        hold_crossing = data.get("hold_crossing")
        if hold_crossing is not None:
            if (not isinstance(hold_crossing, (list, tuple)) or len(hold_crossing) != 3
                    or type(hold_crossing[0]) not in (int, float) or not isfinite(hold_crossing[0])
                    or (hold_crossing[1] is not None
                        and (type(hold_crossing[1]) not in (int, float) or not isfinite(hold_crossing[1])))
                    or type(hold_crossing[2]) not in (int, float) or not isfinite(hold_crossing[2])):
                raise ValueError("Invalid hold_crossing")
            hold_crossing = (
                float(hold_crossing[0]),
                float(hold_crossing[1]) if hold_crossing[1] is not None else None,
                float(hold_crossing[2]),
            )
        hold_maximum = data.get("hold_maximum")
        if hold_maximum is not None:
            if (not isinstance(hold_maximum, (list, tuple)) or len(hold_maximum) != 2
                    or any(type(v) not in (int, float) or not isfinite(v) for v in hold_maximum)):
                raise ValueError("Invalid hold_maximum")
            hold_maximum = (float(hold_maximum[0]), float(hold_maximum[1]))
        peak_raw = data.get("peak_tracker")
        return CurveCycle(
            id=data["id"], started_at=req_num("started_at"), start_reason=data["start_reason"],
            mode=data["mode"], curve_type=data["curve_type"],
            baseline=req_num("baseline"), last_temperature=req_num("last_temperature"),
            last_tick=req_num("last_tick"), next_tick=req_num("next_tick"),
            off_at=opt_num("off_at"), off_temperature=opt_num("off_temperature"),
            off_reason=data["off_reason"], peak_at=opt_num("peak_at"),
            peak_temperature=opt_num("peak_temperature"),
            candidate_peak_at=opt_num("candidate_peak_at"),
            candidate_peak_temperature=opt_num("candidate_peak_temperature"),
            cooling_baseline=opt_num("cooling_baseline"),
            cooling_last_temperature=opt_num("cooling_last_temperature"),
            cooling_last_tick=opt_num("cooling_last_tick"),
            cooling_next_tick=opt_num("cooling_next_tick"),
            target_peak_temperature=opt_num("target_peak_temperature"),
            cooling_previous_report_temperature=opt_num("cooling_previous_report_temperature"),
            cooling_previous_report_at=opt_num("cooling_previous_report_at"),
            cooling_first_rise_temperature=opt_num("cooling_first_rise_temperature"),
            invalid_reason=data.get("invalid_reason") if isinstance(data.get("invalid_reason"), str) else None,
            heating_buckets=buckets("heating_buckets"), cooling_buckets=buckets("cooling_buckets"),
            heating_saved=data.get("heating_saved", False), preset=data["preset"],
            on_history=TemperatureHistory.restore(data.get("on_history", [])),
            off_reports=off_reports, slope_at_off=opt_num("slope_at_off"),
            off_context=data.get("off_context") if isinstance(data.get("off_context"), dict) else None,
            peak_tracker=PeakTracker.restore(peak_raw) if peak_raw is not None else None,
            sunrise_peak_excess=(data.get("sunrise_peak_excess")
                                 if isinstance(data.get("sunrise_peak_excess"), dict) else None),
            outdoor_temperature=opt_num("outdoor_temperature"),
            heating_outdoor_reports=outdoor_reports("heating_outdoor_reports"),
            outdoor_mean=opt_num("outdoor_mean"), outdoor_end=opt_num("outdoor_end"),
            cooling_outdoor_reports=outdoor_reports("cooling_outdoor_reports"),
            sunrise_saving=data.get("sunrise_saving", False),
            sunrise_prediction=(data.get("sunrise_prediction")
                                if isinstance(data.get("sunrise_prediction"), dict) else None),
            hold_settings=data.get("hold_settings") if isinstance(data.get("hold_settings"), dict) else None,
            start_request=data.get("start_request") if isinstance(data.get("start_request"), dict) else None,
            start_trace=data.get("start_trace") if isinstance(data.get("start_trace"), dict) else None,
            hold_crossing=hold_crossing,
            below_target_started=bool(data.get("below_target_started", False)),
            hold_maximum=hold_maximum,
            hold_exclusion=data.get("hold_exclusion") if isinstance(data.get("hold_exclusion"), str) else None,
            off_setpoint=opt_num("off_setpoint"), off_stop_tolerance=opt_num("off_stop_tolerance"),
            minimum_heating_seconds=opt_num("minimum_heating_seconds"),
        )

    def _last_sample_timestamp(self) -> float | None:
        cycle = self.cycle
        if cycle is None:
            return None
        candidates = [cycle.started_at, cycle.last_tick]
        if cycle.off_at is not None:
            candidates.append(cycle.off_at)
        if cycle.peak_at is not None:
            candidates.append(cycle.peak_at)
        if cycle.cooling_last_tick is not None:
            candidates.append(cycle.cooling_last_tick)
        if cycle.cooling_previous_report_at is not None:
            candidates.append(cycle.cooling_previous_report_at)
        if cycle.off_reports:
            candidates.append(cycle.off_reports[-1][0])
        if cycle.on_history.samples:
            candidates.append(cycle.on_history.samples[-1].timestamp)
        return max(candidates)

    def dump_state(self, saved_at: float) -> dict | None:
        """Serialize any active cycle or cooling observation; related: curve_storage.py, runtime.py."""
        if (self.cycle is None and self._below_target_cooling is None
                and self._cooling_tail is None):
            return None
        tail = None
        if self._cooling_tail is not None and (
            self._cooling_tail.cycle is not None or self._cooling_tail._below_target_cooling is not None
        ):
            tail = {
                "cycle": self._dump_cycle(self._cooling_tail.cycle) if self._cooling_tail.cycle is not None else None,
                "below_target_cooling": (self._cooling_tail._below_target_cooling.dump()
                                         if self._cooling_tail._below_target_cooling is not None else None),
                "last_off_at": self._cooling_tail.last_off_at,
                "preset": self._cooling_tail.preset,
            }
        return {
            "version": 1, "saved_at": saved_at,
            "last_sample_at": self._last_sample_timestamp(),
            "heater": self.heater, "temperature": self.temperature,
            "last_off_at": self.last_off_at, "preset": self.preset,
            "cycle": self._dump_cycle(self.cycle) if self.cycle is not None else None,
            "below_target_cooling": (self._below_target_cooling.dump()
                                     if self._below_target_cooling is not None else None),
            "cooling_tail": tail,
        }

    def restore_state(
        self, payload: dict, *, now: float, heater: bool | None, temperature: float | None,
        max_gap: float, saved_curve_types: set[str] | frozenset[str] = frozenset(),
    ) -> str:
        """Continue a trustworthy in-progress cycle or close it as incomplete without fabricating samples."""
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return "skipped"
        saved_at = payload.get("saved_at")
        if type(saved_at) not in (int, float) or not isfinite(saved_at):
            return "skipped"
        cycle_raw = payload.get("cycle")
        below_raw = payload.get("below_target_cooling")
        tail_raw = payload.get("cooling_tail")
        if cycle_raw is None and below_raw is None and tail_raw is None:
            return "skipped"

        valid_temp = (temperature if temperature is not None and isfinite(temperature)
                      and -10 <= temperature <= 50 else None)
        gap = now - float(saved_at)
        clock_invalid = gap < -MAX_CLOCK_SKEW_SECONDS
        last_sample_at = payload.get("last_sample_at")
        sample_gap = (now - float(last_sample_at)
                      if type(last_sample_at) in (int, float) and isfinite(last_sample_at) else gap)
        too_long = clock_invalid or gap > max_gap or sample_gap > max_gap

        try:
            cycle = self._restore_cycle(cycle_raw) if cycle_raw is not None else None
            below = BelowTargetCooling.restore(below_raw) if below_raw is not None else None
            tail_cycle = None
            tail_below = None
            if isinstance(tail_raw, dict):
                if tail_raw.get("cycle") is not None:
                    tail_cycle = self._restore_cycle(tail_raw["cycle"])
                if tail_raw.get("below_target_cooling") is not None:
                    tail_below = BelowTargetCooling.restore(tail_raw["below_target_cooling"])
        except (ValueError, TypeError, KeyError):
            return "skipped"

        if cycle is not None:
            # Never re-save a segment that already exists in SQLite; related: curve_storage.py.
            if cycle.curve_type in saved_curve_types:
                cycle.heating_saved = True
            if "COOLING" in saved_curve_types:
                cycle = None
            elif cycle.heating_saved and cycle.peak_at is None and cycle.hold_settings is None:
                cycle = None

        if cycle is None and below is None and tail_cycle is None and tail_below is None:
            return "skipped"

        # Check cycle-specific phase and horizon expectations.
        mismatch_reason: str | None = None
        if too_long:
            mismatch_reason = "RESTART_GAP"
        elif cycle is not None:
            sunrise_end = bool((cycle.sunrise_peak_excess or {}).get("ends_observation"))
            if cycle.off_at is None:
                if heater is not True:
                    mismatch_reason = "RESTART_HEATER_MISMATCH"
                elif now >= cycle.started_at + self.max_peak_wait_seconds:
                    mismatch_reason = "RESTART_GAP"
            else:
                if heater is not False:
                    mismatch_reason = "RESTART_HEATER_MISMATCH"
                elif cycle.peak_at is None and not sunrise_end and now >= cycle.off_at + self.max_peak_wait_seconds:
                    mismatch_reason = "RESTART_GAP"
                elif cycle.peak_at is not None and cycle.hold_settings is None and now >= cycle.peak_at + MAX_COOLING_SECONDS:
                    mismatch_reason = "RESTART_GAP"
        elif (below is not None or tail_cycle is not None or tail_below is not None) and heater is not False:
            mismatch_reason = "RESTART_HEATER_MISMATCH"

        self.cycle = cycle
        self._below_target_cooling = below
        if tail_cycle is not None or tail_below is not None:
            tail = CurveTracker(self.max_peak_wait_seconds, minimum_heating_seconds=self.minimum_heating_seconds)
            tail.heater = False
            tail.temperature = valid_temp
            tail.cycle = tail_cycle
            tail._below_target_cooling = tail_below
            tail.last_off_at = tail_raw.get("last_off_at") if isinstance(tail_raw, dict) else None
            if isinstance(tail_raw, dict) and isinstance(tail_raw.get("preset"), str):
                tail.preset = tail_raw["preset"]
            self._cooling_tail = tail

        if mismatch_reason is not None:
            self.close_incomplete(now, mismatch_reason)
            self.heater = heater
            self.temperature = valid_temp
            return "closed_incomplete"

        self.heater = heater
        self.temperature = valid_temp
        last_off = payload.get("last_off_at")
        if heater is False and type(last_off) in (int, float) and isfinite(last_off) and last_off <= now:
            self.last_off_at = float(last_off)
        if cycle is not None:
            self._skip_missed_ticks(cycle, now, valid_temp)
        if self._cooling_tail is not None and self._cooling_tail.cycle is not None:
            self._skip_missed_ticks(self._cooling_tail.cycle, now, valid_temp)
        self._skip_until_report = valid_temp is None
        return "resumed"
