"""Offline V12–V15 and paired peak boosts. No device connection or input writes.

python -B -m tests.morning_boost_replay LEARNING PREDICTION --output NEW_DIRECTORY
Related: morning_guard_replay.py, morning_curve_replay.py, morning_optimization_replay.py.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path
from statistics import mean, median

from tests import morning_guard_replay as guard

cr, base, stamp = guard.cr, guard.base, guard.stamp
EPS = 1e-5
DOSES = (0., .2, .3)


def clip(x, low, high):
    return max(low, min(x, high))


def avg(values):
    return mean(values) if values else None


@dataclass(frozen=True)
class Peer:
    outdoor: float
    lag: float
    residual: float
    upper: float
    below: float | None
    first: float
    hit: bool
    trend: float | None


# Use only timestamped pre-ON slopes. A missing request must not import later telemetry.
# Related: curve_storage.py, morning_optimization_replay.history.
def slope(c, start):
    req = ((c.get("analysis") or {}).get("start_trace") or {}).get("request") or {}
    v = req.get("temperature_slope")
    if req.get("at") and 0 <= start-stamp(req["at"]) <= 300 and v is not None and isfinite(v):
        return max(0., -v)
    return None


def continuous(h, cutoff):
    segment = base.segment(h)
    if not segment.get("started_at"):
        return []
    start = stamp(segment["started_at"])
    points = []
    for t, temp in base.samples(h):
        if (t >= cutoff or abs(t-start-300*len(points)) > 30 or not isfinite(temp)
                or (points and not 270 <= t-points[-1][0] <= 330)):
            break
        points.append((t, temp))
    return points


# Keep the joint lag, residual, above-target loss and first-passage history of each
# earlier run. A censored trace can only establish what was actually observed.
# Related: morning_curve_replay.first_passages and trim_training.
def peers(sessions, warm, cutoff, target, floor):
    rows = []
    for h in sessions:
        z = base.segment(h)
        c = warm.get(h["cycle_id"])
        if (not c or not c.get("accepted") or c.get("manual_excluded") or c.get("control_learning_hold")
                or not h.get("peak_confirmed") or h.get("sunrise_saving") or h.get("possible_solar_gain")
                or h["preset"] != "home" or h["target_temperature"] != target
                or not h.get("cooling_eligible", True) or h.get("exclusion_reason") not in (None, "NEXT_ON")
                or not (h.get("completed") or h.get("exclusion_reason") == "NEXT_ON")
                or not all(at and stamp(at) < cutoff for at in (c.get("ended_at"), z.get("ended_at"),
                           c.get("peak_at"), h.get("off_at"), h.get("started_at")))
                or h.get("outdoor_start") is None or c.get("off_temperature") is None):
            continue
        trace = continuous(h, cutoff)
        height = c["peak_temperature"]-target
        if not trace or height < .2-EPS or abs(trace[0][1]-target) > .1+EPS:
            continue
        peak = stamp(c["peak_at"])
        lag = (peak-stamp(h["off_at"]))/60
        upper = (trace[0][0]-peak)/60
        if lag < 0 or upper <= 0:
            continue
        below = trace[0][1]-trace[12][1] if len(trace) > 12 else None
        for t, value in trace:
            hit = value <= floor + base.START_MARGIN + EPS
            if hit:
                break
        rows.append(Peer(h["outdoor_start"], lag, c["peak_temperature"]-c["off_temperature"],
                         upper/height, below, (t-trace[0][0])/60, hit,
                         slope(c, stamp(h["started_at"]))))
    bad = set()
    for key, width in (("upper", 30), ("lag", 30), ("residual", .2), ("below", .2)):
        pairs = [(i, getattr(r, key)) for i, r in enumerate(rows) if getattr(r, key) is not None]
        bad.update(pairs[j][0] for j in cr.outliers([v for _, v in pairs], width))
    return [r for i, r in enumerate(rows) if i not in bad]


# Fit two independent 60-minute losses against the inherited mixed curves.
# Weather adjustment is bounded, with a pooled fallback. Related: morning_curve_replay.mix.
def calibration(m, history, q, trend, adaptive):
    if len(history) < 3 or not m:
        return None
    local = [r for r in history if abs(r.outdoor-q.outdoor) <= 5]
    share = cr.weight("V8", len(local)) if adaptive else 0.

    def typical(field):
        pool = [getattr(r, field) for r in history if getattr(r, field) is not None]
        near = [getattr(r, field) for r in local if getattr(r, field) is not None]
        if len(pool) < 3:
            return None
        typical = median(pool)
        if len(near) >= 3:
            typical += share*(median(near)-typical)
        return typical

    per_degree, below = typical("upper"), typical("below")
    if per_degree is None or below is None:
        return None
    # Greater indoor-outdoor gradient and a recent rapid decline raise the reserve.
    gradient = (q.target-q.outdoor)/max(1., q.target-median(r.outdoor for r in history))
    relative = clip(gradient, .75, 1.5)
    typical_slope = typical("trend")
    if trend is not None and typical_slope and typical_slope > .02:
        relative = (relative + clip(trend/typical_slope, .75, 1.5))/2
    factor = 1 + (relative-1)*.5 if adaptive else 1.

    def scale(bins, wanted):
        if not all(i in bins for i in range(12)):
            return None
        loss = -sum(bins[i][0] for i in range(12))
        if loss <= EPS:
            return None
        return clip(wanted/loss, .65, 1.5)*factor

    high = scale(m.upper, 60/per_degree)
    low = scale(m.lower, max(0., below))
    if not high or not low:
        return None

    def adjust(bins, k):
        return {i: (d*k, w, n) for i, (d, w, n) in bins.items()}

    corrected = replace(m, upper=adjust(m.upper, high), lower=adjust(m.lower, low))
    return corrected, dict(high=high, lower_factor=low, factor=factor, per_degree=per_degree,
                           margin=.2+(factor-1)*.2, local=len(local), share=share)


# Pair each option with the very same past trajectories. If the unboosted arm
# lacks follow-up, discard that peer from every arm. Related: morning_guard_replay.py.
def risk_panel(q, history, cal, gain, speed, doses=DOSES):
    full, nearby = [], []
    for r in history:
        def remaining(extra):
            peak = q.temperatures[q.run] + r.residual + extra
            above = max(0., peak-q.target)*r.upper
            return (q.horizon-q.run-extra/gain-r.lag)*speed*cal["factor"]-above
        if not r.hit and remaining(0.) > r.first+EPS:
            continue
        hits = [int(r.hit and r.first <= remaining(u)+EPS) for u in doses]
        full.append(hits)
        if abs(r.outdoor-q.outdoor) <= 5:
            nearby.append(hits)
    if len(full) < 3:
        return [None]*len(doses), len(full)
    weight = cal["share"] if len(nearby) >= 3 else 0
    return [(1-weight)*mean(x[i] for x in full) +
            (weight*mean(x[i] for x in nearby) if weight else 0.) for i in range(len(doses))], len(full)


def options(q, model, history, trend, adaptive, speed, doses=DOSES):
    fitted = calibration(model, history, q, trend, adaptive)
    if (not fitted or not model.gain or model.gain <= 0 or q.run not in q.temperatures):
        return []
    m, cal = fitted
    if speed > 1:
        m = guard.faster(m)
    risks, support = risk_panel(q, history, cal, m.gain, speed, doses)
    choices = []
    for extra, risk in zip(doses, risks):
        run = q.run+extra/m.gain
        plan = cr.at_stop(q, m, "V10", run, 1., extra) if run <= q.horizon else None
        reason = "ok"
        if not plan or risk is None:
            reason = "gap"
        elif extra and (run > min(120., m.maximum) or run-q.run >= q.minimum or run > q.horizon):
            reason = "runtime"
        elif extra and max(plan["peak"], (q.original or 0)+extra) > q.normal+.3+EPS:
            reason = "peak_cap"
        elif extra and plan["end"] > q.target+EPS:
            reason = "above_target"
        choices.append(dict(extra=extra, minutes=run, risk=risk, support=support, reason=reason,
                            peak=plan["peak"] if plan else None, end=plan["end"] if plan else None,
                            low=plan["low"] if plan else None, **cal))
    return choices


# V14 uses the smallest useful boost. V15 prices one possible additional minimum
# run. A shorter plan must pass V11 first, with no hindsight from the actual OFF.
# Related: morning_guard_replay.trial, morning_curve_replay.decide.
def choose(version, q, choices):
    if not choices:
        return None
    ref = choices[0]
    if ref["reason"] != "ok":
        return ref
    valid = [r for r in choices[1:] if r["reason"] == "ok" and r["risk"] < ref["risk"]
             and r["low"] >= max(q.floor+r["margin"], ref["low"])-EPS]
    if version == "V14":
        if ref["risk"] < .25 and ref["low"] >= q.floor+ref["margin"]:
            return ref
        return next((r for r in valid if r["risk"] <= .25),
                    min([ref, *valid], key=lambda r: r["risk"]))
    return min([ref, *valid], key=lambda r: r["minutes"]+r["risk"]*q.minimum)


# V15 may only shorten at a V11-approved tick. Compare stopping now with waiting
# one more tick using purely prefix-based estimates. Related: morning_guard_replay.trial.
def economical_stop(prefix, trained, history, trend, speed, minimum):
    m = cr.build("V10", trained, prefix)
    if not m or not m.gain or not minimum:
        return False
    choices = options(replace(prefix, minimum=minimum), m, history, trend,
                      True, speed, (0., 5*m.gain))
    if not choices or any(r["risk"] is None or r["end"] is None for r in choices):
        return False
    now, wait = choices
    return (now["low"] > prefix.floor+base.START_MARGIN+EPS
            and now["risk"] <= .25 and (now["risk"]-wait["risk"])*minimum <= 5)


# Post-hoc time-shift sensitivity, independent of the strategy. Never use these
# endpoints during selection. Related: morning_optimization_replay.observed.
def evidence(item, h, following, warm):
    cutoff = item["deadline"]
    before = following if following and stamp(following["started_at"]) < cutoff else None
    limit = stamp(before["started_at"]) if before else cutoff
    trace = continuous(h, limit+.001)
    first = next((t for t, v in trace if v <= item["floor"]+base.START_MARGIN+EPS), None)
    known = bool(first or (trace and not before and cutoff-trace[-1][0] <= 330))
    nxt = warm.get(before["cycle_id"]) if before else None
    temp = nxt.get("start_temperature") if nxt else None
    aligned = bool(before and temp is not None and temp <= item["floor"]+base.START_MARGIN+EPS
                   and before["target_temperature"] == item["target"]
                   and before["start_reason"] in ("PREDICTIVE_START", "THRESHOLD_START") and first)
    return dict(known=known, hit=first is not None, hit_lead=(cutoff-first)/60 if first else None,
                restart=bool(item["restarts"]), aligned=aligned, restart_temp=temp,
                restart_lead=(cutoff-limit)/60 if before else None)


def shift(extra, gain, rate, factor, effect=1., speed=1.):
    return extra/gain + effect*extra*rate/(factor*speed)

# Use V11's early eligibility unchanged. All dose comparisons start at the recorded
# OFF and never revise an earlier decision. Related: morning_guard_replay.run.
def simulate(learning, prediction):
    prior, trials, _ = guard.run(learning, prediction, True)
    previous = {(r["day"], r["group"]): r for r in prior if r["version"] == "V11"}
    approved = defaultdict(list)
    for r in trials:
        if r["stop"]:
            approved[r["day"], r["group"]].append(r["minutes"])
    cases = base.run(learning, prediction)["cases"]
    cycles = learning["cycles"]["rows"]
    sessions = sorted(learning["heating_holds"]["rows"], key=lambda h: stamp(h["started_at"]))
    warm = {c["id"]: c for c in cycles if c["curve_type"] in base.WARM}
    by_start = {stamp(h["started_at"]): i for i, h in enumerate(sessions)}
    events = prediction["operation_history"]["events"]
    rows, doses = [], []
    for item in cases:
        day, group, start = item["day"], item["group"], item["start"]
        idx = by_start[start]
        h = sessions[idx]
        c = warm[h["cycle_id"]]
        q = base.make_case(h, c, item["deadline"])
        prior_row = previous[day, group]
        early = approved[day, group]
        trend = slope(c, start)
        history = peers(sessions, warm, start, q.target, q.floor)
        trained, _ = cr.trim_training(cr.collect(cycles, sessions, events, start, q.target))
        m = cr.build("V10", trained, q)
        speed = 1.2 if group.startswith("stress") else 1.
        economical = None
        for tick in early:
            prefix = guard.prefix_case(h, c["start_temperature"], item["deadline"], tick, q.temperatures)
            log = base.comparison(c)["off_control"].get("extension_history") or {}
            limits = guard.reservation(log, h["cycle_id"], start, start+tick*60)
            if limits and economical_stop(prefix, trained, history, trend, speed, limits["configured"]):
                economical = tick
                break
        pooled = options(q, m, history, trend, False, speed)
        options13 = options(q, m, history, trend, True, speed)
        inherited = max(0., prior_row["change"]*m.gain) if m and m.gain else 0.
        decisions = {}
        for v, choices in (("V12", pooled), ("V13", options13), ("V14", options13), ("V15", options13)):
            if early and (v != "V15" or economical is not None):
                decisions[v] = dict(extra=0., minutes=economical if v == "V15" else early[0],
                                    risk=None, end=None, reason="early")
            elif v in ("V12", "V13"):
                if inherited:
                    opts = options(q, m, history, trend, v == "V13", speed, (inherited,))
                    decisions[v] = opts[0] if opts else None
                else:
                    decisions[v] = choices[0] if choices else None
            else:
                decisions[v] = choose(v, q, choices)
        following = sessions[idx+1] if idx+1 < len(sessions) else None
        ev = evidence(item, h, following, warm)
        obs = item["actual_end"] if speed == 1 and not ev["restart"] else None
        identity = dict(day=day, group=group, recorded=q.run, target=q.target, actual=obs, **ev)
        risk_ok = bool(options13 and all(r["risk"] is not None for r in options13))
        pair_ok = risk_ok and all(r["end"] is not None for r in options13)
        for dose in DOSES:
            opt = next((r for r in options13 if r["extra"] == dose), None)
            details = dict(extra=dose, minutes=None, risk=None, support=0, reason="gap", peak=None,
                           end=None, low=None, high=None, factor=None, per_degree=None, margin=None,
                           local=None, share=None)
            if opt:
                details.update(opt)
            # Distinguish the lower-stage calibration coefficient from the forecast minimum.
            details["lower_scale"] = details.pop("lower_factor", None)
            valid = bool(opt and opt["reason"] == "ok" and options13[0]["reason"] == "ok")
            delays = {}
            for k, effect, rate in (("time_only", 0., 1.), ("half_fast", .5, 1.2),
                                    ("conservative", .5, 1.2), ("central", 1., speed)):
                delta = shift(dose, m.gain, opt["per_degree"], opt["factor"], effect, rate) if risk_ok else None
                if k == "conservative" and delta is not None:
                    delta -= dose/m.gain
                delays[k] = delta
                delays["hit_"+k] = (bool(ev["hit"] and ev["hit_lead"] >= delta)
                                    if risk_ok and ev["known"] and speed == 1 else None)
            doses.append(dict(**identity, **details, **delays, pair_ok=pair_ok, risk_ok=risk_ok, eligible=valid,
                              original_peak=q.original, cap=q.normal+.3))
        for v, decision in decisions.items():
            ref = pooled if v == "V12" else options13
            baseline = ref[0] if ref else {}
            choice = decision or {}
            end = baseline.get("end")
            rows.append(dict(**identity, version=v, minutes=choice.get("minutes", prior_row["minutes"]),
                             extra=choice.get("extra", inherited), decision_end=choice.get("end"),
                             selected_risk=choice.get("risk"), baseline_risk=baseline.get("risk"),
                             reason=choice.get("reason", "gap"), reference=end, peers=len(history),
                             bias=end-obs if obs is not None and end is not None else None,
                             v11=prior_row["minutes"], v11_error=prior_row["reference_error"],
                             trend=trend, factor=baseline.get("factor")))
    return rows, doses


def grouped(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[r["group"]].append(r)
        if r["group"] in ("workday", "virtual-08"):
            groups["all-08"].append(r)
    return groups


def summary(rows):
    for group, data in grouped(rows).items():
        for version in ("V12", "V13", "V14", "V15"):
            sub = [r for r in data if r["version"] == version]
            pairs = [r for r in sub if r["selected_risk"] is not None and r["baseline_risk"] is not None]
            errors = [r["bias"] for r in sub if r["bias"] is not None]
            yield dict(group=group, version=version, dates=len(sub),
                       mean_minutes=avg([r["minutes"] for r in sub]),
                       baseline_minutes=avg([r["recorded"] for r in sub]),
                       shorter=sum(r["minutes"] < r["recorded"]-EPS for r in sub),
                       longer=sum(r["minutes"] > r["recorded"]+EPS for r in sub),
                       measured=len(errors), bias=avg(errors), mae=avg([abs(e) for e in errors]),
                       supported=len(pairs), base_risk=avg([r["baseline_risk"] for r in pairs]),
                       risk=avg([r["selected_risk"] for r in pairs]),
                       aligned_boost=sum(r["aligned"] and r["extra"] > EPS for r in sub),
                       recorded_restarts=sum(r["restart"] for r in sub))


def dose_summary(rows):
    for group, data in grouped(rows).items():
        for extra in DOSES:
            sub = [r for r in data if r["extra"] == extra]
            paired = [r for r in sub if r["pair_ok"]]
            panel = [r for r in sub if r["risk_ok"]]
            measured = [r for r in panel if r["hit_central"] is not None]
            yield dict(group=group, extra=extra, dates=len(sub), pairs=len(paired),
                       risk_pairs=len(panel), extra_minutes=avg([r["minutes"]-r["recorded"] for r in panel]),
                       risk=avg([r["risk"] for r in panel]), full_curve_risk=avg([r["risk"] for r in paired]),
                       hot=sum(r["end"] > r["target"]+EPS for r in paired),
                       eligible=sum(r["eligible"] for r in panel),
                       verified=len(measured), time_only=sum(r["hit_time_only"] for r in measured),
                       half_fast=sum(r["hit_half_fast"] for r in measured),
                       conservative=sum(r["hit_conservative"] for r in measured),
                       central=sum(r["hit_central"] for r in measured),
                       compatible=sum(r["aligned"] for r in measured),
                       conservative_shifted=sum(r["aligned"] and not r["hit_conservative"] for r in measured),
                       shifted=sum(r["aligned"] and not r["hit_central"] for r in measured),
                       allowed_shift=sum(r["eligible"] and r["aligned"] and not r["hit_central"]
                                         for r in measured))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("learning", type=Path)
    parser.add_argument("prediction", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = [p.read_bytes() for p in (args.learning, args.prediction)]
    rows, doses = simulate(*(json.loads(b.decode("utf-8-sig")) for b in raw))
    tables = dict(daily=rows, doses=doses, comparison=list(summary(rows)),
                  dose_summary=list(dose_summary(doses)))
    text = json.dumps(dict(sha256=[hashlib.sha256(b).hexdigest() for b in raw], **tables),
                      ensure_ascii=False, allow_nan=False)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, table in tables.items():
        base.write_csv(args.output / (name+".csv"), table)
    (args.output / "results.json").write_text(text+"\n", encoding="utf-8")
    print(len(rows), "decisions,", len(doses), "dose scenarios")


if __name__ == "__main__":
    main()
