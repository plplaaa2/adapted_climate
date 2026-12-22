"""Isolate predictive ON evidence from OFF models. Related: curve_storage.py, runtime.py."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
import json
from math import exp, isfinite
from statistics import mean
from uuid import uuid4

from .outdoor_learning import outdoor_neighborhood, outdoor_weight


# Keep diagnostic history independent of training. Related: runtime.py, curve_tracker.py, curve_storage.py.
class StartTrace:
    """Bound the history attached to a confirmed AUTO start."""

    def __init__(self):
        self.context = self.trace_id = None
        self.last = self.forecast = self.request = None
        self.transitions = []

    def observe(self, row):
        context = (row["preset"], row["target"], row["threshold"], row["enabled"])
        if context != self.context and row["command"] != "pending":
            self.context = context
            self.trace_id = uuid4().hex
            self.transitions.clear()
            self.last = self.forecast = None
        row["trace_id"] = self.trace_id
        if row["command"] != "pending":
            self.request = row if row["command"] == "requested" else None
            if finite(row.get("predicted_minimum")):
                self.forecast = row
        # Keep state changes immediately and sample steady decisions every five minutes.
        fields = ("status", "reason", "command", "decision", "cooling_source", "cooling_basis")
        if (self.last and all(row.get(k) == self.last.get(k) for k in fields)
                and row["at"] - self.last["at"] < 300):
            return False
        self.last = row
        self.transitions.append(row)
        self.transitions = self.transitions[-12:]
        return True

    def confirmed(self, cycle_id, start_reason, at):
        if self.request is None:
            return None
        return deepcopy({
            "cycle_id": cycle_id, "trace_id": self.trace_id, "start_reason": start_reason,
            "confirmed_at": at, "request": self.request, "last_forecast": self.forecast,
            "confirmation_seconds": max(0, at - self.request["at"]),
            "decisions": self.transitions,
        })


def finite(value):
    return type(value) in (int, float) and isfinite(value)


# Measure the first minimum before a confirmed rebound, including residual heat.
# Related: curve_tracker.py, curve_types.py.
def start_result(baseline, minutes, buckets, request=None, started_at=None):
    record = {}
    if isinstance(request, dict) and finite(request.get("predicted_minimum")):
        record.update(request=request, confirmed_at=started_at)
    if not finite(baseline) or not finite(minutes) or minutes <= 0:
        return record
    values = [round(baseline, 4)]
    for index, delta in sorted(buckets):
        if index != len(values) - 1 or not finite(delta):
            return record
        values.append(round(values[-1] + delta, 4))
    if len(values) < 4:
        return record
    low = min(values)
    low_index = values.index(low)
    rebound = next((i for i in range(low_index + 1, len(values) - 2)
                    if min(values[i:i+3]) >= low + .1 - 1e-6), None)
    if rebound is None:
        return record
    lag = low_index * 5
    record.update(actual_minimum=low, delay_minutes=lag, rebound_minutes=rebound * 5,
                  minimum_phase="on" if lag <= minutes else "after_off",
                  rebound_phase="on" if rebound * 5 <= minutes else "after_off")
    if "request" in record:
        record["minimum_error"] = round(low - request["predicted_minimum"], 4)
        if finite(request.get("response_delay_minutes")):
            record["delay_error_minutes"] = lag - request["response_delay_minutes"]
        if finite(request.get("threshold")):
            record["lower_shortfall"] = max(0, round(request["threshold"] - low, 4))
    return record


# Only complete measured five-minute intervals contribute once per hold.
# Related: curve_types.py BelowTargetCooling, curve_storage.py.
def cooling_bins(holds):
    bins = defaultdict(list)
    for hold in holds:
        if (not hold.get("completed") or hold.get("preset") == "away"
                or hold.get("possible_solar_gain") or hold.get("exclusion_reason")):
            continue
        observation = hold.get("below_target_cooling") or {}
        if observation.get("end_reason") not in ("LOWER_REACHED", "NEXT_ON", "RELOAD_OR_SHUTDOWN", "COOLING_RISE"):
            continue
        samples = observation.get("samples") or []
        seen = set()
        for left, right in zip(samples, samples[1:]):
            # Historical saving holds must prove continuity up to the first rise.
            # Related: curve_tracker.py, curve_storage.py.
            if hold.get("sunrise_saving") and (
                    not hold.get("peak_confirmed") or not hold.get("cooling_eligible", True)
                    or not all(finite(row.get(key)) for row in (left, right) for key in ("seconds", "temperature"))
                    or abs(left["seconds"] - len(seen) * 300) > 30
                    or abs(right["seconds"] - left["seconds"] - 300) > 30
                    or right["temperature"] > left["temperature"] + 1e-6):
                break
            if not all(finite(row.get(key)) for row in (left, right) for key in ("seconds", "temperature")):
                continue
            seconds = left["seconds"]
            index = round(seconds / 300)
            duration = right["seconds"] - seconds
            if index in seen or seconds < 0 or abs(index * 300 - seconds) > 30 or abs(duration - 300) > 30:
                continue
            delta = (right["temperature"] - left["temperature"]) * 300 / duration
            if abs(delta) > 1:
                continue
            weather = [row.get("outdoor_temperature") for row in (left, right)]
            bins[index].append((delta, mean(weather) if all(map(finite, weather)) else None))
            seen.add(index)
    return dict(bins)


# Require local support in every bin and report the widest radius. Related: peak_prediction.py.
def below_prediction(bins, elapsed, delay, outdoor, *, peak_delta=None):
    if not finite(elapsed) or elapsed < 0 or not finite(delay) or delay <= 0:
        return None
    segments = []
    position = elapsed
    end = elapsed + delay
    while position < end - 1e-8:
        index = int(position / 5)
        rows = bins.get(index, ())
        if len(rows) < 3:
            return None
        stop = min(end, (index + 1) * 5)
        segments.append((rows, (stop - position) / 5))
        position = stop
    if not segments:
        return None
    common = local = low = local_low = 0.0
    radii, counts = [], []
    for rows, fraction in segments:
        common += mean(r[0] for r in rows) * fraction
        low = min(low, common)
        selection = {}
        peers = outdoor_neighborhood(rows, outdoor, lambda row: row[1], selection=selection)
        if peers:
            radii.append(selection["outdoor_radius"])
            counts.append(len(peers))
            # Match the OFF curve's weather weighting. Related: curve_learning.py.
            weights = [outdoor_weight(r[1], outdoor) for r in peers]
            local += sum(r[0] * w for r, w in zip(peers, weights)) / sum(weights) * fraction
            local_low = min(local_low, local)
    supported = len(radii) == len(segments)
    if peak_delta is not None:
        low = peak_delta
    correction = max(-.3, min(.3, local_low - low)) if supported else 0.0
    return {"cooling_source": "outdoor" if supported else "global",
            "cooling_basis": "peak" if peak_delta is not None else "below_target", "cooling_delta": min(0.0, low + correction),
            "common_delta": low, "outdoor_correction": correction,
            "outdoor_radius": max(radii) if supported else None,
            "minimum_samples": min(counts) if supported else min(len(rows) for rows, _ in segments)}


# Restore only retained evidence. Never infer ON timing from the legacy +0.2 C lag.
# Related: curve_storage.py and curve_history_query.py.
def load_starts(conn, *, backfill=False):
    records = []
    rows = conn.execute("""SELECT id,curve_type,start_temperature,
        COALESCE(heating_duration_minutes,(julianday(off_at)-julianday(started_at))*1440),ended_at,
        json_extract(analysis_json,'$.start_result') FROM cycles
        WHERE accepted=1 AND preset!='away' AND control_learning_hold IS NULL
        AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
        AND peak_at IS NOT NULL AND (analysis_json IS NULL OR json_valid(analysis_json))
        AND COALESCE(json_extract(analysis_json,'$.sunrise_saving'),0)=0
        ORDER BY ended_at DESC,rowid DESC LIMIT 200""").fetchall()
    for cycle_id, kind, baseline, minutes, ended, payload in rows:
        if not payload and backfill:
            buckets = conn.execute("""SELECT bucket_index,delta_c FROM cycle_buckets
                WHERE cycle_id=? AND curve_type=? ORDER BY bucket_index""", (cycle_id, kind))
            record = start_result(baseline, minutes, buckets)
            if record:
                conn.execute("""UPDATE cycles SET analysis_json=json_set(COALESCE(analysis_json,'{}'),'$.start_result',json(?))
                    WHERE id=? AND curve_type=?""", (json.dumps(record), cycle_id, kind))
        else:
            record = json.loads(payload) if isinstance(payload, str) and payload.startswith("{") else {}
        if isinstance(record, dict) and finite(record.get("delay_minutes")) and 0 <= record["delay_minutes"] <= 1440:
            records.append((datetime.fromisoformat(ended).timestamp(), record))
    return records


def start_summary(records):
    """Describe accepted comparisons without feeding errors back into control. Related: climate.py."""
    comparisons = [row for _, row in records if finite(row.get("minimum_error"))]
    by_source = {}
    for row in comparisons:
        request = row.get("request", {})
        source = request.get("cooling_basis", "peak") + "_" + request.get("cooling_source", "unknown")
        by_source.setdefault(source, []).append(abs(row["minimum_error"]))
    return {"delay_samples": len(records), "comparisons": len(comparisons),
            "by_source": {k: {"count": len(v), "mae": mean(v)} for k, v in by_source.items()},
            "delay_mae_minutes": (mean(abs(r["delay_error_minutes"]) for r in comparisons)
                                  if comparisons and all(finite(r.get("delay_error_minutes")) for r in comparisons)
                                  else None),
            "last": comparisons[0] if comparisons else None,
            "mae": mean(abs(row["minimum_error"]) for row in comparisons) if comparisons else None,
            "below_threshold": sum(row.get("lower_shortfall", 0) > 0 for row in comparisons)}


def start_delay(store, now):
    """Use recency alone and retain a one-bin floor. Related: runtime.py."""
    records = getattr(store, "start_records", ())
    if len(records) >= 3:
        weights = [exp(-max(0, now - stamp) / (30 * 86400)) for stamp, _ in records]
        total = sum(weights)
        if total:
            return max(5.0, sum(w * r["delay_minutes"] for w, (_, r) in zip(weights, records)) / total), "minimum"
    return store.model.response_delay_minutes("PREDICTIVE_WARM_HEATING"), "legacy"
