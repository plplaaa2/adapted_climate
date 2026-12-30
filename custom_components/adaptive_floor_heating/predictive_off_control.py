"""Predictive OFF control; related: runtime.py, peak_prediction.py, controller.py, storage.py."""

from __future__ import annotations

import logging
from math import isfinite
import time

from .controller import Decision
from .departure_cooling import last_run
from .curve_learning import MIN_RUNTIME_SAMPLES, CurveCycle, CurveStandards
from .peak_prediction import forecast_with_sunrise, heating_outdoor_bucket
from .extension_history import copy_evidence

_LOGGER = logging.getLogger(f"{__package__}.runtime")


class PredictiveOffControl:
    """Implement OFF planning against the owning runtime state; related: runtime.py."""

    # Use the same precision for extension and cutoff decisions. Related: runtime.py, test_runtime.py.
    @staticmethod
    def _plan_seconds_left(deadline: float, now: float) -> float:
        return round(deadline - now, 2)

    # Reconcile each fresh measured ON rise with the common curve; related: peak_prediction.py, storage.py.
    def _common_curve_evidence(self, cycle, *, evidence=None):
        # Explain exclusion gates while keeping the measured-curve contract. Related: extension_history.py, runtime.py.
        def reject(reason):
            if evidence is not None:
                evidence["reason"] = reason
            return None
        if (cycle.baseline is None or cycle.invalid_reason or cycle.off_at is not None
                or self.temperature_last_reported is None):
            return reject("BASELINE_UNAVAILABLE" if cycle.baseline is None else
                          "INVALID_CYCLE" if cycle.invalid_reason else
                          "OFF_PHASE" if cycle.off_at is not None else "REPORT_UNAVAILABLE")
        report = self.temperature_last_reported.timestamp()
        wall = time.time()
        buckets = cycle.heating_buckets
        n = len(buckets)
        if evidence is not None:
            evidence.update(report_at=report, intervals=n)
        if n < 2:
            return reject("TOO_FEW_INTERVALS")
        if not 0 <= round(wall - report, 3) < 300:
            return reject("STALE_REPORT")
        if report <= cycle.started_at + (n - 1) * 300:
            return reject("REPORT_BEFORE_INTERVAL")
        if not 0 <= wall - (cycle.started_at + n * 300) <= 300:
            return reject("STALE_INTERVAL")
        if any(i not in buckets for i in range(n)):
            return reject("MISSING_INTERVAL")
        means = {p["index"]: p for p in getattr(self.curve_store, "common_on_curve", ())
                 if type(p.get("samples")) is int and p["samples"] >= 3
                 and type(p.get("observed_mean")) in (int, float) and isfinite(p["observed_mean"])}
        if n - 1 not in means or n - 2 not in means:
            return reject("TOO_FEW_COMMON_SAMPLES")
        actual = sum(buckets[i] for i in range(n))
        previous = sum(buckets[i] for i in range(n - 1))
        current = actual
        point = means[n - 1]
        result = {
            "report": report,
            "bucket": n,
            "expected_rise": point["observed_mean"],
            "actual_rise": actual,
            "correction": max(-5.0, min(5.0, actual - point["observed_mean"])),
            "samples": point["samples"],
            "gap": point["observed_mean"] - actual,
            "previous_gap": means[n - 2]["observed_mean"] - previous,
            "current": current,
            "previous": previous,
        }
        if evidence is not None:
            evidence.update(reason="ELIGIBLE", **result)
        return result

    # Compare two completed ON intervals with measured means, excluding legacy seeds.
    # Related: curve_tracker.py, curve_storage.py, runtime.py.
    def _common_lag(self, cycle, temperature, *, evidence=None):
        details = evidence
        if temperature >= self.controller.target or self._maximum_on_deadline is None:
            if evidence is not None:
                evidence["lag_reason"] = "AT_TARGET" if temperature >= self.controller.target else "MAX_RUNTIME_UNAVAILABLE"
            return None
        evidence = self._common_curve_evidence(cycle)
        if evidence is None:
            if details is not None:
                details["lag_reason"] = "COMMON_EVIDENCE_UNAVAILABLE"
            return None
        if details is not None:
            details.update(evidence)
            details["lag_reason"] = ("NONFINITE_GAP" if not all(isfinite(v) for v in
                (evidence["gap"], evidence["previous"], evidence["previous_gap"])) else
                "GAP_TOO_SMALL" if min(evidence["previous_gap"], evidence["gap"]) < .2 - 1e-8 else
                "RISE_RECOVERING" if evidence["current"] > evidence["previous"] else
                "TEMPERATURE_NOT_ALIGNED" if temperature > cycle.baseline + evidence["current"] + 1e-6 else "ELIGIBLE")
        if (all(isfinite(v) for v in (evidence["gap"], evidence["previous"], evidence["previous_gap"]))
                and min(evidence["previous_gap"], evidence["gap"]) >= .2 - 1e-8
                and evidence["current"] <= evidence["previous"]
                and temperature <= cycle.baseline + evidence["current"] + 1e-6):
            return evidence["report"], evidence["bucket"], round(evidence["gap"], 3)
        return None

    # Apply the common duration curve and independent corrections; related: peak_prediction.py, runtime.py.
    def _hybrid_peak(self, now: float, *, evidence=None) -> tuple[dict | None, int]:
        """Estimate the hybrid peak from completed observations."""
        cycle = self.curve_tracker.cycle
        if self.curve_store is None or cycle is None or cycle.invalid_reason not in (None, "AWAY_CYCLE"):
            return None, 0
        wall_now = time.time()
        try:
            # Prefer regular observations before consulting sunrise peaks. Related: curve_storage.py.
            sunrise = getattr(self.curve_store, "sunrise_runtime_model", None)
            result = forecast_with_sunrise(
                self.curve_store.model.peak_samples, getattr(sunrise, "peak_samples", ()),
                temperature=self.controller.temperature,
                start=cycle.baseline,
                minutes=max(0, (wall_now - cycle.started_at) / 60),
                outdoor=self._optional_temperature(self.outdoor_sensor, now), now=wall_now,
                calibration=self._hybrid_calibration, evidence=evidence,
            )
            return result, result["nearby_samples"] if result else 0
        except Exception as err:
            _LOGGER.warning("Residual forecast unavailable (%s); retaining the base OFF decision", type(err).__name__)
            return None, 0

    # Evaluate the committed plan without modifying its deadline or learning floors.
    # Related: departure_cooling.py, runtime.py, curve_storage.py.
    def _morning_cutoff(self, now, cycle, plan, forecast, temperature):
        # Record how far the existing review progressed. Related: runtime.py, storage.py.
        self._saving_review_reason = "ineligible"
        morning = self.morning_plan
        # Allow a measured shorter run even if the upper target has no reservation.
        # Related: departure_cooling.py, runtime.py.
        review = morning.get("review")
        elapsed = (now - self.actuator.changed_at) / 60
        standalone = (not plan and review and elapsed >= review["minutes"]
                      and not self.sunrise_control_active and self._runtime_off_planned_at is None)
        # Never bypass the daylight cap or apply a disabled policy. Related: runtime.py.
        if (not self.automatic_saving or self.sunrise_control_active
                or morning.get("status") != "ready" or not (plan or standalone) or not forecast
                or self.controller.mode != "auto" or self.controller.faults or self.controller.sensor_fault
                or self.actuator.observed is not True or cycle.off_at is not None
                or (self.observation.temperature_slope or 0) < 0
                or self._climate_target_timer is not None or self._recovery_overrides
                or self.preset != "home"
                or cycle.invalid_reason or cycle.preset != "home" or cycle.hold_exclusion
                or self.actuator.busy or self.actuator.pending is not None or self._predictive_stop
                or self._sensor_misses.get(self.sensor) or self._learning_outage_deadline is not None
                or (not standalone and (self._runtime_off_started_at != self.actuator.changed_at
                    or self._runtime_off_planned_at is None
                    or self._plan_seconds_left(self._runtime_off_planned_at, now) < -2
                    or plan.get("off_learning_source") != "global"))):
            return None
        limits = (plan or {}).get("runtime_shutdown_limits") or {}
        sunrise = self.sunrise_control_active
        if not standalone and limits.get("prediction_source") != ("sunrise_runtime" if sunrise else "regular_runtime"):
            return None
        self._saving_review_reason = "minimum_runtime"
        if elapsed < max(limits.get("applied_minimum") or 0, self.controller.settings.minimum_on_time / 60):
            return None
        self._saving_review_reason = "insufficient_runtime_evidence"
        model = self.curve_store.sunrise_runtime_model if sunrise else self.curve_store.model
        outdoor = self._optional_temperature(self.outdoor_sensor, now)
        if self.outdoor_sensor and (outdoor is None or self._sensor_misses.get(self.outdoor_sensor)):
            return None
        points = model._runtime_curve(outdoor)
        if not points or not model.runtime_samples or elapsed < min(r[0] for r in model.runtime_samples):
            return None

        def peak_at(minutes):
            if minutes <= points[-1][0]:
                return model.predicted_peak(cycle.baseline, minutes, outdoor, points=points)
            return None

        floor = self.controller.target - self.controller.start_tolerance()
        self._saving_review_reason = "no_supported_hold"
        # Include the actual elapsed time when a scheduled callback arrives slightly late.
        # Related: departure_cooling.py, runtime.py.
        result = last_run(getattr(self.curve_store, "morning_holds", ()),
                          elapsed=elapsed, planned=elapsed if standalone else max(elapsed, plan["planned_minutes"]),
                          remaining=(morning["deadline"] - time.time()) / 60,
                          temperature=temperature, start=cycle.baseline, outdoor=outdoor,
                          floor=floor, peak=forecast["predicted_peak"], peak_at=peak_at, sunrise=sunrise)
        if result:
            morning.update(candidates=result["candidates"], floor=floor)
            self._saving_review_reason = "cutoff_not_confirmed"
            # A current hold can size an extension before it is safe to stop.
            # Related: departure_cooling.py, runtime.py, frontend/panel.js.
            current = result["candidates"][0]
            if morning.get("kind") == "workday" and current["minutes"] == elapsed:
                morning["extension_target"] = min(self.controller.stop_target("auto"),
                                                  max(self.controller.target, current["required_peak"]))
            if result["stop_now"]:
                required = max(self.controller.target, result["candidates"][0]["required_peak"])
                if required <= self.controller.stop_target("auto") and min(forecast["predicted_peak"],
                        result["candidates"][0]["predicted_peak"]) >= required:
                    return required
        return None

    # Invert only the incremental rise of the measured global curve at a scheduled stop.
    # Related: curve_learning.py, peak_prediction.py, storage.py, frontend/panel.js.
    def _dynamic_extension(self, plan, model, forecast, common, deficit, now, *, evidence=None):
        # Explain the existing guards without feeding diagnostics back into the calculation.
        # Related: extension_history.py, runtime.py, storage.py.
        def finish(reason, minutes=0.0):
            if evidence is not None:
                evidence.update(dynamic_reason=reason, candidate_minutes=minutes)
            return minutes

        if not forecast:
            return finish("FORECAST_UNAVAILABLE")
        if not deficit:
            return finish("NO_DEFICIT")
        if not common:
            return finish("COMMON_EVIDENCE_UNAVAILABLE")
        if forecast.get("outdoor_status") != "untrained":
            return finish("OUTDOOR_NOT_UNTRAINED")
        if forecast.get("nearby_samples", 0) < MIN_RUNTIME_SAMPLES:
            return finish("TOO_FEW_PEAK_SAMPLES")
        if forecast.get("duration_extrapolated", True):
            return finish("DURATION_EXTRAPOLATED")
        if plan.get("off_learning_source") != "global":
            return finish("NON_GLOBAL_PLAN")
        if (plan.get("runtime_shutdown_limits") or {}).get("mode", "regular") != "regular":
            return finish("NON_REGULAR_MODE")
        if self._maximum_on_deadline is None:
            return finish("MAX_RUNTIME_UNAVAILABLE")
        if common["report"] <= max(plan.get("dynamic_report", 0), plan.get("common_report", 0)):
            return finish("NO_NEW_REPORT")
        if common["bucket"] <= max(plan.get("dynamic_bucket", 0), plan.get("common_bucket", 0)):
            return finish("NO_NEW_INTERVAL")
        elapsed = (now - self.actuator.changed_at) / 60
        nearby = {row[3] for row in model.runtime_samples if row[3] is not None
                  and abs(row[0] - elapsed) <= max(10, elapsed * .35)}
        if evidence is not None:
            evidence["runtime_samples"] = len(nearby)
        if len(nearby) < MIN_RUNTIME_SAMPLES:
            return finish("TOO_FEW_RUNTIME_SAMPLES")
        points = model._runtime_curve(None)
        measured = [(t, rise) for t, rise in points if rise > 0]
        if len(measured) < 2 or not measured[0][0] <= elapsed < measured[-1][0]:
            return finish("RUNTIME_OUTSIDE_CURVE")
        rise = model.predicted_peak(0, elapsed, points=measured)
        if evidence is not None:
            evidence.update(curve_rise=rise, required_rise=rise + deficit if rise is not None else None)
        if rise is None or rise + deficit > measured[-1][1]:
            return finish("TARGET_OUTSIDE_CURVE")
        required = model.required_heating_minutes(0, rise + deficit, points=measured)
        if required is None:
            return finish("INVERSE_UNAVAILABLE")
        if evidence is not None:
            evidence.update(curve_rise=rise, required_rise=rise + deficit, required_minutes=required,
                            inverse_extension_minutes=max(0.0, required - plan["planned_minutes"]),
                            step_limit_minutes=5.0, duration_remaining_minutes=720 - plan["planned_minutes"],
                            maximum_extension_minutes=(self._maximum_on_deadline - self._runtime_off_planned_at) / 60)
            points_used = []
            for (left, before), (right, after) in zip(measured, measured[1:]):
                if (left <= elapsed <= right or before <= rise + deficit <= after) and after > before:
                    for point in ([left, before], [right, after]):
                        if point not in points_used and len(points_used) < 4:
                            points_used.append(point)
            evidence["curve_points"] = points_used
        minutes = max(0.0, min(5.0, required - plan["planned_minutes"], 720 - plan["planned_minutes"],
                               (self._maximum_on_deadline - self._runtime_off_planned_at) / 60))
        return finish("ELIGIBLE" if minutes else "NO_ADDITIONAL_TIME", minutes)

    def _apply_curve_prediction(self, decision: Decision, now: float) -> Decision | None:
        """Use learned heater-runtime response for OFF; related: curve_learning.py."""
        self._extension_review_context = None
        if self.curve_store is None or self._curve_storage_failed:
            return None
        model = self.curve_store.model
        temperature = self.controller.temperature
        if temperature is None or decision.state in ("FAULT", "OFF", "STARTUP", "STARTUP_HOLD"):
            return decision
        target = self.controller.stop_target("auto")
        cycle = self.curve_tracker.cycle
        if cycle is not None and cycle.invalid_reason == "EXTERNAL_OVERRIDE":
            return None
        if self.actuator.observed is False:
            learned_wait = self._wait_after_off(now, "curve")
            # Keep an OFF-edge forecast authoritative through the minimum-OFF
            # boundary: a low immediate reading must not restart floor heating
            # before its delayed residual heat has been observed.
            if learned_wait is not None and decision.state in ("IDLE", "WAIT_MIN_OFF", "HEATING"):
                return learned_wait
            if decision.state == "HEATING":
                if (cycle is not None and cycle.off_at is not None and cycle.peak_at is None
                        and not model.memory[cycle.curve_type].responses
                        and not model.off_profiles[cycle.curve_type]
                        # A measured release also binds the legacy average fallback.
                        # Related: _wait_after_off, runtime.py and test_runtime.py.
                        and not self._measured_off_cooling(cycle.off_temperature, temperature)):
                    rise = model.residual_rise(cycle.curve_type)
                    delay = model.peak_delay_minutes(cycle.curve_type)
                    if rise is not None and delay is not None and cycle.off_temperature is not None:
                        until_peak = cycle.off_at + delay * 60 - time.time()
                        if until_peak > 0 and cycle.off_temperature + rise >= target:
                            self._note_residual_wait("curve_average", "WAITING", now,
                                cycle.off_temperature + rise, now + until_peak, cycle.off_temperature)
                            return Decision(False, "PREDICTIVE_WAIT", now + until_peak)
            return self._predictive_start(decision, now)
        if decision.state != "HEATING" or self.actuator.observed is not True:
            return decision
        # Publish forecasts during minimum ON without allowing an early stop; related: diagnostics.py, panel.js.
        minimum_on = now - self.actuator.changed_at < self.controller.settings.minimum_on_time
        if cycle is None or cycle.baseline is None:
            if (self._runtime_off_planned_at is not None and self.runtime_off_plan is not None
                    and self._runtime_off_started_at == self.actuator.changed_at):
                self.heating_prediction_info = dict(self.runtime_off_plan)
                if self._plan_seconds_left(self._runtime_off_planned_at, now) > 0:
                    return Decision(True, "HEATING", self._runtime_off_planned_at)
                if minimum_on:
                    return Decision(True, "WAIT_MIN_ON", self.actuator.changed_at + self.controller.settings.minimum_on_time)
                return Decision(False, "PREDICTIVE_OFF")
            return None
        target = self._predictive_off_target()
        if cycle.invalid_reason not in (None, "AWAY_CYCLE"):
            return None
        # Keep the hybrid budget separate from fresh common-curve reviews.
        # Related: storage.py, runtime.py, frontend/panel.js.
        evidence = {}
        forecast, comparable = self._hybrid_peak(now, evidence=evidence)
        common_details = {}
        common_curve = self._common_curve_evidence(cycle, evidence=common_details)
        if forecast is not None and common_curve is not None:
            # Recompute from the raw forecast each pass so a later rise can undo the live correction.
            adjusted_peak = max(temperature, forecast["predicted_peak"] + common_curve["correction"])
            forecast = {
                **forecast,
                "predicted_peak": adjusted_peak,
                "common_curve_minutes": common_curve["bucket"] * 5,
                "common_curve_expected_rise": common_curve["expected_rise"],
                "common_curve_actual_rise": common_curve["actual_rise"],
                "common_curve_correction": adjusted_peak - forecast["predicted_peak"],
                "common_curve_samples": common_curve["samples"],
            }
        plan = self.runtime_off_plan
        deficit = max(0.0, target - forecast["predicted_peak"]) if forecast else None
        # Keep ordinary control intact when the additional forecast is unsupported.
        # Related: departure_cooling.py, runtime.py.
        morning_target = None
        # Never reuse a previous interval's estimate. Related: runtime.py, departure_cooling.py.
        self.morning_plan.pop("extension_target", None)
        workday = (self.automatic_saving and self.morning_plan.get("kind") == "workday"
                   and self.morning_plan.get("status") == "ready" and not self.sunrise_control_active)
        if (deficit or self.morning_plan.get("review") or workday) and not minimum_on:
            try:
                morning_target = self._morning_cutoff(now, cycle, plan, forecast, temperature)
            except Exception as err:
                self._saving_review_reason = "review_error"
                _LOGGER.warning("Morning OFF unavailable (%s)", type(err).__name__)
        # Keep the ordinary reservation target; only a validated morning target permits early OFF.
        # Related: runtime.py, departure_cooling.py.
        if morning_target is not None:
            deficit = 0.0
        # Use the reviewed workday goal only for extension sizing. An early stop still
        # needs last_run confirmation. Related: runtime.py, storage.py, frontend/panel.js.
        extension_target = self.morning_plan.get("extension_target") if workday else None
        if (workday and not minimum_on and extension_target is None and forecast and self.morning_plan.get("review")
                and self._saving_review_reason not in ("review_error", "ineligible")):
            extension_target = self.morning_plan["review"]["required_peak"]
        if extension_target is not None and morning_target is None:
            deficit = max(0.0, extension_target - forecast["predicted_peak"])
        extra = 0.0
        # Capture the review's inputs once; final command and persistence are handled by runtime.py.
        # Related: extension_history.py, storage.py, curve_storage.py.
        review = self._extension_review_context = {
            "status": "not_evaluated", "reason": "NO_RUNTIME_PLAN", "dynamic_reason": "NOT_REVIEWED",
            "path": "none", "target": extension_target if extension_target is not None else target,
            "predicted_peak": forecast.get("predicted_peak") if forecast else None, "deficit": deficit,
            "outdoor_status": forecast.get("outdoor_status") if forecast else None,
            "peak_samples": forecast.get("nearby_samples") if forecast else None,
            "previous_plan": plan.get("planned_minutes") if plan else None,
            "deadline_before": plan.get("planned_off_at") if plan else None,
            "candidate_minutes": 0.0, "granted_minutes": 0.0,
            "forecast": copy_evidence(forecast), "common": common_details,
        }
        if common_curve is not None:
            review.update(report_at=common_curve["report"], bucket=common_curve["bucket"],
                          common_actual_rise=common_curve["actual_rise"],
                          common_expected_rise=common_curve["expected_rise"], common_samples=common_curve["samples"])
        if plan:
            review["reason"] = "OUTSIDE_REVIEW_WINDOW"
        # Renew only at cutoff, once per new report and completed bucket. Never stack grants.
        # Related: storage.py, runtime.py, frontend/panel.js.
        lag = None
        # A saving reprice retains the consumed extension budget; related: runtime.py, storage.py.
        if (plan and self._runtime_off_planned_at is not None
                # Never stack ordinary grants on V19. Related: runtime.py.
                and not (cycle and getattr(self, "_v19_spent", None) == cycle.id)
                and self._runtime_off_started_at == self.actuator.changed_at
                and -2 <= self._plan_seconds_left(self._runtime_off_planned_at, now) <= 300
                and self._predictive_stop is None and self.actuator.pending is not False):
            # Bind each inverse grant to a fresh completed interval. No stacked extensions.
            # Related: curve_learning.py, storage.py, test_runtime.py.
            due = self._plan_seconds_left(self._runtime_off_planned_at, now) <= 0
            review.update(reason="NOT_DUE", dynamic_reason="NOT_DUE")
            if due:
                review.update(status="blocked", reason="MORNING_CUTOFF" if morning_target is not None else
                              "MINIMUM_ON" if minimum_on else "NOT_REVIEWED")
                review["dynamic_reason"] = review["reason"]
            dynamic = (self._dynamic_extension(plan, model, forecast, common_curve, deficit, now, evidence=review)
                       if due and morning_target is None and not minimum_on else 0.0)
            if due and morning_target is None and not minimum_on:
                review["reason"] = review["dynamic_reason"]
            if (due and morning_target is None and not dynamic and "dynamic_extension" not in plan
                    and (extension_target is None or deficit)):
                lag = self._common_lag(cycle, temperature, evidence=common_details)
            if lag and (lag[0] <= plan.get("common_report", 0) or lag[1] <= plan.get("common_bucket", 0)):
                lag = None
            remaining = self._extension_budget(plan, deficit)[1] if deficit else 0
            if dynamic or "dynamic_extension" in plan:
                remaining = dynamic
            elif lag:
                remaining = min(plan["planned_minutes"] * .2, 720 - plan["planned_minutes"],
                                (self._maximum_on_deadline - self._runtime_off_planned_at) / 60)
            # No grant may carry a workday reservation past departure. Related: runtime.py.
            if plan.get("sunrise_prior_extension"):
                sunrise_budget = self._extension_budget(plan, deficit)[1]
                review["sunrise_budget_remaining_minutes"] = sunrise_budget
                if sunrise_budget < remaining:
                    review["limit_reason"] = "SUNRISE_BUDGET"
                remaining = min(remaining, sunrise_budget)
            departure = (self.morning_plan["deadline"] if workday else
                         plan.get("workday_deadline") if self.automatic_saving else None)
            if departure is not None:
                until_departure = departure - time.time()
                departure_remaining = max(0.0, (until_departure - (self._runtime_off_planned_at - now)) / 60)
                review["departure_remaining_minutes"] = departure_remaining
                if departure_remaining < remaining:
                    review["limit_reason"] = "DEPARTURE_LIMIT"
                remaining = min(remaining, departure_remaining)
            check = round(time.time() + (self._next_sensor_check or now) - now)
            if remaining > 1e-8 and (dynamic or plan.get("extension_check") != check):
                extra = min(5.0, remaining)
                if workday:
                    plan["workday_deadline"] = departure
                if dynamic:
                    plan.update(dynamic_report=common_curve["report"], dynamic_bucket=common_curve["bucket"],
                                dynamic_extension=plan.get("dynamic_extension", 0) + extra)
                elif lag:
                    plan.update(common_report=lag[0], common_bucket=lag[1], common_gap=lag[2],
                                common_extension=plan.get("common_extension", 0) + extra)
                plan.setdefault("original_planned_minutes", plan["planned_minutes"])
                plan["extension_minutes"] = plan.get("extension_minutes", 0.0) + extra
                plan["extension_check"] = check
                plan["planned_minutes"] += extra
                self._runtime_off_planned_at += extra * 60
                plan["planned_off_at"] += extra * 60
                review.update(status="applied", path="dynamic" if dynamic else "common" if lag else "budget",
                              reason="DYNAMIC_EXTENSION" if dynamic else "COMMON_LAG_EXTENSION" if lag else "BUDGET_EXTENSION",
                              granted_minutes=extra)
            elif dynamic > 0 and remaining <= 1e-8:
                review["reason"] = review.get("limit_reason", "NO_REMAINING_TIME")
        runtime_decision = self._apply_runtime_off(decision, now, minimum_on, target, temperature, cycle, model)
        plan = self.runtime_off_plan

        # Keep the runtime cutoff authoritative; related: peak_prediction.py, storage.py and frontend/panel.js.
        planned_minutes = plan.get("planned_minutes") if plan else None
        at_cutoff = runtime_decision is not None and runtime_decision.state == "PREDICTIVE_OFF"
        control = self._reservation_control(plan, at_cutoff, deficit)
        if extension_target is not None:
            control["workday_target"] = extension_target
            control["normal_target"] = self.controller.stop_target("auto")
        control.update(comparable_cycles=evidence.get("comparable_cycles", comparable), forecast_available=forecast is not None)
        if extra:
            control["action"] = "extend_plan"
        self.hybrid_control_support = control
        # Let residual forecasts recover half of the shortfall extension; related: curve_learning.py and test_runtime.py.
        live = self.off_prediction or {}
        early_minimum = max(live.get("runtime_control_minimum") or 0, live.get("shortfall_minimum") or 0)
        reserved_limits = plan.get("runtime_shutdown_limits", {}) if plan else {}
        early_minimum = max(early_minimum, reserved_limits.get("applied_minimum") or 0)
        if reserved_limits.get("planned_by") == "shortfall":
            bracket = reserved_limits["long_term_bracket_minimum"]
            learned = reserved_limits["minimum"] if bracket is None else reserved_limits["average_floor"]
            base = max(reserved_limits["model_minutes"], reserved_limits["configured_minimum"],
                       learned or 0, bracket or 0)
            early_minimum = (base + plan.get("original_planned_minutes", planned_minutes)) / 2
            live_limits = live.get("runtime_shutdown_limits") or {}
            live_bracket = live_limits.get("long_term_bracket_minimum")
            live_learned = live_limits.get("minimum") if live_bracket is None else live_limits.get("average_floor")
            early_minimum = max(early_minimum, live_learned or 0, live_bracket or 0)
        # Publish the actual midpoint and minimum ON gate. Related: frontend/panel.js, storage.py.
        if plan:
            control["early_minimum_minutes"] = max(early_minimum, self.controller.settings.minimum_on_time / 60)
        if forecast is None:
            control["reason"] = evidence.get("reason") or "INSUFFICIENT_HYBRID_EVIDENCE"
        elif plan is None and morning_target is None:
            control["reason"] = "NO_RUNTIME_PLAN"
        elif extra:
            control["reason"] = "BELOW_TARGET"
        elif not at_cutoff and (minimum_on or (now - self.actuator.changed_at) / 60 < early_minimum):
            control["reason"] = "BELOW_MEASURED_RUNTIME"
        elif not at_cutoff and forecast["predicted_peak"] < target and morning_target is None:
            control["reason"] = "BELOW_TARGET"
        # Keep the scheduled stop and its budget, but publish the fresh corrected Hybrid peak.
        # Related: runtime.py, storage.py, frontend/panel.js.
        elif not at_cutoff or common_curve is not None:
            if not at_cutoff:
                control["action"] = "early_off"
            confidence, count = self._prediction_confidence("hybrid")
            self.off_prediction = {
                **(self.off_prediction or {}), "model": "curve", "off_model": "hybrid",
                "predicted_peak": forecast["predicted_peak"], "confidence": confidence,
                "comparison_count": count, "peak_forecast": forecast, "generated_at": time.time(),
                "runtime_extrapolated": False,
                "advance_minutes": (self._runtime_off_planned_at - now) / 60 if plan else 0,
            }
            self.off_prediction.pop("off_learning_source", None)
            self.off_prediction.pop("residual_preview", None)
            self.heating_prediction_info = {"model": "hybrid"}
            if not at_cutoff:
                runtime_decision = Decision(False, "PREDICTIVE_OFF")

        if (morning_target is not None and runtime_decision is not None
                and runtime_decision.state == "PREDICTIVE_OFF" and self.off_prediction is not None):
            self.off_prediction["decision_target"] = morning_target
            self.morning_plan.update(status="saving_off", decision_target=morning_target)

        if plan and deficit and control["extension_remaining"] <= 1e-8 and not extra:
            control["reason"] = ("MAXIMUM_RUNTIME_LIMIT" if control["extension_limit"] > control["extension_minutes"] + 1e-8
                                 else "EXTENSION_LIMIT")
        if self.off_prediction is not None:
            if at_cutoff:
                self.off_prediction["advance_minutes"] = (self._runtime_off_planned_at - now) / 60
            if limits := self.off_prediction.get("runtime_shutdown_limits"):
                control["runtime_shutdown_limits"] = limits
            self.off_prediction["off_control"] = control
            if forecast is not None and self.off_prediction.get("peak_forecast") is not forecast:
                self.off_prediction["residual_preview"] = forecast
        return runtime_decision

    # Use saving-only runtime support or a demand-scaled provisional floor; related: curve_storage.py.
    def _off_runtime_limits(self, model, outdoor, start, target):
        if not self.sunrise_control_active:
            return {**model.runtime_shutdown_limits(outdoor, start, target), "mode": "regular",
                    "source": "regular"}
        sunrise = getattr(self.curve_store, "sunrise_runtime_model", None)
        if sunrise is not None and len(sunrise.runtime_samples) >= MIN_RUNTIME_SAMPLES:
            limits = sunrise.runtime_shutdown_limits(outdoor, start, target)
            if limits["minimum"] is not None:
                return {**limits, "mode": "sunrise_saving", "source": "sunrise_saving"}
        # Bootstrap only from the regular average, scaled by the lower temperature demand.
        regular_target = self.controller.stop_target("auto")
        rise = regular_target - start
        ratio = min(1.0, max(0.0, (target - start) / rise)) if rise > 0 else 0.0
        samples = model.runtime_average_samples
        average = sum(samples) / len(samples) if samples else None
        provisional = .6 * average * ratio if average is not None else 0.0
        return {"mode": "sunrise_saving", "source": "scaled_regular_average" if samples else "configured_only",
                "minimum": provisional, "average_floor": provisional, "measured_minimum": None,
                "regular_average_minutes": average, "target_rise_ratio": ratio,
                "sample_count": len(sunrise.runtime_samples) if sunrise is not None else 0}

    # Use one diagnostic snapshot for live, restored and unsupported plans; related: runtime.py, storage.py.
    def _reservation_control(self, plan, at_cutoff, deficit=None):
        control = {"action": "plan_off" if at_cutoff else "keep_plan" if plan else "base_control",
                   "reason": "INSUFFICIENT_HYBRID_EVIDENCE" if deficit is None else None,
                   "comparable_cycles": 0, "planned_minutes": plan["planned_minutes"] if plan else None,
                   "forecast_available": False}
        if plan:
            cap, remaining = self._extension_budget(plan, deficit)
            if "common_extension" in plan:
                control.update(common_extension=plan["common_extension"], common_gap=plan["common_gap"])
                cap = plan["extension_minutes"] + remaining
            # Only granted time is committed before the next measurement. Related: frontend/panel.js.
            if "dynamic_extension" in plan:
                control["dynamic_extension"] = plan["dynamic_extension"]
                cap, remaining = plan["extension_minutes"], 0.0
            control.update(extension_limit=cap, extension_remaining=remaining,
                           original_planned_minutes=plan.get("original_planned_minutes", plan["planned_minutes"]),
                           extension_minutes=plan.get("extension_minutes", 0.0))
            if deficit is not None:
                control["peak_deficit"] = deficit
            if limits := plan.get("runtime_shutdown_limits"):
                control["reserved_runtime_shutdown_limits"] = limits
        return control

    # Keep learning-floor corrections independent of extension policy; related: storage.py.
    def _extension_budget(self, plan, deficit):
        count = (plan.get("runtime_shutdown_limits") or {}).get("accepted_cycles")
        rate = .10
        if count is not None:
            rate = .20 if count < 10 else .10 + .01 * min(5, int((deficit or 0) * 10 + 1e-8))
        original = plan.get("original_planned_minutes", plan["planned_minutes"])
        cap = original * rate
        remaining = max(0.0, cap - plan.get("extension_minutes", 0.0) - plan.get("sunrise_prior_extension", 0.0))
        if self._maximum_on_deadline is not None and self._runtime_off_planned_at is not None:
            remaining = min(remaining, max(0.0, (self._maximum_on_deadline - self._runtime_off_planned_at) / 60))
        return cap, remaining

    # Preserve the applied shortfall reduction for diagnostics; related: curve_learning.py, storage.py, panel.js.
    def _off_shortfall_evidence(self, model, cycle, target, outdoor, wall_now):
        reserved = (self.runtime_off_plan or {}).get("runtime_shutdown_limits")
        if reserved and self._runtime_off_started_at == self.actuator.changed_at:
            return reserved.get("shortfall_minimum", 0), reserved.get("shortfall_relief_minutes", 0)
        if self.sunrise_control_active:
            return 0.0, 0.0
        # Use the same evidence cutoff with and without relief; related: curve_learning.py.
        original = model.shortfall_minimum(
            cycle.baseline, target, outdoor, wall_now, started_at=cycle.started_at, relax=False,
        )
        if not original:
            return 0.0, 0.0
        minimum = model.shortfall_minimum(cycle.baseline, target, outdoor, wall_now, started_at=cycle.started_at)
        return minimum, max(0.0, original - minimum)

    def _runtime_limit_evidence(self, limits, model_minutes, shortfall, *, bracket=None):
        """Record which candidate determined the cutoff; related: curve_storage.py and panel.js."""
        configured = self.controller.settings.minimum_on_time / 60
        learned = limits["minimum"] if bracket is None or limits["mode"] == "sunrise_saving" else limits["average_floor"]
        candidates = {"configured_minimum": configured, "learned_minimum": learned or 0,
                      "shortfall": shortfall}
        if bracket is not None:
            candidates["long_term_bracket"] = bracket
        binding = max(candidates, key=candidates.get)
        minimum = candidates[binding]
        if binding == "learned_minimum":
            binding = ("average_floor" if learned == limits["average_floor"] else "measured_support")
        return {**limits, "model_minutes": model_minutes, "configured_minimum": configured,
                "shortfall_minimum": shortfall, "long_term_bracket_minimum": bracket,
                "applied_minimum": minimum, "binding_minimum": binding,
                "planned_by": binding if minimum > model_minutes else "model"}

    def _apply_runtime_off(self, decision: Decision, now: float, minimum_on: bool, target: float,
                           temperature: float, cycle: CurveCycle, model: CurveStandards) -> Decision | None:
        # Reserve the runtime cutoff even while minimum ON prevents an early stop.
        # Related: peak_prediction.py, storage.py, panel.js.
        elapsed_minutes = max(0.0, (now - self.actuator.changed_at) / 60)
        # Keep an extended reservation when the original measured curve ends.
        # Related: storage.py, runtime.py, test_runtime.py.
        if (self.runtime_off_plan is not None and self.runtime_off_plan.get("extension_minutes", 0) > 0
                and self._runtime_off_started_at == self.actuator.changed_at
                and self._runtime_off_planned_at is not None):
            # Do not attribute a stale peak forecast to the eventual OFF observation.
            # Related: peak_prediction.py, runtime.py, test_runtime.py.
            limits = self.runtime_off_plan.get("runtime_shutdown_limits") or {}
            selected = (getattr(self.curve_store, "sunrise_runtime_model", None)
                        if limits.get("prediction_source") == "sunrise_runtime" else model)
            outdoor = self.runtime_off_plan.get("outdoor_temperature")
            points = selected._runtime_curve(outdoor) if selected is not None else []
            if points and elapsed_minutes > points[-1][0] and outdoor is not None:
                points = selected._runtime_curve(None)
            peak = (selected.predicted_peak(cycle.baseline, elapsed_minutes, outdoor, points=points)
                    if self.runtime_off_plan.get("off_learning_source") == "global"
                    and points and elapsed_minutes <= points[-1][0] else None)
            self.off_prediction = {
                "model": "curve", "off_model": "runtime",
                "predicted_peak": max(temperature, peak) if peak is not None else None,
                "elapsed_heating_minutes": elapsed_minutes,
                "runtime_extrapolated": peak is None,
                "runtime_shutdown_limits": self.runtime_off_plan.get("runtime_shutdown_limits"),
                "off_learning_source": self.runtime_off_plan.get("off_learning_source"),
                "generated_at": time.time(), "temperature": temperature,
            }
            if minimum_on and self._plan_seconds_left(self._runtime_off_planned_at, now) <= 0:
                return Decision(True, "WAIT_MIN_ON", self.actuator.changed_at + self.controller.settings.minimum_on_time)
            return self._runtime_cutoff_decision(
                decision, now, self.runtime_off_plan["planned_minutes"], 0, False,
                source=self.runtime_off_plan.get("off_learning_source"),
            )
        if self._runtime_off_started_at is not None and self._runtime_off_started_at != self.actuator.changed_at:
            self._clear_runtime_off_schedule()
        if (self._runtime_off_planned_at is not None
                and self.runtime_off_plan["off_learning_source"] == "long_term"):
            fallback = self._apply_long_term_runtime(decision, now, elapsed_minutes, minimum_on)
            if fallback is not None:
                return fallback
            return self._runtime_cutoff_decision(decision, now, self.runtime_off_plan["planned_minutes"], 0, False)
        # Freeze available outdoor evidence with the plan; related: curve_learning.py and panel.js.
        reserved = (self.runtime_off_plan["planned_minutes"]
                    if self._runtime_off_started_at == self.actuator.changed_at
                    and self.runtime_off_plan is not None else None)
        outdoor = (self.runtime_off_plan.get("outdoor_temperature") if reserved is not None
                   else self._optional_temperature(self.outdoor_sensor, now))
        wall_now = time.time()
        failure_minimum, relief = self._off_shortfall_evidence(
            model, cycle, target, self.curve_tracker.heating_weather(wall_now), wall_now)
        limits = self._off_runtime_limits(model, outdoor, cycle.baseline, target)
        if relief:
            limits["shortfall_relief_minutes"] = relief
        limits["prediction_source"] = "regular_runtime"
        if limits["source"] == "sunrise_saving":
            sunrise_model = self.curve_store.sunrise_runtime_model
            sunrise_points = sunrise_model._runtime_curve(outdoor)
            if sunrise_points and 0 < target - cycle.baseline <= sunrise_points[-1][1]:
                model = sunrise_model
                limits["prediction_source"] = "sunrise_runtime"
        runtime_points = model._runtime_curve(outdoor) if len(model.runtime_samples) >= MIN_RUNTIME_SAMPLES else []
        # Fall back to the common measured curve when the local curve cannot cover the request; related: curve_learning.py.
        # Report only the neighborhood used for runtime. Related: frontend/panel.js.
        selection = {}
        conditioned = model._runtime_outdoor_samples(outdoor, selection=selection) is not None
        if conditioned and (len(runtime_points) < 2 or target - cycle.baseline > runtime_points[-1][1]
                            or elapsed_minutes > runtime_points[-1][0]
                            or (reserved is not None and reserved > runtime_points[-1][0])
                            or max(limits.get("minimum") or 0, failure_minimum,
                                   self.controller.settings.minimum_on_time / 60) > runtime_points[-1][0]):
            prediction_source = limits["prediction_source"]
            runtime_points = model._runtime_curve(None)
            conditioned = False
            limits = self._off_runtime_limits(model, None, cycle.baseline, target)
            if relief:
                limits["shortfall_relief_minutes"] = relief
            limits["prediction_source"] = prediction_source
        required_minutes = model.required_heating_minutes(
            cycle.baseline, target, outdoor, points=runtime_points,
        )
        predicted_peak = model.predicted_peak(
            cycle.baseline, elapsed_minutes, outdoor, points=runtime_points,
        )
        if elapsed_minutes == 0 and runtime_points:
            predicted_peak = cycle.baseline
        # Missing live support cannot invalidate an existing cutoff; related: runtime.py.
        if reserved is not None and (required_minutes is None or predicted_peak is None):
            return self._runtime_cutoff_decision(decision, now, reserved, 0, False)
        if required_minutes is not None and predicted_peak is not None:
            # The synthetic zero-minute anchor is display math, not observed shutdown support.
            # Related: curve_learning.py runtime_control_minimum and _runtime_cutoff_decision.
            samples = model.runtime_samples
            measured_minimum = min(row[0] for row in samples)
            # Keep the base allowance and earned correction separate from the average floor.
            # Related: curve_learning.py, curve_storage.py and frontend/panel.js.
            supported_minimum = limits["minimum"]
            limits = self._runtime_limit_evidence(limits, required_minutes, failure_minimum)
            minimum_minutes = limits["applied_minimum"]
            required_minutes = max(required_minutes, minimum_minutes)
            predicted_peak = max(temperature, predicted_peak)
            learned_cycles = len(model.runtime_samples)
            runtime_curve_range = ({
                "minimum_heating_minutes": measured_minimum,
                "maximum_heating_minutes": runtime_points[-1][0],
                "minimum_peak_rise": runtime_points[0][1],
                "maximum_peak_rise": runtime_points[-1][1],
            } if runtime_points else None)
            # Validate the reserved duration, so a late callback does not invalidate an otherwise supported stop.
            # Related: _runtime_cutoff_decision and test_runtime.py.
            has_reservation = reserved is not None
            scheduled_minutes = reserved if has_reservation else required_minutes
            elapsed_above_range = bool(runtime_points and elapsed_minutes > runtime_points[-1][0])
            runtime_outside_support = supported_minimum is None or bool(runtime_points and (
                (elapsed_above_range and not has_reservation)
                or scheduled_minutes > runtime_points[-1][0]
                or target - cycle.baseline < runtime_points[0][1]
                or target - cycle.baseline > runtime_points[-1][1]
            ))
            self.off_prediction = {
                "model": "curve", "off_model": "runtime", "predicted_peak": predicted_peak,
                "peak_minutes": elapsed_minutes,
                "required_heating_minutes": required_minutes,
                "elapsed_heating_minutes": elapsed_minutes,
                "rise_start_delay_minutes": response[1] if (response := model._runtime_response(outdoor if conditioned else None)) else None,
                "outdoor_bucket": heating_outdoor_bucket(outdoor),
                "outdoor_temperature": outdoor, **(selection if conditioned else {}),
                "outdoor_conditioned": conditioned,
                "confidence": self._prediction_confidence("curve")[0],
                "comparison_count": self._prediction_confidence("curve")[1],
                "sample_coverage": min(1.0, learned_cycles / 5),
                "runtime_curve_range": runtime_curve_range,
                "runtime_extrapolated": runtime_outside_support or elapsed_above_range or elapsed_minutes < measured_minimum,
                "runtime_control_minimum": supported_minimum,
                "runtime_shutdown_limits": limits,
                "shortfall_minimum": failure_minimum,
                "memory_source": model.prediction_source, "current_weight": model.current_weight,
                # Anchor display-only OFF forecasts to their own sample and evidence; related: frontend/panel.js.
                "generated_at": time.time(), "temperature": temperature,
                "accepted_cycles": learned_cycles,
            }
            if runtime_outside_support:
                if has_reservation:
                    self.off_prediction["predicted_peak"] = None
                    return self._runtime_cutoff_decision(decision, now, reserved, 0, False)
                fallback = self._apply_long_term_runtime(decision, now, elapsed_minutes, minimum_on)
                if fallback is not None:
                    return fallback
            return self._runtime_cutoff_decision(
                decision, now, required_minutes, 0 if has_reservation else minimum_minutes, runtime_outside_support,
                source="global", outdoor_temperature=outdoor,
            )

        fallback = self._apply_long_term_runtime(decision, now, elapsed_minutes, minimum_on)
        return (decision if minimum_on else None) if fallback is None else fallback

    # Use only an observed Long-term bracket and the existing single cutoff; related: curve_learning.py.
    def _apply_long_term_runtime(self, decision: Decision, now: float,
                                 elapsed_minutes: float, minimum_on: bool) -> Decision | None:
        cycle = self.curve_tracker.cycle
        temperature = self.controller.temperature
        if (cycle is None or cycle.invalid_reason not in (None, "AWAY_CYCLE")
                or cycle.baseline is None or temperature is None):
            return None
        model = self.curve_store.model
        target = self._predictive_off_target()
        wall_now = time.time()
        rise = target - cycle.baseline
        outdoor = self.curve_tracker.heating_weather(wall_now)
        segment = model.long_term_runtime_segment(rise, outdoor, wall_now)
        if segment is None:
            return None
        group, (left, before), (right, after) = segment
        model_minutes = left + (right - left) * (rise - before) / (after - before)
        failure_minimum, relief = self._off_shortfall_evidence(model, cycle, target, outdoor, wall_now)
        limits = self._off_runtime_limits(model, outdoor, cycle.baseline, target)
        if relief:
            limits["shortfall_relief_minutes"] = relief
        limits["prediction_source"] = "long_term_runtime"
        limits = self._runtime_limit_evidence(limits, model_minutes, failure_minimum, bracket=left)
        required = max(model_minutes, limits["applied_minimum"])
        has_reservation = (self._runtime_off_started_at == self.actuator.changed_at
                           and self._runtime_off_planned_at is not None)
        scheduled = self.runtime_off_plan["planned_minutes"] if has_reservation else required
        if not left <= scheduled <= right or required > right or (elapsed_minutes > right and not has_reservation):
            return None
        if has_reservation and scheduled < required:
            return None
        # Show a live OFF prediction only at a supported runtime; retain the reserved value for late callbacks.
        estimate_minutes = scheduled if elapsed_minutes > right and has_reservation else elapsed_minutes
        predicted_peak = None
        if left <= estimate_minutes <= right:
            predicted_peak = cycle.baseline + before + (after - before) * (estimate_minutes - left) / (right - left)
            predicted_peak = max(temperature, predicted_peak)
        self.off_prediction = {
            "model": "curve", "off_model": "runtime", "off_learning_source": "long_term",
            "predicted_peak": predicted_peak,
            "required_heating_minutes": scheduled, "elapsed_heating_minutes": elapsed_minutes,
            "runtime_control_minimum": limits["applied_minimum"], "shortfall_minimum": failure_minimum,
            "runtime_shutdown_limits": limits,
            "runtime_curve_range": {"minimum_heating_minutes": left, "maximum_heating_minutes": right},
            "outdoor_temperature": outdoor,
            "outdoor_bucket": heating_outdoor_bucket(outdoor),
            "outdoor_conditioned": group != "GLOBAL", "generated_at": wall_now, "temperature": temperature,
        }
        return self._runtime_cutoff_decision(
            decision, now, required, limits["applied_minimum"], False, source="long_term",
        )

    def _clear_runtime_off_schedule(self, *, completed: bool = False, reason="RESERVATION_CLEARED") -> None:
        """Discard a pending runtime cutoff after an external control change."""
        # Preserve cancelled reservations independently of their replacement. Related: runtime.py, extension_history.py.
        self._note_plan_change(self.runtime_off_plan, None, "OFF_CONFIRMED" if completed else reason)
        if self._runtime_off_planned_at is not None and not completed:
            self.heating_prediction_info = {"model": None}
        self._runtime_off_started_at = None
        self._runtime_off_planned_at = None
        self.runtime_off_plan = None
        self._restored_runtime_off_plan = False

    # Reserve one stop per run and let the next cycle's learning adjust future plans.
    # Related: curve_learning.py, controller.py, frontend/panel.js.
    def _runtime_cutoff_decision(
        self, decision: Decision, now: float, required_minutes: float,
        minimum_minutes: float, runtime_extrapolated: bool, *, source: str | None = None,
        outdoor_temperature: float | None = None,
    ) -> Decision:
        """Stop at the reserved time while its learned support remains valid."""
        if (self._runtime_off_started_at is not None
                and self._runtime_off_started_at != self.actuator.changed_at):
            self._clear_runtime_off_schedule()
        if runtime_extrapolated or (self._runtime_off_planned_at is not None
                and self._runtime_off_planned_at < self.actuator.changed_at + minimum_minutes * 60 - 1e-6):
            self._clear_runtime_off_schedule(reason="RUNTIME_OUTSIDE_SUPPORT" if runtime_extrapolated else "MINIMUM_RUNTIME_CHANGED")
            return decision

        if self._runtime_off_planned_at is None:
            self._runtime_off_started_at = self.actuator.changed_at
            self._runtime_off_planned_at = self.actuator.changed_at + required_minutes * 60
            self.runtime_off_plan = {
                "model": "runtime", "planned_minutes": required_minutes,
                "planned_off_at": time.time() + self._runtime_off_planned_at - now,
                "off_learning_source": source,
                "outdoor_temperature": outdoor_temperature,
            }
            if limits := (self.off_prediction or {}).get("runtime_shutdown_limits"):
                self.runtime_off_plan["runtime_shutdown_limits"] = limits
            if self._reprice_extension_spent:
                self.runtime_off_plan.update(sunrise_no_extension=True,
                                             sunrise_prior_extension=self._reprice_extension_spent)
            self._note_plan_change(None, self.runtime_off_plan, "RESERVATION_CREATED")
        if source is not None:
            self.runtime_off_plan["off_learning_source"] = source
        self.heating_prediction_info = dict(self.runtime_off_plan)
        planned_off_at = self._runtime_off_planned_at
        if self._plan_seconds_left(planned_off_at, now) > 0:
            return Decision(True, "HEATING", planned_off_at)
        # Keep the consumed budget until confirmed OFF; related: runtime.py.
        return Decision(False, "PREDICTIVE_OFF")

    def _predict_both_off(self, now: float, *, live_forecast: dict | None = None) -> dict:
        """Capture the learned runtime-curve peak at confirmed OFF; related: storage.py."""
        # Capture confidence alongside forecasts without changing their control contract.
        # Related: diagnostics.py; reset even when the current ON trace is unusable.
        self._off_prediction_confidences = {}
        self._off_peak_deadlines = {}
        self._off_peak_forecast = None
        temperature = self.controller.temperature
        if temperature is None:
            return {}
        predictions = {}
        cycle = self.curve_tracker.cycle
        # Freeze the model actually published for this stop, rather than replacing a runtime forecast.
        # Related: curve_storage.py, panel.js, test_runtime.py.
        live = (self.off_prediction or {}) if live_forecast is None else live_forecast
        summed = live.get("peak_forecast")
        control = live.get("off_control")
        if summed is not None:
            self._off_peak_forecast = summed
            predictions["curve"] = summed["predicted_peak"]
            self._off_prediction_confidences["curve"] = self._prediction_confidence(self._feedback_model("curve", summed))[0]
            delay = self.curve_store.model.peak_delay_minutes(cycle.curve_type)
            # Publishing a corrected scheduled peak must not introduce a new ON wait.
            # Related: runtime.py, _wait_after_off, test_runtime.py.
            if delay is not None and (control or {}).get("action") != "plan_off":
                self._off_peak_deadlines["curve"] = now+delay*60
        # Only an actual reservation supplies a runtime comparison in AUTO; display estimates never delay ON.
        # Related: runtime.py _wait_after_off and storage.py.
        if ("curve" not in predictions and live.get("model") == "curve"
                and live.get("predicted_peak") is not None
                and (control is None or control["action"] == "plan_off")):
            predictions["curve"] = live["predicted_peak"]
            self._off_prediction_confidences["curve"] = live.get("confidence")
            delay = self.curve_store.model.peak_delay_minutes(cycle.curve_type) if self.curve_store and cycle else None
            if delay is not None and control is None:
                self._off_peak_deadlines["curve"] = now + delay * 60
        if ("curve" not in predictions
                and self.controller.mode != "auto"
                and self.curve_store is not None and cycle is not None
                and cycle.baseline is not None and cycle.invalid_reason in (None, "AWAY_CYCLE")):
            duration = max(0.0, (time.time() - cycle.started_at) / 60)
            peak = self.curve_store.model.predicted_peak(
                cycle.baseline, duration, self.curve_tracker.heating_weather(time.time())
            )
            if peak is not None:
                predictions["curve"] = max(temperature, peak + self.prediction_bias["curve"])
                self._off_prediction_confidences["curve"] = self._prediction_confidence("curve")[0]
                # Preserve learned peak timing for the existing predictive-start wait.
                delay = self.curve_store.model.peak_delay_minutes(cycle.curve_type)
                if delay is not None:
                    self._off_peak_deadlines["curve"] = now + delay * 60

        profile = self.observation.heating_profile(now, self.controller.settings.sensor_timeout)
        if profile is not None:
            existing = self.thermal_model.predict_off_response(
                profile[0], self.observation.temperature_slope,
                context=self.observation.off_context(now),
                max_peak_wait_minutes=self.controller.settings.peak_observation_hours * 60,
            )
            if existing is not None:
                predictions["existing"] = temperature + existing.rise + self.prediction_bias["existing"]
                self._off_prediction_confidences["existing"] = self._prediction_confidence("existing")[0]
                self._off_peak_deadlines["existing"] = now + existing.peak_minutes * 60
        return predictions

    # Share the measured release across every residual-wait path without changing its threshold.
    # Related: runtime.py _apply_learned_prediction and test_runtime.py.
    @staticmethod
    def _measured_off_cooling(baseline: float | None, temperature: float | None) -> bool:
        return baseline is not None and temperature is not None and temperature < baseline - 0.5

    def _wait_after_off(self, now: float, model: str) -> Decision | None:
        """Reuse the OFF-baseline prediction without adding already observed rise twice."""
        if self.observation.off_at is None:
            self._note_residual_wait(model, "OFF_BASELINE_UNAVAILABLE", now)
            return None
        deadline = self._off_peak_deadlines.get(model)
        peak = self._off_predictions.get(model)
        # Release a forecast when measured cooling exceeds a plausible small initial dip.
        # Related: history.py sustained Peak confirmation; sensor/actuator safety still takes precedence.
        baseline, temperature = self.observation.off_temperature, self.controller.temperature
        if self._measured_off_cooling(baseline, temperature):
            self._note_residual_wait(model, "MEASURED_COOLING", now, peak, deadline, baseline)
            return None
        target = self.controller.stop_target("auto")
        if deadline is not None and peak is not None and now < deadline and peak >= target:
            self._note_residual_wait(model, "WAITING", now, peak, deadline, baseline)
            return Decision(False, "PREDICTIVE_WAIT", deadline)
        self._note_residual_wait(model, "FORECAST_UNAVAILABLE" if peak is None or deadline is None else
                                 "DEADLINE_EXPIRED" if now >= deadline else "BELOW_TARGET",
                                 now, peak, deadline, baseline)
        return None
