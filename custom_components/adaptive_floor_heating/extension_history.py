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
}
TEXT_FIELDS = {"status", "reason", "dynamic_reason", "path", "decision", "outdoor_status", "command", "limit_reason"}
REQUIRED = {"at", "elapsed_minutes", "interval", "status", "reason", "path", "decision"}


def _finite(value):
    return type(value) in (int, float) and abs(value) <= 1e12 and isfinite(value)


# Reject corrupt optional evidence without changing heater intent. Related: storage.py.
def valid_review(row):
    if (not isinstance(row, dict) or not REQUIRED <= row.keys()
            or not row.keys() <= NUMBER_FIELDS | TEXT_FIELDS | {"curve_points"}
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
        return tuple(row.get(key) for key in keys)

    def append(self, row):
        if not valid_review(row) or self.data is None:
            raise ValueError("Invalid optional extension review")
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
