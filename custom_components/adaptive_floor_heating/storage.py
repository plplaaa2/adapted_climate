"""Persist user intent and fault latches; related: controller.py, runtime.py."""

from datetime import time
import logging
from math import isfinite
from sys import float_info
from typing import Any
from .peak_prediction import HYBRID_VERSION, WEIGHTED_VERSION, valid_forecast, valid_peak_snapshot
from .extension_history import restored_plan_changes, restored_extension_history, valid_extension_history
from .departure_cooling import restored_departure_state
from .natural_cooling import NaturalCooling

from .const import (
    DEFAULT_HOME_TEMPERATURE, DEFAULT_PREDICTION_MODE, DOMAIN, LATCHED_FAULTS,
    PERSISTED_LEARNING_MODELS, MAX_TARGET, MIN_TARGET, PREDICTION_MODES,
    OFF_MODELS,
)

_LOGGER = logging.getLogger(__name__)


# Reject unrepresentable integers before float conversion in optional prediction evidence.
# Related: peak_prediction.py, runtime.py and test_restart_resume.py.
def _finite_number(value: Any, minimum: float = -float_info.max, maximum: float = float_info.max) -> bool:
    return type(value) in (int, float) and minimum <= value <= maximum and isfinite(value)


# Validate optional recorder metadata independently of thermostat intent; related: runtime.py, diagnostics.py.
def _valid_wall_time(value: Any) -> bool:
    return _finite_number(value, 0, 253402300799)


# Keep optional per-cycle saving diagnostics bounded. Related: runtime.py, curve_storage.py.
def _valid_saving_evidence(data) -> bool:
    flags = {"enabled", "applied", "start_deferred", "saving_off"}
    times = {"deadline", "start_deadline"}
    numbers = {"normal_target", "saving_target", "start_delay_minutes", "advance_minutes"}
    labels = {"status", "reason", "kind", "start_kind"}
    return (isinstance(data, dict) and set(data) == flags | times | numbers | labels
            and all(type(data[key]) is bool for key in flags)
            and all(data[key] is None or _valid_wall_time(data[key]) for key in times)
            and all(data[key] is None or _finite_number(data[key])
                    for key in numbers)
            and all(data[key] is None or (isinstance(data[key], str) and len(data[key]) <= 64)
                    for key in labels))


# Validate optional OFF decision evidence without changing storage schema; related: runtime.py.
def _valid_runtime_limits(value) -> bool:
    labels = {
        "mode": ("regular", "sunrise_saving"),
        "source": ("regular", "sunrise_saving", "scaled_regular_average", "configured_only"),
        "prediction_source": ("regular_runtime", "sunrise_runtime", "long_term_runtime"),
        "binding_minimum": ("configured_minimum", "average_floor", "measured_support", "shortfall",
                            "long_term_bracket"),
    }
    labels["planned_by"] = (*labels["binding_minimum"], "model")
    numbers = {
        "minimum", "measured_minimum", "average_minutes", "average_samples", "average_floor",
        "accepted_cycles", "base_reduction", "correction_reduction", "regular_average_minutes",
        "target_rise_ratio", "sample_count", "model_minutes", "configured_minimum", "shortfall_minimum",
        "long_term_bracket_minimum", "applied_minimum", "shortfall_relief_minutes",
    }
    return (isinstance(value, dict) and set(labels).issubset(value)
            and all(value[key] in allowed for key, allowed in labels.items())
            and all(key in numbers and (number is None or (
                _finite_number(number, 0)
            )) for key, number in value.items() if key not in labels))


def _valid_off_control(value) -> bool:
    required = {"action", "reason", "comparable_cycles", "planned_minutes", "forecast_available"}
    # Keep workday and ordinary peak goals together. Related: predictive_off_control.py, frontend/panel.js.
    goals = {"workday_target", "normal_target"}
    optional = {"runtime_shutdown_limits", "reserved_runtime_shutdown_limits"}
    # Optional frozen request-time schedule, also copied into completed comparisons.
    # Related: runtime.py and frontend/panel.js stopPlans.
    schedule = {"decision_at", "initial_off_at", "planned_off_at"}
    # Optional for older stop records. Related: predictive_off_control.py.
    extension = {"extension_minutes", "original_planned_minutes", "extension_limit", "extension_remaining",
                 "peak_deficit", "early_minimum_minutes", "common_gap", "common_extension", "dynamic_extension"}
    return (isinstance(value, dict)
            and required <= set(value) <= required | optional | extension | goals | schedule | {"automatic_saving", "extension_history"}
            and (not schedule.intersection(value) or (schedule <= value.keys()
                 and all(_valid_wall_time(value[key]) for key in schedule)
                 and value["initial_off_at"] <= value["planned_off_at"]))
            and ("extension_history" not in value or valid_extension_history(value["extension_history"]))
            and (not goals.intersection(value) or (goals <= value.keys()
                 and all(_finite_number(value[k], -10, 50) for k in goals)
                 and -10 <= value["workday_target"] <= value["normal_target"] <= 50))
            and ("automatic_saving" not in value or _valid_saving_evidence(value["automatic_saving"]))
            and all(_finite_number(value[key], 0)
                    for key in extension & value.keys())
            and all(_valid_runtime_limits(value[key]) for key in optional & value.keys())
            and value["action"] in ("early_off", "plan_off", "extend_plan", "keep_plan", "base_control")
            and value["reason"] in (None, "EXTENSION_LIMIT", "MAXIMUM_RUNTIME_LIMIT", "BASE_CONTROL", "INSUFFICIENT_HYBRID_EVIDENCE",
                                    "INVALID_DURATION_OR_INPUT", "TOO_FEW_CYCLES", "NO_NEARBY_CYCLES", "NO_DURATION_BRACKET",
                                    "NO_RUNTIME_PLAN", "BELOW_MEASURED_RUNTIME", "BELOW_TARGET")
            and type(value["comparable_cycles"]) is int and 0 <= value["comparable_cycles"] <= 60
            and type(value["forecast_available"]) is bool
            and (value["planned_minutes"] is None or (
                _finite_number(value["planned_minutes"], 0) and value["planned_minutes"] > 0)))


# Corrupt optional evidence must not invalidate intent or reservations. Related: extension_history.py, runtime.py.
def _restore_extension_evidence(record):
    if not isinstance(record, dict) or not isinstance(record.get("off_control"), dict):
        return record
    control = record["off_control"]
    if "extension_history" not in control or valid_extension_history(control["extension_history"]):
        return record
    restored = dict(record)
    restored["off_control"] = {key: value for key, value in control.items() if key != "extension_history"}
    return restored


def _restore_hybrid_summary(record: dict) -> None:
    """Drop invalid optional shadow evidence without losing existing diagnostics."""
    value = record.get("hybrid_summary_peak")
    if record.get("off_model") != "hybrid" or not _finite_number(value, -100, 100):
        record.pop("hybrid_summary_peak", None)


def _decode_prediction_bias(data: Any) -> dict[str, float]:
    """Restore bounded per-model Peak bias without trusting arbitrary stored values."""
    default = {model: 0.0 for model in PERSISTED_LEARNING_MODELS}
    if data is None:
        return default
    if (not isinstance(data, dict) or set(data) != set(PERSISTED_LEARNING_MODELS)
            or any(not _finite_number(value, -.5, .5) for value in data.values())):
        _LOGGER.warning("Discarding invalid Peak prediction bias")
        return default
    return {model: float(data[model]) for model in PERSISTED_LEARNING_MODELS}


def _decode_prediction_errors(data: Any) -> dict[str, list[float]]:
    """Restore bounded recent validation errors independently of saved climate intent."""
    default = {model: [] for model in PERSISTED_LEARNING_MODELS}
    if data is None:
        return default
    if (not isinstance(data, dict) or set(data) != set(PERSISTED_LEARNING_MODELS)
            or any(not isinstance(rows, list) or len(rows) > 20 or any(
                not _finite_number(value, -100, 100) for value in rows
            ) for rows in data.values())):
        _LOGGER.warning("Discarding invalid Peak prediction errors")
        return default
    return {model: [float(value) for value in data[model]] for model in PERSISTED_LEARNING_MODELS}


# Validate confirmation-only estimates independently of control forecasts; related: runtime.py, panel.js.
def _valid_diagnostic_forecast(value: Any) -> bool:
    return (isinstance(value, dict) and set(value) == {"predicted_peak", "generated_at", "target", "source"}
            and value["source"] in ("off_confirmation", "stop_decision") and _valid_wall_time(value["generated_at"])
            and all(_finite_number(value[k], -100, 100)
                    for k in ("predicted_peak", "target")))


# Validate original stop metadata identically before and after measured Peak confirmation.
# Related: runtime.py _record_peak_comparison, peak_prediction.py and test_curve_storage.py.
def _valid_stop_metadata(data: dict) -> bool:
    return (all(key not in data or _finite_number(data[key], -100, 100)
                for key in ("heating_start_temperature", "decision_target"))
            and ("advance_minutes" not in data or _finite_number(data["advance_minutes"]))
            and ("peak_forecast" not in data or valid_forecast(data["peak_forecast"]))
            and ("decision_forecast" not in data or (
                isinstance(data["decision_forecast"], dict)
                and set(data["decision_forecast"]) == {"cycle_id", "generated_at", "forecast"}
                and isinstance(data["decision_forecast"]["cycle_id"], str)
                and _valid_wall_time(data["decision_forecast"]["generated_at"])
                and valid_forecast(data["decision_forecast"]["forecast"]))))


# Isolate optional presentation evidence from valid intent, control forecasts and reservations.
# Related: peak_prediction.py, runtime.py and frontend/panel.js primary/runtime display.
def _restore_peak_snapshots(data):
    if not isinstance(data, dict):
        return data
    restored = dict(data)
    for key in ("primary_forecast", "runtime_forecast"):
        if key in restored and (not valid_peak_snapshot(restored[key])
                or (key == "runtime_forecast" and restored[key]["model"] != "runtime")):
            restored.pop(key)
    return restored


def _decode_off_prediction(data: Any) -> dict | None:
    """Discard corrupt historical diagnostics without resetting valid heating intent."""
    data = _restore_peak_snapshots(_restore_extension_evidence(data))
    if data is None:
        return None
    if (isinstance(data, dict)
            and {"off_at", "predictions", "confidences", "selected_model"}.issubset(set(data))
            and _valid_wall_time(data["off_at"])
            and data["selected_model"] in PERSISTED_LEARNING_MODELS
            and isinstance(data["predictions"], dict) and isinstance(data["confidences"], dict)
            and set(data["predictions"]) == set(data["confidences"])
            and set(data["predictions"]).issubset(PERSISTED_LEARNING_MODELS)
            and all(_finite_number(v, -100, 100) for v in data["predictions"].values())
            and all(v is None or _finite_number(v, 0, 1) for v in data["confidences"].values())
            and set(data).issubset({"off_at", "predictions", "confidences", "selected_model",
                                    "comparison_counts", "runtime_sample_count", "runtime_curve_range",
                                    "runtime_extrapolated", "peak_forecast", "decision_forecast", "off_model",
                                    "hybrid_summary_peak", "off_learning_source", "sunrise_saving",
                                    "decision_target", "outdoor_conditioned", "advance_minutes", "off_control",
                                    "residual_preview", "heating_start_temperature", "diagnostic_forecast", "sunrise_anticipated",
                                    "sunrise_daylight_at_decision", "primary_forecast", "runtime_forecast"})
            and ("diagnostic_forecast" not in data or _valid_diagnostic_forecast(data["diagnostic_forecast"]))
            and all(key not in data or type(data[key]) is bool
                    for key in ("sunrise_anticipated", "sunrise_daylight_at_decision"))
            and _valid_stop_metadata(data)
            and ("off_control" not in data or _valid_off_control(data["off_control"]))
            and ("residual_preview" not in data or valid_forecast(data["residual_preview"]))
            and ("outdoor_conditioned" not in data or type(data["outdoor_conditioned"]) is bool)
            and ("sunrise_saving" not in data or type(data["sunrise_saving"]) is bool)
            and ("off_model" not in data or data["off_model"] in OFF_MODELS)
            and ("comparison_counts" not in data or (
                isinstance(data["comparison_counts"], dict)
                and set(data["comparison_counts"]) == set(data["predictions"])
                and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                        for v in data["comparison_counts"].values())
            ))):
        restored = dict(data)
        _restore_hybrid_summary(restored)
        if restored.get("off_learning_source") != "long_term" or restored.get("off_model") not in ("hybrid", "runtime"):
            restored.pop("off_learning_source", None)
        if "comparison_counts" not in restored:
            # Older values represented sample coverage/model confidence, not validated accuracy.
            restored["confidences"] = {model: None for model in restored["confidences"]}
            restored["comparison_counts"] = {model: 0 for model in restored["predictions"]}
        return restored
    _LOGGER.warning("Discarding invalid historical OFF prediction diagnostics")
    return None


def _decode_cooling_prediction(data: Any) -> dict | None:
    """Validate optional frozen forecasts without losing thermostat intent; related: curve_api.py, runtime.py."""
    if not isinstance(data, dict) or data.get("model") != "cooling":
        return None
    if (not _valid_wall_time(data.get("peak_at")) or not _valid_wall_time(data.get("generated_at"))
            or data["generated_at"] < data["peak_at"]
            or not _finite_number(data.get("temperature"), -100, 100)
            or data.get("status") not in ("ready", "insufficient_data")):
        return None
    points = data.get("trajectory")
    if not isinstance(points, list) or not 1 <= len(points) <= 301:
        return None
    for index, point in enumerate(points):
        if (not isinstance(point, list) or len(point) != 2
                or any(not _finite_number(v) for v in point)
                or point[0] != index * 5 or abs(point[1]) > 100):
            return None
    if points[0] != [0, 0] or (data["status"] == "ready") != (len(points) > 1):
        return None
    return {key: data[key] for key in ("model", "peak_at", "generated_at", "temperature", "status", "trajectory")}


# Keep each residual algorithm's feedback independent, including older snapshots without a model selection.
def _decode_residual_feedback(data: Any) -> dict:
    if (not isinstance(data, dict) or set(data) != {"bias", "errors"}
            or not _finite_number(data["bias"], -.5, .5)
            or not isinstance(data["errors"], list) or len(data["errors"]) > 20
            or any(not _finite_number(value, -100, 100)
                   for value in data["errors"])):
        return {"bias": 0.0, "errors": []}
    return {"bias": float(data["bias"]), "errors": list(data["errors"])}


def _decode_last_temperature(data: dict) -> tuple[float | None, float | None]:
    """Validate optional last known indoor temperature independently of thermostat intent."""
    temp = data.get("last_temperature")
    recorded_at = data.get("last_temperature_at")
    if (not _finite_number(temp, -10, 50)
            or not _valid_wall_time(recorded_at)):
        return None, None
    return float(temp), float(recorded_at)


def _decode_runtime_off_plan(data: Any) -> dict | None:
    """Validate persisted runtime cutoff plan without risking thermostat intent; related: runtime.py."""
    if not isinstance(data, dict):
        return None
    # Preserve bounded extension evidence across restarts; related: predictive_off_control.py, runtime.py.
    allowed = {"model", "planned_minutes", "planned_off_at", "off_learning_source",
               "outdoor_temperature", "runtime_shutdown_limits", "original_planned_minutes",
               "extension_minutes", "extension_check", "workday_deadline", "sunrise_anticipated",
               "sunrise_no_extension", "sunrise_prior_extension", "stop_forecast"}
    # Validate renewed ON-curve grants separately from the original hybrid cap.
    # Related: predictive_off_control.py, runtime.py.
    common = {"common_report", "common_bucket", "common_gap", "common_extension"}
    # Restore inverse grants separately from the ordinary cap. Related: predictive_off_control.py.
    dynamic = {"dynamic_report", "dynamic_bucket", "dynamic_extension"}
    if not set(data).issubset(allowed | common | dynamic):
        return None
    if data.get("model") != "runtime" or ("sunrise_anticipated" in data and type(data["sunrise_anticipated"]) is not bool):
        return None
    if "stop_forecast" in data and not isinstance(data["stop_forecast"], dict):
        return None
    if "sunrise_no_extension" in data or "sunrise_prior_extension" in data:
        prior = data.get("sunrise_prior_extension")
        if (data.get("sunrise_no_extension") is not True
                or not _finite_number(prior, 0, 720) or prior <= 0):
            return None
    minutes = data.get("planned_minutes")
    planned_off_at = data.get("planned_off_at")
    source = data.get("off_learning_source")
    outdoor = data.get("outdoor_temperature")
    limits = data.get("runtime_shutdown_limits")
    original = data.get("original_planned_minutes")
    extension = data.get("extension_minutes")
    check = data.get("extension_check")
    # Invalid optional plans cannot propagate numeric conversion failures into valid intent.
    # Related: _decode_operating_state and test_restart_resume.py.
    if (not _finite_number(minutes, 0, 720) or minutes <= 0
            or not _valid_wall_time(planned_off_at)
            or source not in (None, "global", "long_term")
            or (outdoor is not None and not _finite_number(outdoor, -80, 80))
            or (limits is not None and not _valid_runtime_limits(limits))):
        return None
    # Reject a corrupt accumulated extension before common/dynamic grant arithmetic.
    # Related: _decode_operating_state, RuntimeStore.load and test_restart_resume.py.
    if extension is not None and not _finite_number(extension, 0):
        return None
    renewed = 0
    if common & data.keys():
        if (not common <= data.keys() or not _valid_wall_time(data["common_report"])
                or type(data["common_bucket"]) is not int or not 2 <= data["common_bucket"] <= minutes / 5
                or any(not _finite_number(data[k])
                       for k in ("common_gap", "common_extension"))
                or data["common_gap"] < .2 or type(extension) not in (int, float)
                or not 0 < data["common_extension"] <= min(extension, (data["common_bucket"] - 1) * 5)):
            return None
        renewed = data["common_extension"]
    if dynamic & data.keys():
        if (not dynamic <= data.keys() or source != "global" or not _valid_wall_time(data["dynamic_report"])
                or type(data["dynamic_bucket"]) is not int or not 2 <= data["dynamic_bucket"] <= minutes / 5
                or type(data["dynamic_extension"]) not in (int, float) or type(extension) not in (int, float)
                or not 0 < data["dynamic_extension"] <= (data["dynamic_bucket"] - 1) * 5
                or data["dynamic_extension"] + renewed > extension + 1e-6):
            return None
        renewed += data["dynamic_extension"]
    if original is not None or extension is not None or check is not None:
        count = (limits or {}).get("accepted_cycles") or 0
        # Accept prior plans and the maximum deficit allowance; related: predictive_off_control.py.
        cap = .2 if count < 10 else .15
        if (not _finite_number(original, 0, minutes) or original <= 0
                or not _finite_number(extension, 0)
                or extension - renewed > original * cap + 1e-6 or abs(original + extension - minutes) > 1e-6
                or (check is not None and not _valid_wall_time(check))):
            return None
    restored = {
        "model": "runtime",
        "planned_minutes": float(minutes),
        "planned_off_at": float(planned_off_at),
        "off_learning_source": source,
        "outdoor_temperature": float(outdoor) if outdoor is not None else None,
    }
    if limits is not None:
        restored["runtime_shutdown_limits"] = dict(limits)
    if "stop_forecast" in data:
        restored["stop_forecast"] = _restore_peak_snapshots(_restore_extension_evidence(data["stop_forecast"]))
    if data.get("sunrise_anticipated") is True:
        restored["sunrise_anticipated"] = True
    if data.get("sunrise_no_extension") is True:
        restored["sunrise_no_extension"] = True
        restored["sunrise_prior_extension"] = float(data["sunrise_prior_extension"])
    # Do not reopen a capped workday extension after a schedule transition. Related: predictive_off_control.py.
    if "workday_deadline" in data:
        if not _valid_wall_time(data["workday_deadline"]) or original is None:
            return None
        restored["workday_deadline"] = data["workday_deadline"]
    if original is not None:
        restored.update(original_planned_minutes=float(original), extension_minutes=float(extension),
                        extension_check=check)
        if renewed:
            restored.update({k: data[k] for k in (common | dynamic) & data.keys()})
    return restored


def _decode_predictive_stop(data: Any) -> dict | None:
    """Validate optional persisted PredictiveStop independently of thermostat intent."""
    if not isinstance(data, dict):
        return None
    cycle_id = data.get("cycle_id")
    target = data.get("target")
    forecast = data.get("forecast")
    sunrise_saving = data.get("sunrise_saving")
    response = data.get("sunrise_response_minutes")
    if (not isinstance(cycle_id, str) or not cycle_id
            or not _finite_number(target, -100, 100)
            or not isinstance(forecast, dict) or not forecast
            or type(sunrise_saving) is not bool
            or (response is not None and (not _finite_number(response, 0, 720) or response <= 0))):
        return None
    return {
        "cycle_id": cycle_id, "target": float(target), "forecast": _restore_peak_snapshots(_restore_extension_evidence(forecast)),
        "sunrise_saving": sunrise_saving,
        "sunrise_response_minutes": float(response) if response is not None else None,
    }


def _decode_external_override_recovery(data: Any) -> dict | None:
    """Validate optional manual-override auto-recovery schedule; related: runtime.py."""
    if not isinstance(data, dict) or set(data) != {"mode", "deadline"}:
        return None
    if data["mode"] not in ("heat", "auto") or not _valid_wall_time(data["deadline"]):
        return None
    return {"mode": data["mode"], "deadline": float(data["deadline"])}


# Restore a granted morning deadline as absolute time, never as a fresh duration.
# Related: runtime.py _morning_limit_snapshot/_apply_morning_limit and restart regression tests.
def _decode_morning_limit(value):
    required = {"cycle_id", "started_at", "target", "lower", "upper", "departure_at", "until"}
    if (not isinstance(value, dict) or set(value) != required
            or not isinstance(value["cycle_id"], str) or not 0 < len(value["cycle_id"]) <= 256
            or not all(_valid_wall_time(value[key]) for key in ("started_at", "departure_at", "until"))
            or not all(_finite_number(value[key], -10, 50) for key in ("target", "lower", "upper"))
            or not value["lower"] <= value["target"] <= value["upper"]
            or not value["started_at"] <= value["until"] <= value["departure_at"]):
        return None
    return dict(value)


def _decode_operating_state(data: Any) -> dict | None:
    """Restore optional wall-clock operating timers; corrupt fields drop cleanly."""
    if not isinstance(data, dict):
        return None
    def wall(key: str) -> float | None:
        value = data.get(key)
        return float(value) if _valid_wall_time(value) else None
    observed = data.get("actuator_observed")
    spent = data.get("reprice_extension_spent", 0.0)
    return {
        "minimum_off_until": wall("minimum_off_until"),
        "actuator_changed_at": wall("actuator_changed_at"),
        "actuator_observed": observed if type(observed) is bool else None,
        "reprice_extension_spent": spent if _finite_number(spent, 0, 720) else 0.0,
        "confirmed_on_since": wall("confirmed_on_since"),
        "maximum_on_deadline": wall("maximum_on_deadline"),
        "runtime_limit_stop_pending": data.get("runtime_limit_stop_pending") is True,
        "runtime_off_started_at": wall("runtime_off_started_at"),
        "runtime_off_planned_at": wall("runtime_off_planned_at"),
        "runtime_off_plan": _decode_runtime_off_plan(data.get("runtime_off_plan")),
        "morning_limit": _decode_morning_limit(data.get("morning_limit")),
        "extension_history": restored_extension_history(data.get("extension_history")),
        "plan_changes": restored_plan_changes(data.get("plan_changes")),
        "plan_change_dropped": (data["plan_change_dropped"] if type(data.get("plan_change_dropped")) is int
                                and 0 <= data["plan_change_dropped"] <= 2147483647 else 0),
        "off_transition_pending": data.get("off_transition_pending") is True,
        "held_on": data.get("held_on") is True,
        "predictive_stop": _decode_predictive_stop(data.get("predictive_stop")),
        "sunrise_coast": data.get("sunrise_coast") is True,
    }


# Restore measured comparisons as optional diagnostics, retaining their original stop evidence.
# Related: runtime.py _record_peak_comparison and test_restart_resume.py.
def _decode_peak_comparison(data: Any) -> dict | None:
    comparison = _restore_peak_snapshots(_restore_extension_evidence(data))
    if comparison is None:
        return None
    if (not isinstance(comparison, dict)
            or not {"actual_peak", "predictions", "errors"}.issubset(comparison)
            or not set(comparison).issubset({"actual_peak", "predictions", "errors", "confidences",
                                           "comparison_counts", "off_at", "peak_at", "completed_at", "off_model",
                                           "hybrid_summary_peak", "off_learning_source", "sunrise_saving",
                                           "off_control", "forecast_kind", "diagnostic_forecast",
                                           "advance_minutes", "decision_target", "decision_forecast",
                                           "peak_forecast", "heating_start_temperature", "primary_forecast", "runtime_forecast"})
            or not _valid_stop_metadata(comparison)
            or ("diagnostic_forecast" in comparison and not _valid_diagnostic_forecast(comparison["diagnostic_forecast"]))
            or ("off_control" in comparison and not _valid_off_control(comparison["off_control"]))
            or ("forecast_kind" in comparison and comparison["forecast_kind"] not in (WEIGHTED_VERSION, HYBRID_VERSION))
            or ("off_model" in comparison and comparison["off_model"] not in OFF_MODELS)
            or ("sunrise_saving" in comparison and type(comparison["sunrise_saving"]) is not bool)
            or not isinstance(comparison["predictions"], dict)
            or not isinstance(comparison["errors"], dict)
            or set(comparison["predictions"]) != set(comparison["errors"])
            or ("confidences" in comparison and (
                not isinstance(comparison["confidences"], dict)
                or set(comparison["confidences"]) != set(comparison["predictions"])
                or any(value is not None and not _finite_number(value, 0, 1)
                       for value in comparison["confidences"].values())))
            or ("comparison_counts" in comparison and (
                not isinstance(comparison["comparison_counts"], dict)
                or set(comparison["comparison_counts"]) != set(comparison["predictions"])
                or any(type(value) is not int or value < 0 for value in comparison["comparison_counts"].values())))
            or not set(comparison["predictions"]).issubset(PERSISTED_LEARNING_MODELS)):
        _LOGGER.warning("Discarding invalid Peak comparison diagnostics")
        return None
    values = [comparison["actual_peak"], *comparison["predictions"].values(), *comparison["errors"].values()]
    if any(not _finite_number(value, -100, 100) for value in values):
        _LOGGER.warning("Discarding invalid Peak comparison values")
        return None
    comparison = dict(comparison)
    _restore_hybrid_summary(comparison)
    if comparison.get("off_learning_source") != "long_term" or comparison.get("off_model") not in ("hybrid", "runtime"):
        comparison.pop("off_learning_source", None)
    for key in ("off_at", "peak_at", "completed_at"):
        if key in comparison and comparison[key] is not None and not _valid_wall_time(comparison[key]):
            comparison.pop(key)
    return comparison


def decode_state(
    data: Any, default_target: float = DEFAULT_HOME_TEMPERATURE, *,
    home_temperature: float = DEFAULT_HOME_TEMPERATURE, away_temperature: float = 18.0,
) -> dict[str, Any]:
    """Reject malformed saved intent as a whole rather than restoring partial HEAT."""
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported runtime storage schema")
    target = data.get("target")
    faults = data.get("faults")
    # Migrate legacy active-control switch into the new AUTO HVAC mode.
    mode = data.get("mode")
    legacy_auto_control = data.get("auto_control", False)
    if not isinstance(legacy_auto_control, bool):
        raise ValueError("Invalid legacy auto-control state")
    if mode == "heat" and legacy_auto_control:
        mode = "auto"
    preset = data.get("preset", "home")
    prediction_mode = data.get("prediction_mode", DEFAULT_PREDICTION_MODE)
    prediction_on = data.get("prediction_on")
    if prediction_on is None:
        prediction_on = prediction_mode != "eco"
    comparison = _decode_peak_comparison(data.get("last_peak_comparison"))
    preset_temperature = data.get("preset_temperature")
    if (isinstance(target, bool) or not isinstance(target, (int, float))
            or not isfinite(target) or not MIN_TARGET <= target <= MAX_TARGET
            or mode not in ("off", "heat", "auto")
            or not isinstance(faults, list)
            or preset not in ("home", "away")
            or prediction_mode not in PREDICTION_MODES
            or not isinstance(prediction_on, bool)
            or (preset_temperature is not None and (
                isinstance(preset_temperature, bool)
                or not isinstance(preset_temperature, (int, float))
                or not isfinite(preset_temperature)
                or not MIN_TARGET <= preset_temperature <= MAX_TARGET
            ))
            or any(not isinstance(f, str) or f not in LATCHED_FAULTS for f in faults)):
        raise ValueError("Invalid saved runtime state")
    configured_preset_temperature = home_temperature if preset == "home" else away_temperature
    if preset_temperature is not None and target == preset_temperature:
        target = configured_preset_temperature
    prediction_errors = _decode_prediction_errors(data.get("prediction_errors"))
    if data.get("prediction_errors") is None and comparison is not None and comparison.get("sunrise_saving") is not True:
        # Use the one durable legacy outcome immediately; older stores retained no error history.
        for model, error in comparison["errors"].items():
            prediction_errors[model].append(float(error))
    last_temperature, last_temperature_at = _decode_last_temperature(data)
    return {
        "schema_version": 1, "target": float(target), "mode": mode,
        "additive_feedback": _decode_residual_feedback(data.get("additive_feedback")),
        "hybrid_feedback": {**_decode_residual_feedback(data.get("hybrid_feedback")), "bias": 0.0},
        "preset": preset, "preset_temperature": configured_preset_temperature,
        "prediction_on": prediction_on,
        "prediction_mode": prediction_mode,
        # Older snapshots default to the regular band. Related: runtime.py.
        # Ignore retired clock fields but retain the daylight preference. Related: runtime.py.
        "sunrise_enabled": data.get("sunrise_enabled") is True,
        "automatic_saving": data.get("automatic_saving") is True,
        "last_peak_comparison": comparison,
        "last_cooling_prediction": _decode_cooling_prediction(data.get("last_cooling_prediction")),
        "prediction_bias": _decode_prediction_bias(data.get("prediction_bias")),
        "prediction_errors": prediction_errors,
        "last_off_prediction": _decode_off_prediction(data.get("last_off_prediction")),
        "last_temperature": last_temperature,
        "last_temperature_at": last_temperature_at,
        "operating_state": _decode_operating_state(data.get("operating_state")),
        "learning_reset_pending": data.get("learning_reset_pending") is True,
        # Only completed comparisons survive reload. Related: departure_cooling.py.
        "departure_time": _decode_sunrise_time(data.get("departure_time")) or "00:00:00",
        "departure_history": data.get("departure_history"),
        "departure_state": restored_departure_state(data.get("departure_state")),
        # Optional diagnostic state cannot invalidate thermostat intent. Related: natural_cooling.py, runtime.py.
        "natural_cooling": NaturalCooling(data.get("natural_cooling")).snapshot(),
        # Older snapshots have no recorded AUTO origin; related: runtime.py, controller.py.
        "auto_external_override": (mode == "off" and "external_override" in faults
                                   and data.get("auto_external_override") is True),
        "external_override_recovery": (
            _decode_external_override_recovery(data.get("external_override_recovery"))
            if mode == "off" and "external_override" in faults else None
        ),
        "faults": faults[:],
    }


# Restore schedule options independently of thermostat intent; related: runtime.py, time.py.
def _decode_sunrise_time(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            parsed = time.fromisoformat(value)
            if parsed.tzinfo is None:
                return parsed.isoformat()
        except ValueError:
            pass
    return None


class RuntimeStore:
    """Keep thermostat intent separate from learned thermal data."""

    def __init__(self, hass, entry_id: str) -> None:
        from homeassistant.helpers.storage import Store

        self._store = Store(hass, 1, f"{DOMAIN}.{entry_id}.runtime", atomic_writes=True)
        self._last: dict[str, Any] | None = None
        self.is_new = False

    async def load(
        self, *, default_target: float = DEFAULT_HOME_TEMPERATURE,
        home_temperature: float = DEFAULT_HOME_TEMPERATURE, away_temperature: float = 18.0,
    ) -> dict[str, Any]:
        """Start OFF when no valid persisted state is available."""
        # Only missing storage identifies a first setup. See runtime.py.
        self.is_new = False
        default = {
            "schema_version": 1, "target": default_target, "mode": "off",
            "preset": "home", "preset_temperature": home_temperature, "faults": [],
            # New switches start OFF until enough learning is available. Related: switch.py.
            "prediction_on": False,
            "prediction_mode": DEFAULT_PREDICTION_MODE,
            "sunrise_enabled": False, "automatic_saving": False,
            "prediction_bias": {model: 0.0 for model in PERSISTED_LEARNING_MODELS},
            "prediction_errors": {model: [] for model in PERSISTED_LEARNING_MODELS},
        }
        try:
            data = await self._store.async_load()
            self.is_new = data is None
            return default if data is None else decode_state(
                data, default_target, home_temperature=home_temperature,
                away_temperature=away_temperature,
            )
        except Exception as err:
            _LOGGER.warning("Runtime storage could not be restored (%s); starting OFF", type(err).__name__)
            return default

    def schedule(self, data: dict[str, Any]) -> None:
        """Write only changed intent, never sensor measurements or monotonic clocks."""
        if data != self._last:
            self._last = data
            self._store.async_delay_save(lambda: data, 0)

    async def save(self, data: dict[str, Any]) -> None:
        """Flush the latest intent at a lifecycle boundary."""
        await self._store.async_save(data)
        self._last = data

    async def remove(self) -> None:
        """Remove this entry's runtime state after entry removal."""
        await self._store.async_remove()

    async def save_reset_state(self, data: dict[str, Any]) -> None:
        """Verify the reset marker reached storage before advancing; related: runtime.py."""
        await self._store.async_save(data)
        restored = await self._store.async_load()
        if not isinstance(restored, dict) or restored.get("learning_reset_pending") is not data["learning_reset_pending"]:
            raise OSError("Learning reset state could not be saved")
        self._last = data


class ThermalLearningStore:
    """Persist learned aggregates separately from the thermostat's runtime intent."""

    def __init__(self, hass, entry_id: str) -> None:
        from homeassistant.helpers.storage import Store

        self._store = Store(hass, 1, f"{DOMAIN}.{entry_id}.learning")
        self._last: dict[str, Any] | None = None

    async def load(self) -> Any:
        """Load the entry's independent learned thermal model."""
        return await self._store.async_load()

    def schedule(self, data: dict[str, Any]) -> None:
        """Debounce aggregate writes after accepted or rejected completed cycles."""
        if data != self._last:
            self._last = data
            self._store.async_delay_save(lambda: data, 5)

    async def save(self, data: dict[str, Any]) -> None:
        """Flush the latest learned aggregates at an entry lifecycle boundary."""
        await self._store.async_save(data)
        self._last = data

    async def remove(self) -> None:
        """Cancel delayed writes and delete this entry's learned model."""
        await self._store.async_remove()
        self._last = None
