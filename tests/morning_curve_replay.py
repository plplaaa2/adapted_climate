"""Compare V6–V10 curve fallback policies against the unchanged V0–V5 run.

python -B -m tests.morning_curve_replay LEARNING PREDICTION --output NEW_DIRECTORY
Related: morning_optimization_replay.py, curve_api.py, start_learning.py, curve_memory.py.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from statistics import mean, quantiles

from custom_components.adaptive_floor_heating.start_learning import cooling_bins
from tests import morning_optimization_replay as base

NEW = tuple(f"V{i}" for i in range(6, 11))
ALL = base.VERSIONS + NEW
stamp = base.stamp


# Learn a weight separately for each time bin, without joining future measurements.
# Related: start_learning.py, outdoor_learning.py and tests/morning_optimization_replay.py.
def weight(version, count):
    if version == "V6" or count < 3:
        return 0.
    if version == "V7":
        return 1.
    return .3 if count < 6 else .5 if count < 10 else .7 if count < 20 else .9


def mix(version, rows, outdoor, *, common=None):
    """Rows are chronological pairs of value and outdoor temperature."""
    if common is None:
        if len(rows) < 3:
            return None
        common = mean(x for x, _ in rows)
    selected = [x for x, temp in rows if temp is not None and abs(temp - outdoor) <= 5]
    w = weight(version, len(selected))
    if w and version in ("V9", "V10"):
        # Compare one-step-ahead MAE over paired prior outcomes, never in-sample error.
        errors, local, pool = [], [], []
        for x, temp in rows:
            if temp is not None and abs(temp - outdoor) <= 5:
                if len(local) >= 3:
                    errors.append((abs(mean(pool) - x), abs(mean(local) - x)))
                local.append(x)
            pool.append(x)
        if len(errors) >= 3:
            common_mae, local_mae = map(mean, zip(*errors))
            w *= min(1., (common_mae + .01) / (local_mae + .01))
    return (common + w * (mean(selected) - common) if w else common, w, len(selected))


def prefix(rows):
    for i, b in enumerate(rows):
        if b["index"] != i or not isfinite(b["delta"]):
            break
        yield i, b["delta"]


def frozen(events, cutoff):
    # A confirmed forecast may supply a prior common shape only after generation.
    candidates = [e["data"] for e in events if e["kind"] == "cooling_prediction"
                  and e["at"] < cutoff and e["data"]["generated_at"] < cutoff
                  and e["data"].get("status") == "ready"]
    if not candidates:
        return {}
    pts = max(candidates, key=lambda g: g["generated_at"])["trajectory"]
    result = {}
    for i, ((t, a), (u, b)) in enumerate(zip(pts, pts[1:])):
        if t != 5 * i or u - t != 5 or not isfinite(b-a):
            break
        result[i] = b - a
    return result


# Rebuild only the committed Current bins visible before ON. Never use final export
# curves for historical decisions. Related: curve_storage.py, curve_memory.py.
def collect(cycles, rows, events, start, target):
    prior = sorted((c for c in cycles if c.get("ended_at") and stamp(c["ended_at"]) < start
                    and c.get("accepted") and not c.get("manual_excluded") and c["preset"] == "home"),
                   key=lambda c: stamp(c["ended_at"]))
    warm = {c["id"]: c for c in prior if c["curve_type"] in base.WARM}
    h_by_id = {h["cycle_id"]: h for h in rows}
    on, cooling = defaultdict(list), defaultdict(list)
    current, heating = {}, []
    for c in prior:
        if c["curve_type"] == "COOLING":
            data = c["analysis"].get("learning") or {}
            if data.get("applied"):
                for b in (data.get("after") or {}).get("current", []):
                    current[b["index"]] = b
            w = warm.get(c["id"])
            if not w or w.get("control_learning_hold") or h_by_id.get(c["id"], {}).get("sunrise_saving"):
                continue
            for i, delta in prefix(c["buckets"]):
                cooling[i].append((delta, w.get("outdoor_mean")))
        elif (c["curve_type"] in base.WARM and not c.get("control_learning_hold")
              and not h_by_id.get(c["id"], {}).get("sunrise_saving")
              and c.get("peak_at") and c.get("off_at") and c.get("heating_duration_minutes")
              and c["start_temperature"] is not None and c["off_temperature"] is not None
              and c["peak_temperature"] is not None):
            lag = (stamp(c["peak_at"]) - stamp(c["off_at"])) / 60
            gain = c["peak_temperature"] - c["start_temperature"]
            if lag < 0 or gain <= 0:
                continue
            run = c["heating_duration_minutes"]
            weather = c.get("outdoor_mean")
            heating.append((run, gain/run, c["peak_temperature"]-c["off_temperature"], lag, weather))
            rise = 0
            for i, delta in prefix(c["buckets"]):
                if (i+1)*5 > run + 1e-5:
                    break
                rise += delta
                on[i].append((rise, weather))

    tails = []
    for h in rows:
        s = base.segment(h)
        if (h["target_temperature"] != target or not h.get("cooling_eligible", True)
                or not s.get("ended_at") or stamp(s["ended_at"]) >= start
                or not h.get("ended_at") or stamp(h["ended_at"]) >= start):
            continue
        kept = []
        for b in s["samples"]:
            if (abs(b["seconds"]-300*len(kept)) > 30 or stamp(s["started_at"])+b["seconds"] >= start
                    or (kept and not 270 <= b["seconds"]-kept[-1]["seconds"] <= 330)):
                break
            kept.append(b)
        tails.append(dict(h, below_target_cooling=dict(s, samples=kept)))
    tails.sort(key=lambda h: stamp(base.segment(h)["ended_at"]))
    common = frozen(events, start)
    source = "frozen" if common else "historical_current"
    if not common:
        for i in range(len(current)):
            if i not in current or current[i]["samples"] < 3:
                break
            common[i] = current[i]["delta"]
    return heating, on, common, cooling, cooling_bins(tails), source, tails


@dataclass
class Model:
    heating: list
    on: dict
    upper: dict
    lower: dict
    source: str
    gain: float
    lag: float
    residual: float
    minimum: float
    maximum: float
    survival: list


# Preserve the first approach to the ON threshold even when later readings rebound.
# Censored tails cannot prove survival past their last report. Related: start_learning.py.
def first_passages(tails, q):
    records, nearby = [], []
    for h in tails:
        s = base.segment(h)
        if not h.get("completed") or h.get("possible_solar_gain") or h.get("exclusion_reason"):
            continue
        if h["preset"] != "home" or not s["samples"]:
            continue
        first = s["samples"][0]
        for v in s["samples"]:
            hit = v["temperature"] <= q.floor + base.START_MARGIN + 1e-5
            if hit:
                break
        pair = (v["seconds"]/60, hit)
        records.append(pair)
        temp = first.get("outdoor_temperature")
        if temp is not None and abs(temp-q.outdoor) <= 5:
            nearby.append(pair)
    return nearby if len(nearby) >= 3 else records


# Filter only the training copies for this cutoff. Related: tests/morning_replay.py.
# Outer Tukey fences with a minimum width avoid deleting routine sensor steps at IQR=0.
def outliers(values, width):
    if len(values) < 8:
        return set()
    lo, _, hi = quantiles(values, n=4, method="inclusive")
    margin = max(width, 3 * (hi-lo))
    return {i for i, x in enumerate(values) if x < lo-margin-1e-5 or x > hi+margin+1e-5}


def trim_training(training):
    heating, on, common, cooling, tails, source, traces = training
    removed = []

    def bins(raw, label):
        result = {}
        for index, rows in raw.items():
            bad = outliers([x for x, _ in rows], .2)
            result[index] = [r for j, r in enumerate(rows) if j not in bad]
            removed.extend(dict(stage=label, minutes=(index+1)*5, value=rows[j][0],
                                samples=len(rows)) for j in sorted(bad))
        return result

    rejected = set()
    for j, name, width in ((1, "rise_per_minute", .005), (2, "residual", .2), (3, "lag", 30)):
        for i in sorted(outliers([r[j] for r in heating], width)):
            rejected.add(i)
            removed.append(dict(stage=name, minutes=heating[i][0], value=heating[i][j],
                                samples=len(heating)))
    # Do not invert already-aggregated historical Current/frozen values or edit outcome labels.
    return ([r for i, r in enumerate(heating) if i not in rejected], bins(on, "on"), common,
            bins(cooling, "cooling"), bins(tails, "below"), source, traces), removed


def build(version, training, q):
    heating, on, common, cooling, tails, source, traces = training
    nearby = [r for r in heating if abs(r[0]-q.run) <= max(5, .2*q.run)]
    if len(heating) < 3 or not common:
        return None

    def field(i):
        return mix(version, [(r[i], r[-1]) for r in nearby], q.outdoor)[0] if len(nearby) >= 3 else None

    def combine(bins):
        result = {}
        for i in range(len(bins)):
            v = mix(version, bins.get(i, []), q.outdoor)
            if v is None:
                break
            result[i] = v
        return result

    upper = {i: mix(version, cooling.get(i, []), q.outdoor, common=delta)
             for i, delta in common.items()}
    return Model(heating, combine(on), upper, combine(tails), source,
                 field(1), field(3), field(2), min(r[0] for r in heating), max(r[0] for r in heating),
                 first_passages(traces, q))


# After crossing the setpoint use independent below-target bins. Stop at the first gap.
# Related: departure_cooling.py, tests/morning_replay.py.
def cool(model, peak, minutes, target, speed=1.):
    remaining, value, stage, i = max(0., minutes), peak, "upper" if peak > target else "lower", 0
    steps, points = [], [(0., peak)]
    while remaining > 1e-7:
        bins = model.upper if stage == "upper" else model.lower
        row = bins.get(i)
        if row is None:
            return None
        delta, w, count = row
        span = min(5., remaining)
        change = speed * delta * span / 5
        steps.append((stage, i, w, count))
        if stage == "upper" and value + change <= target:
            span *= (target - value) / change
            value, stage, i = target, "lower", 0
        else:
            value += change
            i += 1
        remaining -= span
        points.append((minutes - remaining, value))
    return dict(end=value, low=min(v for _, v in points), steps=steps, points=points)


def at_stop(q, model, version, run, speed, extra=0.):
    # Pre-OFF checks use only the ON prefix and the candidate's duration neighborhood.
    duration = run - extra / model.gain
    now = q.temperatures.get(duration)
    if now is None and abs(duration - q.run) < 1e-6:
        now = q.temperatures.get(q.run)
    if now is None:
        return None
    if duration < q.run - 1e-6:
        near = [r for r in model.heating if abs(r[0]-duration) <= max(5, .2*duration)]
        if len(near) < 3:
            return None
        lag, residual = [mix(version, [(r[i], r[-1]) for r in near], q.outdoor)[0] for i in (3, 2)]
    else:
        if model.lag is None:
            return None
        lag, residual = model.lag, model.residual
    # The common ON rise acts as a reference. Shrink the live deviation by half.
    observed = now - q.start
    ref = model.on.get(int(duration / 5) - 1)
    if ref:
        observed = (observed + ref[0]) / 2
    peak = max(now, q.start + observed + residual) + extra
    result = cool(model, peak, q.horizon - run - lag, q.target, speed)
    if result is None:
        return None
    points = [(t, x) for t, x in q.temperatures.items() if t <= duration + 1e-6]
    if extra:
        points.append((run, now))
    if run + lag > q.horizon:
        fraction = (q.horizon - run) / lag
        result["end"] = result["low"] = now + (peak - now)*fraction
        points.append((q.horizon, result["end"]))
    else:
        points.extend((run + lag + t, x) for t, x in result["points"])
    return dict(minutes=run, peak=peak, lag=lag, low=result["low"], end=result["end"],
                trace=points, steps=result["steps"], extra=extra)


# Evaluate the full range of previous peak lags. Do not assume that shortening the
# run buys a longer plateau. Related: departure_cooling.py and predictive_off_control.py.
def exposure(q, m, plan, speed):
    values = []
    for _, _, _, lag, _ in m.heating:
        minutes = q.horizon - plan["minutes"] - lag
        test = cool(m, plan["peak"], minutes, q.target, speed)
        if test is None:
            continue
        crossing = next((t for t, v in test["points"] if v <= q.target), None)
        if crossing is None:
            values.append(0.)
            continue
        needed = (minutes-crossing)*speed
        known = [hit and elapsed <= needed for elapsed, hit in m.survival
                 if hit or elapsed >= needed]
        if len(known) >= 3:
            values.append(mean(known))
    if len(values) < max(3, .75*len(m.heating)):
        return None
    return mean(values)


# V6–V9 have the same early-stop objective. Only V10 can buy extra heat.
# Related: tests/morning_optimization_replay.py and predictive_off_control.py.
def decide(q, m, version, speed=1.):
    if not m:
        return None, None, "no_history"
    reference = at_stop(q, m, version, q.run, speed)
    for t, temp in sorted(q.temperatures.items()):
        if not max(m.minimum, q.minimum, q.learned) <= t < q.run - 1/60 or t > m.maximum:
            continue
        if t-5 not in q.temperatures or temp < q.temperatures[t-5] - 1e-5 or temp < q.floor + .05:
            continue
        candidate = at_stop(q, m, version, t, speed)
        if (candidate and candidate["peak"] >= q.target and candidate["low"] >= q.floor + .2
                and candidate["end"] <= q.target):
            if version == "V10":
                risk = exposure(q, m, candidate, speed)
                if risk is None or risk > .25:
                    continue
                candidate["exposure"] = risk
            return candidate, reference, "shorter"
    if not reference:
        return None, None, "gap"
    if version != "V10":
        return reference, reference, "hold"
    risk = exposure(q, m, reference, speed)
    reference["exposure"] = risk
    if risk is None or risk == 0:
        return reference, reference, "hold"
    options = [(q.run + risk*q.minimum, reference)]
    for tenth in (1, 2, 3):
        extra = tenth / 10
        t = q.run + extra/m.gain
        if (t > min(m.maximum, q.horizon, 120) or t-q.run >= q.minimum
                or max(reference["peak"], q.original or 0)+extra > q.normal+.300001):
            break
        option = at_stop(q, m, version, t, speed, extra)
        if option and option["low"] >= q.floor + .2 and option["end"] <= q.target:
            option["exposure"] = exposure(q, m, option, speed)
            if option["exposure"] is not None:
                options.append((t + q.minimum*option["exposure"], option))
    best = min(options, key=lambda p: p[0])[1]
    return best, reference, "longer" if best is not reference else "cost_hold"

# Score on the original V0–V5 thermal assumptions only where they exist.
# Keep decision forecasts and held-out measurements separate from paired scores.
def evaluate(q, m, version, response, speed):
    choice, ref, why = decide(q, m, version, speed)
    t = choice["minutes"] if choice else q.run
    row = dict(minutes=t, change=t-q.run, reason=why,
               reference=ref["end"] if ref else None, decision=choice,
               source=m.source if m else None,
               common_minutes=len(m.upper)*5 if m else 0,
               tail_minutes=len(m.lower)*5 if m else 0)
    if response:
        old = base.Response(**response)
        anchor = q.original if q.original is not None else q.start + old.gain*q.run
        p = anchor + old.gain*(t-q.run)
        points = base.path(old, q.start, t, p, q.target, q.horizon, readings=q.temperatures)
        row.update(base.metrics(points, q.target, q.floor), trace=points, peak=p)
        row["cost"] = t + q.minimum * row["risk"]
        row["sensitivity"] = [base.path(old, q.start, t, p, q.target, q.horizon, k,
                                        readings=q.temperatures)[-1][1] for k in (.8, 1.2)]
    return row


def audit(events, rows):
    """Validate frozen forecasts only after peak confirmation, outside OFF decisions."""
    result = []
    for e in events:
        if e["kind"] != "cooling_prediction":
            continue
        g = e["data"]
        for h in rows:
            deadline = (h.get("automatic_saving") or {}).get("deadline")
            if not deadline or not h.get("off_at") or not stamp(h["off_at"]) < g["peak_at"] < g["generated_at"] < deadline:
                continue
            pts = [(t, x) for t, x in base.samples(h) if 0 <= deadline-t <= 330]
            elapsed = (deadline - g["peak_at"])/60
            for (a, y), (b, z) in zip(g["trajectory"], g["trajectory"][1:]):
                if a <= elapsed <= b and pts and b > a:
                    value = g["temperature"] + y + (z-y)*(elapsed-a)/(b-a)
                    result.append(dict(day=str(base.local(deadline).date()), forecast=value,
                                       observed=pts[-1][1], minutes=elapsed))
                    break
    return result


def compare(learning, prediction, *, trim=False):
    result = base.run(learning, prediction)
    cycles = learning["cycles"]["rows"]
    sessions = sorted(learning["heating_holds"]["rows"], key=lambda h: stamp(h["started_at"]))
    events = prediction["operation_history"]["events"]
    by_start = {stamp(h["started_at"]): h for h in sessions}
    warm = {c["id"]: c for c in cycles if c["curve_type"] in base.WARM}
    cache = {}
    result["trim"] = trim
    result["excluded"] = {}
    for item in result["cases"]:
        start = item["start"]
        h = by_start[start]
        q = base.make_case(h, warm[h["cycle_id"]], item["deadline"])
        if start not in cache:
            cache[start] = collect(cycles, sessions, events, start, q.target)
            if trim:
                cache[start], removed = trim_training(cache[start])
                result["excluded"][item["day"]] = removed
        for version in NEW:
            m = build(version, cache[start], q)
            speed = 1.2 if item["group"].startswith("stress") else 1.
            item["models"][version] = evaluate(q, m, version, item["response"], speed)
    result["frozen_audit"] = audit(events, sessions)
    result["summary"] = summary(result["cases"])
    result["validation"] = validation(result["cases"])
    return result


# One 08:00 record per date. Score the archived run, never a changed counterfactual
# against the old outcome. Related: tests/morning_optimization_replay.py.
def validation(cases):
    def estimate(x, v):
        if v in NEW:
            return x["models"][v]["reference"]
        return x["models"]["V0"].get("end")

    result = []
    for groups, name in ((("workday", "virtual-08"), "08"), (("virtual-07",), "07"),
                         (("virtual-09",), "09")):
        cohort = [x for x in cases if x["group"] in groups]
        shared = [x for x in cohort if x["actual_end"] is not None and
                  all(estimate(x, v) is not None for v in ALL)]
        for v in ALL:
            valid = [x for x in cohort if estimate(x, v) is not None]
            measured = [x for x in valid if x["actual_end"] is not None]

            def mae(subset):
                return mean(abs(estimate(x, v)-x["actual_end"]) for x in subset) if subset else None

            result.append(dict(hour=name, version=v, days=len(cohort), available=len(valid),
                               measured=len(measured), mae=mae(measured),
                               shared=len(shared), shared_mae=mae(shared),
                               earlier_restart=sum(x["restarts"] > 0 for x in cohort),
                               shortened_before_restart=sum(x["restarts"] > 0 and
                                                            x["models"][v]["change"] < 0 for x in cohort),
                               shortened_before_floor=sum(x["floor_hit"] is not None and
                                                         x["models"][v]["change"] < 0 for x in cohort)))
    return result


def summary(cases):
    rows = base.summarize(cases)
    for group in sorted({x["group"] for x in cases}):
        cohort = [x for x in cases if x["group"] == group]
        paired = [x for x in cohort if x["response"]]
        for version in NEW:
            all_models = [x["models"][version] for x in cohort]
            valid = [x["models"][version] for x in paired]
            errors = [abs(x["actual_end"]-x["models"][version]["reference"]) for x in cohort
                      if not group.startswith("stress") and x["actual_end"] is not None
                      and x["models"][version]["reference"] is not None]
            def avg(values):
                return round(mean(values), 4) if values else None

            def metric(name):
                return avg([a[name] for a in valid])

            rows.append(dict(group=group, version=version, cases=len(cohort), supported=len(valid),
                             all_change=avg([a["change"] for a in all_models]),
                             all_minutes=avg([a["minutes"] for a in all_models]),
                             observed_pairs=len(errors), baseline_mae=avg(errors),
                             shorter=sum(a["change"]<0 for a in valid), longer=sum(a["change"]>0 for a in valid),
                             minutes=metric("minutes"), cost=metric("cost"), change=metric("change"),
                             at_risk=sum(a["risk"] for a in valid) if valid else None,
                             floor_risk=sum(a["floor_risk"] for a in valid) if valid else None,
                             in_band=sum(a["in_band"] for a in valid) if valid else None,
                             cold_minutes=metric("below_minutes"), excess=metric("excess_degree_minutes"),
                             slow_risk=sum(a["sensitivity"][0] <= x["floor"]+base.START_MARGIN
                                           for a, x in zip(valid, paired)) if valid else None,
                             fast_risk=sum(a["sensitivity"][1] <= x["floor"]+base.START_MARGIN
                                           for a, x in zip(valid, paired)) if valid else None))
    for row in rows:
        v = row["version"]
        models = [x["models"][v] for x in cases if x["group"] == row["group"]]
        row.update(reference_count=sum(m.get("reference", m.get("end")) is not None for m in models),
                   all_shorter=sum(m["change"] < 0 for m in models),
                   all_longer=sum(m["change"] > 0 for m in models))
    return sorted(rows, key=lambda r: (r["group"], ALL.index(r["version"])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("learning", type=Path)
    parser.add_argument("prediction", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trim", action="store_true", help="Exclude extreme historical training observations")
    args = parser.parse_args()
    raw = [p.read_bytes() for p in (args.learning, args.prediction)]
    result = compare(*(json.loads(b.decode("utf-8-sig")) for b in raw), trim=args.trim)
    result["sha256"] = [hashlib.sha256(b).hexdigest() for b in raw]
    daily = []
    for x in result["cases"]:
        for v, r in x["models"].items():
            choice = r.get("decision") or {}
            steps = choice.get("steps") or []
            daily.append(dict(day=x["day"], group=x["group"], version=v, observed=x["actual_end"],
                              quality=x["quality"], recorded_restarts=x["restarts"], reason=r["reason"],
                              minutes=r["minutes"], change=r["change"], source=r.get("source"),
                              reference=r.get("reference", x["models"]["V0"].get("end")),
                              decision_end=choice.get("end"), extra=choice.get("extra"),
                              decision_low=choice.get("low"), exposure=choice.get("exposure"),
                              common_minutes=r.get("common_minutes"), tail_minutes=r.get("tail_minutes"),
                              common_bins=sum(w == 0 for _, _, w, _ in steps),
                              local_bins=sum(w > 0 for _, _, w, _ in steps),
                              paired_end=r.get("end"), paired_risk=r.get("risk"), paired_cost=r.get("cost")))
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "scenarios.json").write_text(payload + "\n", encoding="utf-8")
    base.write_csv(args.output / "daily.csv", daily)
    base.write_csv(args.output / "comparison.csv", result["summary"])
    base.write_csv(args.output / "validation.csv", result["validation"])
    if args.trim:
        base.write_csv(args.output / "excluded.csv",
                       [dict(as_of=day, **r) for day, rows in result["excluded"].items() for r in rows])
    print(len(result["cases"]), "scenarios,", len(daily), "model evaluations")


if __name__ == "__main__":
    main()
