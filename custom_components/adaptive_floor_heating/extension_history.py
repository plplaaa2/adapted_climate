"""Bound optional extension evidence independently of control and learning.

Related: predictive_off_control.py, runtime.py, storage.py, curve_storage.py.
"""

from copy import deepcopy
from math import isfinite

MAX_REVIEWS = 256
NUMBER_FIELDS = {
    "at", "elapsed_minutes", "interval", "temperature", "target", "predicted_peak", "deficit",
    "report_at", "bucket", "previous_plan", "planned_minutes", "candidate_minutes", "granted_minutes",
    "deadline_before", "deadline_after", "curve_rise", "required_rise", "required_minutes",
    "peak_samples", "runtime_samples", "common_actual_rise", "common_expected_rise", "common_samples",
    "maximum_remaining_minutes", "departure_remaining_minutes", "sunrise_budget_remaining_minutes",
    "extension_minutes", "dynamic_extension_minutes", "common_extension_minutes", "original_planned_minutes",
    "inverse_extension_minutes",
    "temperature_report_at", "outdoor_temperature",
    "maximum_extension_minutes", "step_limit_minutes", "duration_remaining_minutes",
    "plan_change_dropped",
}
TEXT_FIELDS = {"status", "reason", "dynamic_reason", "path", "decision", "outdoor_status", "command", "limit_reason"}
EVIDENCE_FIELDS = {"forecast", "saving", "common", "plan_changes"}
REQUIRED = {"at", "elapsed_minutes", "interval", "status", "reason", "path", "decision"}


def _finite(value):
    return type(value) in (int, float) and abs(value) <= 1e12 and isfinite(value)


# Bound nested diagnostics without accepting arbitrary persisted objects. Related: storage.py, departure_cooling.py.
def valid_evidence(value, depth=0, budget=None):
    budget = [4096] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0 or depth > 7:
        return False
    if value is None or type(value) is bool:
        return True
    if type(value) in (int, float):
        return _finite(value)
    if isinstance(value, str):
        return len(value) <= 128
    if isinstance(value, (list, tuple)):
        return len(value) <= 32 and all(valid_evidence(v, depth+1, budget) for v in value)
    if isinstance(value, dict):
        return len(value) <= 48 and all(isinstance(k, str) and len(k) <= 64
            and valid_evidence(v, depth+1, budget) for k, v in value.items())
    return False


def copy_evidence(value):
    return deepcopy(value) if valid_evidence(value) else None


# Ignore sub-millisecond/model rounding drift only when deduplicating; retain the original recorded values.
# Related: start_learning.py, runtime.py.
def evidence_signature(value):
    if type(value) is float:
        return round(value, 3)
    if isinstance(value, dict):
        return {key: evidence_signature(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [evidence_signature(item) for item in value]
    return value


# Exclude recursive stop forecasts and retain bounded candidate comparisons. Related: runtime.py.
def plan_evidence(plan):
    if not isinstance(plan, dict):
        return None
    return copy_evidence({k: v for k, v in plan.items() if k != "stop_forecast"})


def saving_evidence(plan, reason=None):
    result = {k: v for k, v in plan.items() if k != "candidates"}
    if isinstance(plan.get("candidates"), list):
        result.update(candidates=plan["candidates"][:24], candidate_count=len(plan["candidates"]))
    result["review_reason"] = reason
    return copy_evidence(result)


def restored_plan_changes(value):
    if (not isinstance(value, list) or len(value) > 32 or not valid_evidence(value)
            or any(not isinstance(row, dict) or set(row) != {"at", "reason", "cycle_id", "before", "after"}
                   or not _finite(row["at"]) or row["at"] < 0
                   or not isinstance(row["reason"], str) or not row["reason"]
                   or row["cycle_id"] is not None and not isinstance(row["cycle_id"], str)
                   or any(row[k] is not None and not isinstance(row[k], dict) for k in ("before", "after"))
                   for row in value)):
        return None
    return deepcopy(value)


# Reject corrupt optional evidence without changing heater intent. Related: storage.py.
def valid_review(row):
    if (not isinstance(row, dict) or not REQUIRED <= row.keys()
            or not row.keys() <= NUMBER_FIELDS | TEXT_FIELDS | EVIDENCE_FIELDS | {"curve_points"}
            or not _finite(row.get("at")) or row["at"] < 0
            or not _finite(row.get("elapsed_minutes")) or row["elapsed_minutes"] < 0
            or type(row.get("interval")) is not int or not 0 <= row["interval"] <= 1e12
            or any(not isinstance(row.get(key), str) or not row[key] for key in ("reason", "decision"))
            or any(value is not None and not _finite(value) for key, value in row.items() if key in NUMBER_FIELDS)
            or any(value is not None and (not isinstance(value, str) or len(value) > 64)
                   for key, value in row.items() if key in TEXT_FIELDS)
            or row["status"] not in ("not_evaluated", "blocked", "applied")
            or row["path"] not in ("none", "dynamic", "common", "budget")):
        return False
    if any(not valid_evidence(row[key]) for key in EVIDENCE_FIELDS & row.keys()):
        return False
    points = row.get("curve_points", [])
    return (isinstance(points, list) and len(points) <= 4
            and all(isinstance(point, (list, tuple)) and len(point) == 2
                    and all(_finite(value) for value in point) for point in points))


def valid_extension_history(data):
    return (isinstance(data, dict)
            and data.keys() == {"version", "cycle_id", "started_at", "dropped", "reviews"}
            and type(data["version"]) is int and data["version"] == 1
            and isinstance(data["cycle_id"], str) and 0 < len(data["cycle_id"]) <= 128
            and _finite(data["started_at"]) and data["started_at"] >= 0
            and type(data["dropped"]) is int and 0 <= data["dropped"] <= 2147483647
            and isinstance(data["reviews"], list) and len(data["reviews"]) <= MAX_REVIEWS
            and all(valid_review(row) for row in data["reviews"]))


def restored_extension_history(data):
    return deepcopy(data) if valid_extension_history(data) else None


class ExtensionHistory:
    """Keep bounded cycle-local evidence; never supply inputs to the controller."""

    def __init__(self, data=None):
        self.data = restored_extension_history(data)

    def ensure(self, cycle_id, started_at):
        if self.data is None or self.data["cycle_id"] != cycle_id or self.data["started_at"] != started_at:
            self.data = {"version": 1, "cycle_id": cycle_id, "started_at": started_at,
                         "dropped": 0, "reviews": []}

    @staticmethod
    def _signature(row):
        # Timer drift is not a new report; target/gate transitions are useful evidence.
        keys = ("interval", "temperature_report_at", "report_at", "bucket", "status", "reason", "dynamic_reason", "path",
                "decision", "command", "target", "previous_plan", "planned_minutes", "granted_minutes")
        # Forecast interpolation alone is not a new review. Related: runtime.py, panel.js.
        return tuple(row.get(key) for key in keys) + tuple(evidence_signature(row.get(key))
            for key in ("common", "saving", "plan_changes"))

    def append(self, row):
        if not valid_review(row) or self.data is None:
            raise ValueError("Invalid optional extension review")
        # Keep actual attempts and reservation transitions, not pre-review polling.
        # Related: predictive_off_control.py, runtime.py, frontend/panel.js.
        if (row.get("status") == "not_evaluated" and not row.get("plan_changes")
                and row.get("command") != "off"):
            return False
        rows = self.data["reviews"]
        if rows and self._signature(rows[-1]) == self._signature(row):
            return False
        rows.append(deepcopy(row))
        if len(rows) > MAX_REVIEWS:
            rows.pop(0)
            self.data["dropped"] += 1
        return True

    def snapshot(self, cycle_id=None):
        if self.data is None or (cycle_id is not None and self.data["cycle_id"] != cycle_id):
            return None
        return deepcopy(self.data)
