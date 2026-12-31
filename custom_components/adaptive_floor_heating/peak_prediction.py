"""Duration-based residual Peak forecasts; related: curve_storage.py, runtime.py, storage.py, panel.js."""

from math import exp, floor, isfinite
from statistics import median

# Share weather selection across forecasts. Related: outdoor_learning.py, curve_learning.py.
from .history import peak_profile
from .outdoor_learning import outdoor_neighborhood, outdoor_weight, valid_outdoor

LEGACY_VERSION = "additive_v1"
HYBRID_VERSION = "hybrid_v1"
WEIGHTED_VERSION = "weighted_residual_v1"
TERM_LIMIT = .3
TOTAL_LIMIT = .5
HEATING_OUTDOOR_GROUPS = tuple(str(start) for start in range(-60, 61, 5))


# Legacy persistence and diagnostics only. Related: curve_storage.py, predictive_off_control.py.
def heating_outdoor_bucket(value):
    if valid_outdoor(value):
        return str(floor(value / 5) * 5)
    return None


# Quarantine unsupported residual behavior; related: curve_storage.py, runtime.py.
def _control_peers(row, rows, *, weather_field=None):
    peers = [other for other in rows if other is not row
             and other.get("off_at", other["completed"]) != row.get("off_at", row["completed"])
             and abs(other["minutes"] - row["minutes"]) <= 10
             and abs(other["start"] - row["start"]) <= .5
             and abs(other["off"] - row["off"]) <= .5]
    field = weather_field or "outdoor"
    if row[field] is None and weather_field is None:
        return [other for other in peers if other[field] is None]
    return outdoor_neighborhood(peers, row[field], lambda other: other[field],
                                identity=lambda other: other.get("off_at", other["completed"]),
                                sparse_minimum=1) or []


def corroborated_control_sample(row, peers, *, bin_minutes=None):
    """Require two independent measurements of comparable peak timing and rise."""
    return len({other.get("off_at", other["completed"]) for other in peers
                if abs(other["delay"] - row["delay"]) <= 30
                and abs((other["peak"] - other["off"]) - (row["peak"] - row["off"])) <= .3
                and abs((other["peak"] - other["start"]) - (row["peak"] - row["start"])) <= .3
                and (bin_minutes is None or round(other["minutes"] / bin_minutes) ==
                     round(row["minutes"] / bin_minutes))}) >= 2


# Recheck stored peaks against recorded sunrise events, including older next-day baselines.
# Related: runtime.py, curve_tracker.py, curve_storage.py.
def solar_excess(evidence, sunrises, started, peak_at, peak):
    if not isinstance(evidence, dict) or not evidence.get("ends_observation"):
        return False
    predicted = evidence.get("predicted_peak")
    threshold = evidence.get("threshold", .5)
    mae = evidence.get("mean_absolute_error")
    if (not all(type(v) in (int, float) and isfinite(v) for v in
                (started, peak_at, peak, predicted, threshold, mae))
            or not 0 <= mae <= .5 or threshold < 0):
        return False
    return (peak - predicted > threshold + 1e-9
            and any(started - 2 * 3600 <= sunrise <= peak_at for sunrise in sunrises))


# Derive comparable distributions only from prior admitted samples. Related: curve_storage.py.
def control_holds(candidates):
    holds, admitted = {}, []
    clean = [r for r in candidates.values() if not r.get("solar_excess")]
    for key, row in candidates.items():
        if row.get("solar_excess"):
            holds[key] = "SUNRISE_PEAK_EXCESS"
            continue
        profile = peak_profile(admitted, row["minutes"], row["off_timestamp"])
        holds[key] = control_hold(row, clean, profile=profile)
        if holds[key] is None and row["accepted"]:
            admitted.append(row)
    return holds


def control_hold(row, rows, *, profile=None):
    residual = row["peak"] - row["off"]
    delay = row["delay"]
    peers = _control_peers(row, rows)
    if corroborated_control_sample(row, peers):
        return None
    # Retain unconfirmed early peaks in the archive without training on them.
    # Related: history.py, curve_storage.py.
    if profile is not None and profile.weak(delay, residual):
        return "UNSUPPORTED_EARLY_PEAK"
    if delay > max(120, 3 * row["minutes"]) and (
        len(peers) < 2 or residual >= median(other["peak"] - other["off"] for other in peers) + .25
    ):
        return "UNSUPPORTED_LATE_PEAK"
    if len(peers) >= 3 and (abs(delay - median(other["delay"] for other in peers)) > 60
                            or abs(residual - median(other["peak"] - other["off"] for other in peers)) > .5):
        return "INCONSISTENT_RESIDUAL"
    return None


# Evaluate seasonal promotion using admitted evidence only; related: curve_storage.py.
def long_term_control_supported(row, rows, bin_minutes, *, weather_field=None):
    peers = _control_peers(row, rows, weather_field=weather_field)
    return corroborated_control_sample(row, peers, bin_minutes=bin_minutes)


# Carry goal outcome weight through additive sample restore; related: curve_learning.py, curve_storage.py.
def sample(start, off, peak, minutes, outdoor, completed, outcome_weight=None):
    """Accept only finite completed-cycle features; caller enforces quality and confirmed Peak."""
    values = (start, off, peak, minutes, completed)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(v) for v in values):
        return None
    if not (-10 <= start <= 50 and -10 <= off <= 50 and off <= peak <= off + 5
            and 10 <= minutes <= 1440 and completed >= 0):
        return None
    if outdoor is not None and (isinstance(outdoor, bool) or not isinstance(outdoor, (int, float))
                                or not isfinite(outdoor) or not -60 <= outdoor <= 60):
        outdoor = None
    row = dict(start=start, off=off, peak=peak, minutes=minutes, outdoor=outdoor, completed=completed)
    if type(outcome_weight) in (int, float) and .1 <= outcome_weight <= 1:
        row["outcome_weight"] = outcome_weight
    return row


def _weights(rows, minutes, now):
    logs = [-abs(r["minutes"] - minutes) / 30 - max(0, now-r["completed"]) / (30*86400) for r in rows]
    reference = max(logs)
    return [exp(value-reference) * row.get("outcome_weight", 1.0) for value, row in zip(logs, rows)]


# Interpolate observed five-minute duration groups without extrapolating; related: runtime.py.
def _duration_base(rows, minutes, now, outdoor=None):
    buckets = {}
    for row in rows:
        weight = exp(-max(0, now-row["completed"]) / (30*86400)) * row.get("outcome_weight", 1.0)
        if outdoor is not None:
            weight *= outdoor_weight(row["outdoor"], outdoor)
        total, duration, rise = buckets.get(round(row["minutes"] / 5), (0.0, 0.0, 0.0))
        buckets[round(row["minutes"] / 5)] = (total+weight, duration+weight*row["minutes"],
                                              rise+weight*(row["peak"]-row["off"]))
    points = [(duration/weight, rise/weight) for _, (weight, duration, rise) in sorted(buckets.items()) if weight > 0]
    for (left, before), (right, after) in zip(points, points[1:]):
        # Preserve exact measured endpoints despite weighted-mean roundoff; related: ForecastCalibration.
        if left - 1e-9 <= minutes <= right + 1e-9:
            position = max(left, min(right, minutes))
            return before + (position-left) * (after-before) / (right-left)
    return None


def _features(rows, start, temperature, minutes, outdoor, now):
    weights = _weights(rows, minutes, now)
    expected = sum(w*(r["off"]-r["start"]) for w, r in zip(weights, rows))/sum(weights)
    measured_outdoor = [r["outdoor"] for r in rows if r["outdoor"] is not None]
    reference = sum(measured_outdoor)/len(measured_outdoor) if measured_outdoor else None
    return ((outdoor-reference)/5 if outdoor is not None and reference is not None else 0,
            (temperature-start-expected)/.5)


def _fit_calibration(rows, now):
    pairs = []
    if len(rows) >= 4:
        for index, row in enumerate(rows):
            donors = rows[:index]+rows[index+1:]
            x = _features(donors, row["start"], row["off"], row["minutes"], row["outdoor"], now)
            expected = _duration_base(donors, row["minutes"], now)
            if expected is None:
                continue
            residual = row["peak"]-row["off"]-expected
            pairs.append((x, residual, row.get("outcome_weight", 1.0)))
    # Center residuals to isolate response from systematic offsets.
    mean = sum(weight * y for _, y, weight in pairs) / sum(weight for _, _, weight in pairs) if pairs else 0
    a = 10 + sum(weight * x[0]**2 for x, _, weight in pairs)
    b = sum(weight * x[0]*x[1] for x, _, weight in pairs)
    d = 10 + sum(weight * x[1]**2 for x, _, weight in pairs)
    u = sum(weight * x[0]*(y-mean) for x, y, weight in pairs)
    v = sum(weight * x[1]*(y-mean) for x, y, weight in pairs)
    determinant = a*d-b*b
    return (u*d-b*v)/determinant, (a*v-b*u)/determinant, len(pairs)


# Refit once per distinct sample window; related: runtime.py, curve_storage.py.
class ForecastCalibration:
    def __init__(self) -> None:
        self._fitted = None

    def clear(self) -> None:
        self._fitted = None

    def fit(self, rows):
        key = tuple(tuple(row.items()) for row in rows)
        if self._fitted is None or self._fitted[0] != key:
            # All samples predate the forecast. The common age multiplier cancels in each fit.
            reference = max(row["completed"] for row in rows)
            self._fitted = key, _fit_calibration(rows, reference)
        return self._fitted[1]


# Predict from measured duration and supported outdoor neighborhoods; related: curve_learning.py.
# Retry unsupported short runs with independently screened sunrise observations.
# Related: curve_storage.py, predictive_off_control.py, test_peak_prediction.py.
def forecast_with_sunrise(rows, sunrise_rows, *, evidence=None, **inputs):
    support = {} if evidence is None else evidence
    result = forecast(rows, evidence=support, **inputs)
    if result is not None or not sunrise_rows or support.get("reason") not in (
            "NO_DURATION_BRACKET", "NO_NEARBY_CYCLES", "TOO_FEW_CYCLES"):
        return result
    now = inputs["now"]
    regular = [r for r in rows if r["completed"] < now][-60:]
    if not regular:
        return None
    floor_minutes = min(r["minutes"] for r in regular)
    if inputs["minutes"] >= floor_minutes:
        return None
    short = [r for r in sunrise_rows if r["completed"] < now and r["minutes"] < floor_minutes]
    if not short:
        return None
    combined = sorted(regular + short, key=lambda r: r["completed"])
    retry = {}
    result = forecast(combined, evidence=retry, **inputs)
    if result is not None:
        support.update(retry)
    return result


def forecast(rows, *, start, temperature, minutes, outdoor, now,
             calibration: ForecastCalibration | None = None, evidence=None):
    """Estimate a final peak from prior completed observations without extrapolation."""
    # Distinguish missing samples from unavailable interpolation; related: predictive_off_control.py.
    if evidence is None:
        evidence = {}
    evidence["reason"] = "INVALID_DURATION_OR_INPUT"
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(v)
           for v in (start, temperature, minutes, now)) or not 10 <= minutes <= 1440:
        return None
    if outdoor is not None and (isinstance(outdoor, bool) or not isinstance(outdoor, (int, float)) or not isfinite(outdoor)):
        outdoor = None
    rows = [r for r in rows if r["completed"] < now][-60:]
    # Count each completed cycle once in the baseline and weather estimate; related: curve_storage.py.
    rows = list({row["completed"]: row for row in rows}.values())
    evidence["reason"] = "TOO_FEW_CYCLES"
    if len(rows) < 3:
        return None
    nearby = sum(abs(r["minutes"]-minutes) <= max(10, minutes*.35) for r in rows)
    evidence.update(reason="NO_NEARBY_CYCLES", comparable_cycles=nearby)
    if not nearby:
        return None
    base = _duration_base(rows, minutes, now)
    if base is None:
        evidence["reason"] = "NO_DURATION_BRACKET"
        return None
    evidence["reason"] = None
    # Estimate the band effect against the common duration baseline; related: curve_learning.py.
    group = heating_outdoor_bucket(outdoor)
    selection = {}
    local = outdoor_neighborhood(rows, outdoor, lambda row: row["outdoor"],
                                 lambda row: abs(row["minutes"] - minutes) <= 20,
                                 identity=lambda row: row["completed"], selection=selection)
    local_base = _duration_base(local, minutes, now, outdoor) if local else None
    # Stabilize the common fallback when weather lacks a duration bracket.
    # Related: outdoor_learning.py, predictive_off_control.py. Do not infer a weather effect.
    if local_base is None:
        residuals = [r["peak"] - r["off"] for r in rows if abs(r["minutes"] - minutes) <= 10]
        if len(residuals) >= 3:
            base += max(-TERM_LIMIT, min(TERM_LIMIT, (median(residuals) - base) / 2))
    features = _features(rows, start, temperature, minutes, None, now)
    outdoor_count = sum(r["outdoor"] is not None for r in rows)
    _, reaction_beta, pair_count = (
        _fit_calibration(rows, now) if calibration is None else calibration.fit(rows)
    )
    calibrated = pair_count >= 4
    weather = max(-TERM_LIMIT, min(TERM_LIMIT, local_base - base)) if local_base is not None else 0
    reaction = max(-TERM_LIMIT, min(TERM_LIMIT, features[1]*reaction_beta)) if calibrated else 0
    correction = max(-TOTAL_LIMIT, min(TOTAL_LIMIT, weather+reaction))
    peak = temperature + max(0, min(5, base+correction))
    outdoor_status = ("missing" if group is None else
                      "untrained" if local_base is None else "learned")
    return {"kind": HYBRID_VERSION, "temperature": temperature, "base_residual": base,
            "outdoor_correction": weather, "reaction_correction": reaction,
            "limit_correction": peak-(temperature+base+weather+reaction),
            "predicted_peak": peak, "sample_count": len(rows), "nearby_samples": nearby,
            "outdoor_samples": outdoor_count, "calibration_samples": pair_count,
            "outdoor_status": outdoor_status,
            **(selection if local_base is not None else {"outdoor_radius": None, "outdoor_selected_samples": 0}),
            "duration_extrapolated": not min(r["minutes"] for r in rows) <= minutes <= max(r["minutes"] for r in rows)}


# Validate display-only estimates independently of control and historical feedback.
# Related: runtime.py, storage.py, curve_storage.py and frontend/panel.js.
def valid_peak_snapshot(value):
    return (isinstance(value, dict)
            and set(value) == {"model", "source", "predicted_peak", "generated_at"}
            and value["model"] in ("hybrid", "additive", "runtime")
            and value["source"] in ("peak_forecast", "residual_preview", "prediction")
            and type(value["predicted_peak"]) in (int, float)
            and -100 <= value["predicted_peak"] <= 100
            and type(value["generated_at"]) in (int, float)
            and 0 <= value["generated_at"] <= 253402300799)


# Choose a valid current hybrid before runtime without changing the decision forecast.
# Related: predictive_off_control.py runtime capture and runtime.py publication/confirmed OFF.
def primary_peak_snapshot(live):
    if not isinstance(live, dict):
        return None
    stamp = live.get("generated_at")
    candidates = []
    for key in ("peak_forecast", "residual_preview"):
        forecast = live.get(key)
        if valid_forecast(forecast):
            model = "additive" if forecast["kind"] == LEGACY_VERSION else "hybrid"
            candidates.append(dict(model=model, source=key, predicted_peak=forecast["predicted_peak"], generated_at=stamp))
    for snapshot in sorted(candidates, key=lambda item: item["model"] != "hybrid"):
        if valid_peak_snapshot(snapshot):
            return snapshot
    # A restored explicit selection remains authoritative even when its optional breakdown is absent.
    # Related: runtime.py stop_forecast restoration and storage.py isolated optional evidence.
    saved = live.get("primary_forecast")
    if valid_peak_snapshot(saved) and saved["generated_at"] == stamp:
        return dict(saved)
    runtime = live.get("runtime_forecast")
    if valid_peak_snapshot(runtime) and runtime["model"] == "runtime":
        return dict(runtime)
    snapshot = dict(model=live.get("off_model"), source="prediction",
                    predicted_peak=live.get("predicted_peak"), generated_at=stamp)
    return snapshot if valid_peak_snapshot(snapshot) else None


# Keep historical weighted and additive snapshots readable. Related: storage.py and frontend/panel.js.
def valid_forecast(value):
    """Validate optional durable breakdown without discarding older diagnostics; related: storage.py."""
    # Bound integers before isfinite's float conversion; related: test_peak_prediction.py and storage.py.
    if not isinstance(value, dict):
        return False
    if value.get("kind") == WEIGHTED_VERSION:
        return (set(value) == {"kind", "temperature", "base_residual", "predicted_peak",
                               "sample_count", "nearby_samples", "weight_sum"}
                and all(type(value[key]) in (int, float) and abs(value[key]) <= 100 and isfinite(value[key])
                        for key in ("temperature", "base_residual", "predicted_peak", "weight_sum"))
                and type(value["nearby_samples"]) is int and type(value["sample_count"]) is int
                and 2 <= value["nearby_samples"] <= value["sample_count"] <= 60
                and 0 <= value["base_residual"] <= 5 and 1 <= value["weight_sum"] <= value["sample_count"]
                and abs(value["temperature"] + value["base_residual"] - value["predicted_peak"]) < 1e-6)
    if value.get("kind") not in (LEGACY_VERSION, HYBRID_VERSION):
        return False
    numeric = ("temperature", "base_residual", "outdoor_correction", "reaction_correction",
               "error_correction", "limit_correction", "predicted_peak")
    # Historical hybrid forecasts retain their original signed correction.
    if value["kind"] == HYBRID_VERSION and "error_correction" not in value:
        numeric = tuple(key for key in numeric if key != "error_correction")
    counts = ("sample_count", "nearby_samples", "outdoor_samples", "calibration_samples")
    # Read old records without selection fields; related: storage.py.
    selection = {"outdoor_radius", "outdoor_selected_samples"}
    if selection.intersection(value):
        radius = value.get("outdoor_radius")
        selected = value.get("outdoor_selected_samples")
        if (not selection.issubset(value) or type(selected) is not int or not 0 <= selected <= 60
                or (radius is None and selected != 0)
                or (radius is not None and (type(radius) not in (int, float) or radius not in (1, 1.5, 2.5, 5)))):
            return False
    # Keep the live common-curve adjustment with the exact forecast; related: predictive_off_control.py, storage.py.
    common = {"common_curve_minutes", "common_curve_expected_rise", "common_curve_actual_rise",
              "common_curve_correction", "common_curve_samples"}
    common_numbers = {"common_curve_expected_rise", "common_curve_actual_rise", "common_curve_correction"}
    if common.intersection(value):
        if (not common.issubset(value)
                or type(value["common_curve_minutes"]) is not int
                or not 10 <= value["common_curve_minutes"] <= 720
                or type(value["common_curve_samples"]) is not int
                or not 3 <= value["common_curve_samples"] <= 2147483647
                or any(type(value[key]) not in (int, float) or abs(value[key]) > 100
                       or not isfinite(value[key]) for key in common_numbers)
                or abs(value["common_curve_correction"]) > 5):
            return False
    return (set(value) - selection - common == {"kind", *numeric, *counts, "outdoor_status", "duration_extrapolated"}
            and all(not isinstance(value[k], bool) and isinstance(value[k], (int, float))
                    and abs(value[k]) <= 100 and isfinite(value[k]) for k in numeric)
            and all(type(value[k]) is int and 0 <= value[k] <= 60 for k in counts)
            and value["outdoor_status"] in ("missing", "untrained", "extrapolated", "learned")
            and type(value["duration_extrapolated"]) is bool
            # Include the live adjustment when validating restored forecasts. Related: predictive_off_control.py.
            and abs(sum(value[k] for k in numeric if k != "predicted_peak")
                    + value.get("common_curve_correction", 0) - value["predicted_peak"]) < 1e-6)
