"""Shadow-only ON feedback. Related: runtime.py, start_learning.py, curve_storage.py."""
from math import isfinite
from statistics import median

from .outdoor_learning import outdoor_neighborhood


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _repeat(values, noise, cap):
    """Require three agreeing errors and a two-thirds majority, including neutral samples."""
    values = [v for v in values if _number(v)]
    for sign in (-1, 1):
        agreeing = [v for v in values if sign*v >= noise]
        if len(agreeing) >= 3 and len(agreeing)*3 >= 2*len(values):
            return round(sign * min(cap, abs(median(agreeing)) / 2), 4)
    return 0.0


def _neighbors(records, now, context):
    matches = []
    for stamp, record in records:
        other = record.get("delay_context")
        score = record.get("start_feedback")
        if (not other or not isinstance(score, dict) or score.get("status") != "eligible"
                or not 0 < now-stamp <= 30*86400 or other["group"] != context["group"]
                or abs(other["gap"] - context["gap"]) > .50001):
            continue
        if (context["slope"] is not None and other["slope"] is not None
                and abs(context["slope"] - other["slope"]) > .5):
            continue
        a, b = context["off_minutes"], other["off_minutes"]
        if a is not None and b is not None and max(a, b) + 30 > 2 * (min(a, b) + 30):
            continue
        matches.append((stamp, other["outdoor"], score))
    if context["outdoor"] is not None and sum(r[1] is not None for r in matches) >= 3:
        matches = outdoor_neighborhood(matches, context["outdoor"], lambda r: r[1]) or []
    return [r[2] for r in sorted(matches, key=lambda r: r[0], reverse=True)[:5]]


def shadow_feedback(row, records):
    """Compute independent delay and minimum corrections from uncorrected errors."""
    delay = row["delay_estimate"]
    context = delay.get("context")
    if not context or row.get("saving_status") == "deferred":
        return None
    peers = _neighbors(records, row["at"], context)
    errors = [p["minimum_error"] for p in peers if _number(p.get("minimum_error"))]
    lags = [p["delay_error"] for p in peers if _number(p.get("delay_error"))]
    misses = [p.get("shortfall") for p in peers]
    risk = _repeat(misses, .1, .2) if context["group"] == "maintenance" else 0.0
    info = {"mode": "shadow", "samples": len(peers), "minimum_samples": len(errors),
            "delay_samples": len(lags), "guard_margin": risk,
            "miss_count": sum(_number(x) and x >= .1 for x in misses)}
    minutes = delay.get("estimated_minutes")
    if delay.get("source") in ("weather", "gap") and _number(minutes):
        info["corrected_minutes"] = round(max(5, minutes + _repeat(lags, 5, 10)), 3)
    forecast = row.get("minimum_estimate") or {}
    raw = forecast.get("predicted_minimum")
    if forecast.get("status") != "hybrid" or not _number(raw):
        return info
    # Take the more protective adjustment once; do not add the same miss twice.
    bias = _repeat(errors, .05, .2)
    adjustment = min(bias, -risk) if risk else bias
    corrected = round(min(row["temperature"], raw + adjustment), 4)
    info.update(bias=bias, corrected_minimum=corrected, threshold_crossed=corrected <= row["threshold"])
    return info


def feedback_result(result, evidence, accepted):
    """Require a confirmed, uninterrupted local start with contemporary diagnostics."""
    trace = evidence["start_trace"]
    request = trace.get("request") or {}
    start = evidence["start_result"]
    if (not accepted or result.invalid_reason or result.preset != "home"
            or result.start_reason not in ("PREDICTIVE_START", "THRESHOLD_START")
            or result.off_reason not in ("PREDICTIVE_STOP", "TARGET_REACHED")
            or result.automatic_restart or trace.get("hold_exclusion")):
        return {"status": "excluded_cycle"}
    if not isinstance(request, dict) or request.get("command") != "requested" or not request.get("enabled"):
        return {"status": "missing_request"}
    off = evidence.get("prediction_comparison") or evidence.get("off_snapshot") or {}
    saving = (off.get("off_control") or {}).get("automatic_saving") or {}
    if (result.sunrise_saving or saving.get("applied") or trace.get("saving_deferred")
            or request.get("saving_status") in ("deferred", "daylight")):
        return {"status": "saving"}
    seconds = trace.get("confirmation_seconds")
    if trace.get("buffered") or not _number(seconds) or not 0 <= seconds <= 30:
        return {"status": "command_delay"}
    low, threshold = start.get("actual_minimum"), request.get("threshold")
    if not all(_number(v) for v in (low, threshold, result.start_temperature)):
        return {"status": "missing_observation"}
    # Do not count an existing deficit when a low-temperature recovery starts.
    score = {"status": "eligible", "shortfall": max(0, round(min(threshold, result.start_temperature)-low, 4))}
    snapshot = request.get("feedback") or {}
    for key, actual, field in (("minimum", low, "corrected_minimum"),
                               ("delay", start.get("delay_minutes"), "corrected_minutes")):
        error = (start.get(key+"_comparison") or {}).get("candidate_error" + ("_minutes" if key == "delay" else ""))
        if _number(error):
            score[key+"_error"] = error
            if _number(actual) and _number(snapshot.get(field)):
                score["corrected_"+key+"_error"] = round(actual - snapshot[field], 4)
    return score


def feedback_summary(records):
    """Score raw and corrected predictions on identical retained samples."""
    summary = {}
    for key in ("minimum", "delay"):
        pairs = []
        for _, record in records:
            score = record.get("start_feedback")
            if not isinstance(score, dict) or score.get("status") != "eligible":
                continue
            pair = score.get(key+"_error"), score.get("corrected_"+key+"_error")
            if all(_number(v) for v in pair):
                pairs.append(pair)
        summary[key] = {"comparisons": len(pairs)}
        if pairs:
            for i, name in enumerate(("raw_mae", "corrected_mae")):
                summary[key][name] = round(sum(abs(p[i]) for p in pairs) / len(pairs), 4)
    return summary
