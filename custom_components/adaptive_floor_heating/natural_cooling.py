"""Store passive pre-ON evidence only; related: runtime.py, storage.py, curve_storage.py, curve_api.py, frontend/panel.js.

These observations are never used as predictor inputs. Actual weather is retained for later comparisons within +/-5 C.
"""
from copy import deepcopy
from datetime import datetime
from math import isfinite

MAX_POINTS = 32
MAX_PENDING = 32


def finite(value):
    # Bound integers before float conversion so corrupt diagnostics cannot break intent restore.
    # Related: storage.py decode_state, test_natural_cooling.py.
    return type(value) in (int, float) and abs(value) < 1e12 and isfinite(value)


def valid_point(row):
    return (isinstance(row, dict) and set(row) == {"at", "temperature", "outdoor", "report_at", "outdoor_report_at"}
            and finite(row["at"]) and all(v is None or finite(v) for v in row.values()))


def valid_record(row):
    """Validate optional diagnostics independently of valid thermostat state; related: storage.py."""
    return (isinstance(row, dict) and row.get("version") == 1
            and isinstance(row.get("cycle_id"), str) and 0 < len(row["cycle_id"]) <= 128
            and finite(row.get("confirmed_at")) and finite(row.get("started_at"))
            and row["started_at"] == row["confirmed_at"] - 3600
            and type(row.get("start_hour")) is int and 12 <= row["start_hour"] <= 18
            and row.get("status") in ("complete", "incomplete")
            and isinstance(row.get("reasons"), list) and len(row["reasons"]) <= 8
            and all(isinstance(r, str) and len(r) <= 64 for r in row["reasons"])
            and isinstance(row.get("points"), list) and len(row["points"]) == 13
            and all(valid_point(p) and abs(p["at"] - (row["started_at"] + i * 300)) < .001
                    for i, p in enumerate(row["points"]))
            and all(row.get(k) is None or finite(row[k]) for k in ("target", "drop", "outdoor_mean"))
            and all(isinstance(row.get(k), str) and len(row[k]) <= 64 for k in ("mode", "preset", "start_reason"))
            and row.get("prediction_applied") is False and row.get("outdoor_radius_limit") == 5)


class NaturalCooling:
    """Bound rolling observations and retryable frozen ON records; related: runtime.py."""
    def __init__(self, state=None, *, restart=False):
        self.points = []
        self.off_since = None
        self.last_state = None
        self.last_transition = None
        self.pending = []
        if not isinstance(state, dict):
            return
        # Drop corrupt optional parts separately; never reinterpret missing reports as measured values.
        points = state.get("points")
        if (isinstance(points, list) and len(points) <= MAX_POINTS and all(valid_point(p) for p in points)
                and all(a["at"] < b["at"] for a, b in zip(points, points[1:]))):
            self.points = deepcopy(points)
        for key in ("off_since", "last_transition"):
            if finite(state.get(key)):
                setattr(self, key, state[key])
        if type(state.get("last_state")) is bool:
            self.last_state = state["last_state"]
        pending = state.get("pending")
        if isinstance(pending, list) and len(pending) <= MAX_PENDING:
            self.pending = [deepcopy(r) for r in pending if valid_record(r)]
        if restart:
            # Frozen records survive; unseen switch changes during downtime cannot prove continuous OFF.
            self.points.clear()
            self.off_since = self.last_state = self.last_transition = None

    def snapshot(self):
        return deepcopy(dict(points=self.points, off_since=self.off_since, last_state=self.last_state,
                             last_transition=self.last_transition, pending=self.pending))

    def observe(self, at, temperature, outdoor, report_at, outdoor_report_at, heater, *, post_heat=False):
        if self.points and at < self.points[-1]["at"]:
            self.points.clear()
            self.off_since = None
        if self.points and at - self.points[-1]["at"] > 330:
            # A restart or missing timer interval cannot prove continuous OFF observation.
            self.points.clear()
            self.off_since = None
        # Exclude all existing post-OFF observers, including residual, cooling tail and below-target cooling.
        # Related: runtime.py _natural_cooling_overlap and curve_tracker.py.
        if heater is not False or post_heat:
            self.off_since = None
            self.points.clear()
            return
        if self.off_since is None:
            self.off_since = at
        point = dict(at=at, temperature=temperature, outdoor=outdoor,
                     report_at=report_at, outdoor_report_at=outdoor_report_at)
        if valid_point(point):
            if self.points and self.points[-1]["at"] == at:
                self.points[-1] = point
            else:
                self.points.append(point)
            self.points = [p for p in self.points[-MAX_POINTS:] if p["at"] >= at - 4500]

    def transition(self, heater, at):
        if heater != self.last_state:
            self.last_transition = at
            self.last_state = heater
            if heater is False:
                self.off_since = at
            elif heater is not False:
                self.off_since = None
                self.points.clear()

    def freeze(self, cycle_id, at, zone, start_hour, mode, preset, start_reason, target, timeout):
        """Freeze a local confirmed ON, leaving control and the existing curve learner unchanged."""
        local = datetime.fromtimestamp(at, zone)
        window_start = local.replace(hour=start_hour, minute=0, second=0, microsecond=0).timestamp()
        if at < window_start or start_reason == "UNKNOWN" or mode not in ("auto", "heat"):
            return None
        if self.last_transition == at and self.last_state is True:
            return None
        start = at - 3600
        reasons = []
        # Only persist a complete eligible hour; keep legacy incomplete records readable via valid_record.
        # Related: runtime.py, curve_storage.py, frontend/panel.js.
        if start < window_start or self.off_since is None or self.off_since > start + .01:
            return None
        points=[]
        for i in range(13):
            tick = start + i * 300
            candidates = [p for p in self.points if p["at"] <= tick + .01]
            source = candidates[-1] if candidates else None
            point = dict(at=tick, temperature=None, outdoor=None, report_at=None, outdoor_report_at=None)
            if source and tick - source["at"] <= 330:
                point.update({k:v for k,v in source.items() if k != "at"})
                if (point["report_at"] is None or not 0 <= tick-point["report_at"] <= timeout):
                    point["temperature"] = None
                if (point["outdoor_report_at"] is None or not 0 <= tick-point["outdoor_report_at"] <= timeout):
                    point["outdoor"] = None
            points.append(point)
        temps = [p["temperature"] for p in points]
        if any(t is None for t in temps):
            return None
        if any(a is not None and b is not None and b > a + 1e-6 for a,b in zip(temps,temps[1:])):
            reasons.append("TEMPERATURE_REBOUND")
        weather = [p["outdoor"] for p in points]
        if any(t is None for t in weather):
            reasons.append("OUTDOOR_UNAVAILABLE")
        record = dict(version=1, cycle_id=cycle_id, started_at=start, confirmed_at=at,
                      start_hour=start_hour, mode=mode, preset=preset, start_reason=start_reason,
                      target=target, points=points, reasons=reasons, status="complete",
                      drop=temps[0]-temps[-1] if all(t is not None for t in temps) else None,
                      outdoor_mean=sum(weather)/13 if all(t is not None for t in weather) else None,
                      outdoor_radius_limit=5, prediction_applied=False)
        if valid_record(record) and not any(r["cycle_id"] == cycle_id for r in self.pending):
            self.pending.append(record)
            self.pending = self.pending[-MAX_PENDING:]
            return deepcopy(record)
        return None
