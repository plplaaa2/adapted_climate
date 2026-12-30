"""Offline, paired V0–V5 morning scenarios. No HA connection or writes to inputs.

Run python -B -m tests.morning_optimization_replay LEARNING PREDICTION --output NEW_DIRECTORY
Related: morning_replay.py, departure_cooling.py, predictive_off_control.py,
curve_storage.py and tests/components/adaptive_floor_heating/test_morning_optimization.py.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from statistics import mean, median

from custom_components.adaptive_floor_heating import departure_cooling as dc
from custom_components.adaptive_floor_heating.start_learning import cooling_bins
from tests.morning_replay import replay

KST = timezone(timedelta(hours=9))
START_MARGIN = .1  # Proxy for a predictive ON near the floor, not a thermostat setting.
VERSIONS = tuple(f"V{i}" for i in range(6))
WARM = ("WARM_HEATING", "PREDICTIVE_WARM_HEATING")


def stamp(s):
    if isinstance(s, (int, float)):
        return s
    d = datetime.fromisoformat(s)
    if not d.tzinfo:
        raise ValueError("An offset-aware timestamp is required")
    return d.timestamp()


def local(t):
    return datetime.fromtimestamp(t, KST)


def segment(h):
    return h.get("below_target_cooling") or {}


def samples(h):
    s = segment(h)
    return [(stamp(s["started_at"]) + v["seconds"], v["temperature"])
            for v in s.get("samples", [])]


def comparison(c):
    return (c.get("analysis") or {}).get("prediction_comparison") or {}


# Bound every training input by the previous completion, including the below-target tail.
# Related: curve_storage.py, start_learning.py and morning_replay.py.
def history(rows, warm, cold, cutoff):
    for h in rows:
        c, z = warm.get(h["cycle_id"]), cold.get(h["cycle_id"])
        s = segment(h)
        if (not c or not c.get("accepted") or c.get("manual_excluded")
                or c.get("control_learning_hold") or h.get("sunrise_saving")
                or h.get("possible_solar_gain") or not h.get("peak_confirmed")
                or h["preset"] != "home" or not h.get("cooling_eligible", True)
                or not h.get("completed") or h.get("exclusion_reason")
                or not z or not z.get("accepted") or z.get("manual_excluded")
                or z.get("end_reason") != "TARGET_REACHED"
                or not all(t and stamp(t) < cutoff for t in (
                    c.get("ended_at"), z.get("ended_at"), h.get("ended_at"), s.get("ended_at")))):
            continue
        off = stamp(h["off_at"])
        lag = (stamp(c["peak_at"]) - off) / 60
        reach = (stamp(s["started_at"]) - off) / 60
        drop = c["peak_temperature"] - h["target_temperature"]
        run = h["boiler_on_seconds"] / 60
        trace = samples(h)
        if not (0 <= lag < reach and run > 0 and drop > 0 and trace
                and 0 <= trace[0][0] - stamp(s["started_at"]) <= 30
                and all(t < cutoff for t, _ in trace)):
            continue
        pred = comparison(c).get("predictions", {}).get("curve")
        yield dict(h, start=c["start_temperature"], off=c["off_temperature"],
                   peak=c["peak_temperature"], lag=lag, outdoor=c.get("outdoor_mean"),
                   cooling={b["index"]: b["delta"] for b in z["buckets"]},
                   run=run, gain=(c["peak_temperature"] - c["start_temperature"]) / run,
                   high=drop / (reach - lag),
                   error=c["peak_temperature"] - pred if pred is not None else None)


@dataclass(frozen=True)
class Response:
    gain: float
    lag: float
    high: float
    low: float
    bias: float
    short: float
    long: float
    count: int
    tails: int
    errors: int


# Pool independent stages instead of requiring an uninterrupted six-hour matched hold.
# Related: departure_cooling.py and curve_learning.py. This is a research approximation.
def local_tail(rows, cutoff, outdoor, target):
    training = []
    for h in rows:
        s = segment(h)
        if (not s.get("ended_at") or stamp(s["ended_at"]) >= cutoff
                or not h.get("cooling_eligible", True) or h["target_temperature"] != target):
            continue
        prefix = []
        for v in s.get("samples", []):
            if (abs(v["seconds"] - len(prefix) * 300) > 30
                    or stamp(s["started_at"]) + v["seconds"] >= cutoff
                    or (prefix and not 270 <= v["seconds"] - prefix[-1]["seconds"] <= 330)):
                break
            prefix.append(v)
        training.append(dict(h, below_target_cooling=dict(s, samples=prefix)))
    bins = {i: [r for r in s if r[1] is not None and abs(r[1] - outdoor) <= 5]
            for i, s in cooling_bins(training).items()}
    return dc.forecast_remaining(bins, target, 0, 60)


def fit(peers, tail, target):
    errors = [r["error"] for r in peers if r["error"] is not None]
    if len(peers) < 3 or tail is None or tail.minimum >= target:
        return None
    bias = max(-.2, min(.2, median(errors))) if len(errors) >= 3 else 0
    return Response(median(r["gain"] for r in peers), median(r["lag"] for r in peers),
                    median(r["high"] for r in peers), (target - tail.minimum) / 60, bias,
                    min(r["run"] for r in peers), max(r["run"] for r in peers),
                    len(peers), tail.minimum_samples, len(errors))


# Evaluate the first pulse only. A restart is a risk flag, not a simulated boiler command.
# Related: predictive_off_control.py and tests/morning_replay.py.
def path(m, start, run, peak, target, horizon, rate=1.0, *, readings=None):
    lag = m.lag
    known = {k: v for k, v in (readings or {}).items() if k <= run}
    off_temp = known[max(known)] if known else start

    def temperature(t):
        if t <= run:
            return known.get(t, off_temp)
        if t < run + lag:
            return off_temp + (peak - off_temp) * (t - run) / lag
        elapsed = t - run - lag
        above = max(0, peak - target) / (m.high * rate)
        return peak - min(above, elapsed) * m.high * rate - max(0, elapsed - above) * m.low * rate

    times = sorted({0, *known, *range(5, ceil(horizon), 5), run, min(run + lag, horizon), horizon})
    return [(t, temperature(t)) for t in times if t <= horizon]


def metrics(points, target, floor):
    # Restart exposure starts after residual warming, not during the initial ON.
    top = max(range(len(points)), key=lambda i: points[i][1])
    end = points[-1][1]
    minutes = excess = 0.0
    for (a, x), (b, y) in zip(points, points[1:]):
        excess += (max(x - target, 0) + max(y - target, 0)) * (b - a) / 2
        if max(x, y) < floor:
            minutes += b - a
        elif min(x, y) < floor:
            minutes += (b - a) * (floor - min(x, y)) / abs(y - x)
    low = min(x for _, x in points[top:])
    return dict(end=end, risk=low <= floor + START_MARGIN + 1e-6, floor_risk=low <= floor + 1e-6,
                in_band=floor - 1e-6 <= end <= target + 1e-6,
                below_minutes=minutes, excess_degree_minutes=excess)


@dataclass(frozen=True)
class Case:
    start: float
    target: float
    floor: float
    normal: float
    outdoor: float
    run: float
    horizon: float
    minimum: float
    learned: float
    early: float
    original: float | None
    temperatures: dict


# V0 is a fixed recorded exposure. Earlier trial stops may only read the prefix available
# at that minute. Only extensions may use the original OFF forecast. Related: runtime.py.
def choose(version, case, model, peers):
    q, m = case, model
    if version == "V0" or not m:
        return q.run, "recorded" if version == "V0" else "insufficient"
    bound = max(q.minimum, q.learned, m.short, q.early if version == "V1" else 0)
    bias = m.bias if version == "V5" else 0

    def peak(t):
        return q.start + t * m.gain

    def endpoint(t, p):
        return path(m, q.start, t, p, q.target, q.horizon, readings=q.temperatures)[-1][1]

    # V1 changes only the review gate. Keep the complete-trajectory veto.
    for t, temp in sorted(q.temperatures.items()):
        if not bound <= t < q.run or t > m.long or temp < q.floor + .05:
            continue
        if t - 5 not in q.temperatures or temp < q.temperatures[t - 5] - 1e-5:
            continue
        if version == "V1":
            evidence = dc.last_run(peers, elapsed=t, planned=t, remaining=q.horizon - t,
                                   temperature=temp, start=q.start, outdoor=q.outdoor,
                                   floor=q.floor, peak=peak(t), peak_at=peak)
            if evidence and evidence["stop_now"] and q.target <= peak(t) <= q.normal:
                return t, "full_trace"
            continue
        p = peak(t)
        if p < q.target or p > q.normal + 1e-6:
            continue
        if endpoint(t, p) >= q.floor + .2:
            return t, "shorter"

    if version in ("V1", "V2") or q.original is None or q.run < bound:
        return q.run, "hold"
    if version == "V5" and m.errors < 3:
        return q.run, "few_errors"
    # Extra heating is never stacked and is bounded by both the nominal and live peak.
    limit = .2 if version == "V3" else .3
    base = q.original + bias
    if endpoint(q.run, base) >= q.floor + .2:
        return q.run, "enough"
    options = [(q.run, base)]
    for step in range(1, round(limit * 10) + 1):
        p = base + step / 10
        t = q.run + step / (10 * m.gain)
        if max(p, q.original + step / 10) > q.normal + limit + 1e-6 or t > min(q.horizon, m.long, 120):
            break
        options.append((t, p))
    if len(options) == 1:
        return q.run, "cap"
    if version == "V5":
        # Empirical risk over prior weather peers; price one potential minimum ON.
        def cost(item):
            t, p = item
            risk = mean(endpoint(t, p + r["error"] - bias) <= q.floor + START_MARGIN
                        for r in peers if r["error"] is not None)
            return t + q.minimum * risk
        chosen = min(options, key=cost)
    else:
        chosen = next((v for v in options if endpoint(*v) >= q.floor + .2), options[-1])
    return chosen[0], "longer" if chosen[0] > q.run else "cost_hold"

# Track segmented evidence and the actual OFF timestamp separately from model outputs.
# Related: curve_tracker.py, curve_storage.py, frontend/panel.js.
def observed(h, deadline, next_on):
    data = []
    for ts, value in samples(h):
        if ts > deadline or (next_on and ts >= next_on):
            break
        if not data and not 0 <= ts - stamp(segment(h)["started_at"]) <= 30:
            return None, "truncated"
        if data and not 0 < ts - data[-1][0] <= 330:
            break
        data.append((ts, value))
    if next_on and next_on < deadline:
        return None, "restart"
    if not data:
        return None, "missing"
    if deadline - data[-1][0] > 330:
        return None, "truncated"
    return data[-1][1], "observed"


def make_case(h, c, deadline):
    start, off = stamp(h["started_at"]), stamp(h["off_at"])
    pc = comparison(c)
    control = pc.get("off_control") or {}
    limits = control.get("reserved_runtime_shutdown_limits") or {}
    target = h["target_temperature"]
    base = c["start_temperature"]
    temps = {0: base}
    for b in c["buckets"]:
        minute = b["minutes"]
        if minute - 5 not in temps or start + minute * 60 >= off:
            break
        temps[minute] = round(temps[minute - 5] + b["delta"], 5)
    if c.get("off_temperature") is not None:
        temps[(off - start) / 60] = c["off_temperature"]
    return Case(base, target, target - h["cold_tolerance"], target + h["hot_tolerance"],
                h["outdoor_start"], (off - start) / 60, (deadline - start) / 60,
                limits["configured_minimum"],
                max(limits.get("minimum") or 0, limits.get("long_term_bracket_minimum") or 0),
                control.get("early_minimum_minutes") or limits["applied_minimum"],
                (pc.get("predictions") or {}).get("curve"), temps)


def recorder(prediction):
    cid = prediction["climate"]["entity_id"]
    result = []
    for row in prediction["recorder_history"]["records"][cid]:
        value = row.get("a", {}).get("current_temperature")
        if isinstance(value, (int, float)):
            result.append((row["lu"], value))
    return result


# Keep faster-cooling stress runs separate from calendar and measurement evidence.
# Related: tests/morning_replay.py and test_morning_optimization.py.
def score(version, q, m, peers):
    duration, reason = choose(version, q, m, peers)
    row = dict(minutes=duration, change=duration - q.run, reason=reason)
    if not m:
        return row
    # The archived OFF forecast anchors only the paired evaluation after decisions.
    anchor = q.original if q.original is not None else q.start + m.gain * q.run
    p = anchor + m.gain * (duration - q.run)
    trace = path(m, q.start, duration, p, q.target, q.horizon, readings=q.temperatures)
    row.update(metrics(trace, q.target, q.floor), peak=p, trace=trace)
    row["cost"] = duration + q.minimum * row["risk"]
    row["sensitivity"] = [path(m, q.start, duration, p, q.target, q.horizon, k,
                               readings=q.temperatures)[-1][1] for k in (.8, 1.2)]
    return row


def run(learning, prediction, hours=(7, 8, 9)):
    if learning["climate"]["entity_id"] != prediction["climate"]["entity_id"]:
        raise ValueError("Climate mismatch")
    rows = sorted(learning["heating_holds"]["rows"], key=lambda h: stamp(h["started_at"]))
    cycles = learning["cycles"]["rows"]
    warm = {c["id"]: c for c in cycles if c["curve_type"] in WARM}
    cold = {c["id"]: c for c in cycles if c["curve_type"] == "COOLING"}
    changes = recorder(prediction)
    events = [(e["at"], e["data"]["on"]) for e in prediction["operation_history"]["events"]
              if e["kind"] == "heater"]
    results, skipped, seen = [], Counter(), set()
    for i, h in enumerate(rows):
        start = stamp(h["started_at"])
        date = local(start)
        if date.hour >= max(hours) or date.date() in seen or h["preset"] != "home":
            continue
        seen.add(date.date())
        c = warm.get(h["cycle_id"])
        saving = h.get("automatic_saving") or {}
        actual = saving.get("deadline") if saving.get("kind") == "workday" else None
        if not c or c["manual_excluded"] or h["sunrise_saving"] or c["off_reason"] != "PREDICTIVE_STOP":
            skipped["unlinked_or_other_control"] += 1
            continue
        ctrl = comparison(c).get("off_control") or {}
        limits = ctrl.get("reserved_runtime_shutdown_limits") or {}
        if (not h.get("off_at") or h.get("outdoor_start") is None or c["start_temperature"] is None
                or any(limits.get(k) is None for k in ("configured_minimum", "applied_minimum"))):
            skipped["missing_plan"] += 1
            continue
        off = stamp(h["off_at"])
        next_on = stamp(rows[i + 1]["started_at"]) if i + 1 < len(rows) else None
        hist = list(history(rows, warm, cold, start))
        peers = [r for r in hist if r["outdoor"] is not None and abs(r["outdoor"] - h["outdoor_start"]) <= 5
                 and abs(r["start"] - c["start_temperature"]) <= .50001
                 and abs(r["target_temperature"] - h["target_temperature"]) < .01]
        tail = local_tail(rows, start, h["outdoor_start"], h["target_temperature"])
        m = fit(peers, tail, h["target_temperature"])
        deadlines = [(f"virtual-{hour:02}", date.replace(hour=hour, minute=0, second=0,
                                                        microsecond=0).timestamp()) for hour in hours]
        if actual:
            deadlines.insert(0, ("workday", actual))
        for group, deadline in deadlines:
            if deadline <= off or (group != "workday" and deadline == actual):
                continue
            q = make_case(h, c, deadline)
            endpoint, state = observed(h, deadline, next_on)
            restarts = sum(off < stamp(other["started_at"]) < deadline for other in rows[i+1:])
            verified = (any(abs(t - start) < 2 and on for t, on in events)
                        and any(abs(t - off) < 2 and not on for t, on in events)
                        and stamp(prediction["period"]["end"]) >= deadline)
            if verified:
                restarts = sum(off + 2 < t < deadline and on for t, on in events)
            hit = next((t for t, v in samples(h) if t <= deadline and (not next_on or t < next_on)
                        and v <= q.floor + 1e-5), None)
            item = dict(day=str(date.date()), group=group, start=start, off=off, deadline=deadline,
                        measured_on=list(q.temperatures.items()),
                        floor_hit=hit, kind=saving.get("kind"), early=q.early, minimum=q.minimum,
                        outside=q.outdoor, target=q.target, floor=q.floor, actual_peak=c["peak_temperature"],
                        actual_end=endpoint, quality=state, restarts=restarts, verified=verified,
                        original=q.original, evidence=len(peers), tails=tail.minimum_samples if tail else 0,
                        response=vars(m) if m else None, models={},
                        trace=[((t-start)/60, v) for t, v in samples(h)
                               if start <= t <= deadline and (not next_on or t < next_on)],
                        recorder=[((t-start)/60, v) for t, v in changes if start <= t <= deadline])
            item["models"] = {v: score(v, q, m, peers) for v in VERSIONS}
            results.append(item)
            if group == "workday":
                fast = replace(m, high=m.high * 1.2, low=m.low * 1.2) if m else None
                results.append(dict(item, group="stress-08",
                                    response=vars(fast) if fast else None,
                                    models={v: score(v, q, fast, peers) for v in VERSIONS}))
    return dict(cases=results, skipped=dict(skipped))


def summarize(cases):
    summary = []
    for group in sorted({x["group"] for x in cases}):
        all_rows = [x for x in cases if x["group"] == group]
        valid = [x for x in all_rows if x["response"]]
        errors = [abs(x["actual_end"] - x["models"]["V0"]["end"]) for x in valid
                  if x["actual_end"] is not None and not group.startswith("stress")]
        for version in VERSIONS:
            rows = [x["models"][version] for x in valid]

            def avg(key):
                return round(mean(r[key] for r in rows), 4) if rows else None

            def total(key):
                return sum(r[key] for r in rows) if rows else None

            full_change = mean(x["models"][version]["change"] for x in all_rows)
            summary.append(dict(group=group, version=version, cases=len(all_rows), supported=len(rows),
                                all_change=round(full_change, 4),
                                all_minutes=round(mean(x["models"][version]["minutes"] for x in all_rows), 4),
                                observed_pairs=len(errors), baseline_mae=round(mean(errors), 4) if errors else None,
                                shorter=sum(r["change"] < 0 for r in rows),
                                longer=sum(r["change"] > 0 for r in rows),
                                minutes=avg("minutes"), cost=avg("cost"), change=avg("change"),
                                at_risk=total("risk"), floor_risk=total("floor_risk"), in_band=total("in_band"),
                                cold_minutes=avg("below_minutes"), excess=avg("excess_degree_minutes"),
                                slow_risk=sum(r["sensitivity"][0] <= x["floor"] + START_MARGIN
                                              for r, x in zip(rows, valid)) if rows else None,
                                fast_risk=sum(r["sensitivity"][1] <= x["floor"] + START_MARGIN
                                              for r, x in zip(rows, valid)) if rows else None))
    return summary


# Export derived local results only. Related: tests/morning_replay.py.
def write_csv(path, rows):
    if not rows:
        return
    with path.open("x", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("learning", type=Path)
    parser.add_argument("prediction", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = [p.read_bytes() for p in (args.learning, args.prediction)]
    learning, prediction = [json.loads(b.decode("utf-8-sig")) for b in raw]
    result = run(learning, prediction)
    result["sha256"] = [hashlib.sha256(b).hexdigest() for b in raw]
    result["assumptions"] = dict(timezone="UTC+09:00", margin=START_MARGIN, virtual_hours=[7, 8, 9],
                                 faster_cooling=1.2, minimum_peers=3, max_weather_difference=5,
                                 additional_peak_limits=dict(V3=.2, V4=.3, V5=.3))
    result["summary"] = summarize(result["cases"])
    result["below"] = [replay(learning["heating_holds"]["rows"], minutes) for minutes in (30, 60, 120, 180)]
    detail = []
    for case in result["cases"]:
        for key, row in case["models"].items():
            detail.append(dict(day=case["day"], group=case["group"], version=key,
                               outdoor=case["outside"], original=case["original"],
                               peers=case["evidence"], tails=case["tails"], observed=case["actual_end"],
                               quality=case["quality"], restarts=case["restarts"], verified=case["verified"],
                               kind=case["kind"], model_supported=bool(case["response"]),
                               hit=local(case["floor_hit"]).isoformat() if case["floor_hit"] else None,
                               slow_end=row.get("sensitivity", [None, None])[0],
                               fast_end=row.get("sensitivity", [None, None])[1],
                               **{k: row.get(k) for k in ("minutes", "change", "reason", "peak", "end",
                                                         "risk", "floor_risk", "in_band", "below_minutes",
                                                         "excess_degree_minutes", "cost")}))
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "scenarios.json").write_text(payload + "\n", encoding="utf-8")
    write_csv(args.output / "comparison.csv", result["summary"])
    write_csv(args.output / "daily.csv", detail)
    for line in result["summary"]:
        print(line)


if __name__ == "__main__":
    main()
