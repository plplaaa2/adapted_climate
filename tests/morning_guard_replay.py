"""Offline V11 guard and retrospective audit of V0–V10.

python -B -m tests.morning_guard_replay LEARNING PREDICTION --output NEW_DIRECTORY
Related: morning_curve_replay.py, morning_optimization_replay.py, predictive_off_control.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from statistics import mean, quantiles

from tests import morning_curve_replay as cr

base = cr.base
stamp = base.stamp
VERSIONS = (*cr.ALL, "V11")
EPS = 1e-5


# Consume only timestamped changes visible by this tick, never the final OFF limits.
# Related: predictive_off_control.py, extension_history.py, morning_optimization_replay.py.
def reservation(history, cycle_id, start, tick):
    if history.get("cycle_id") != cycle_id or abs(history.get("started_at", 0)-start) > 1:
        return None
    plan = None
    for r in sorted(history.get("reviews", []), key=lambda v: v["at"]):
        if not start <= r["at"] <= tick:
            continue
        if r.get("plan_change_dropped"):
            return None
        for d in r.get("plan_changes", []):
            if start <= d["at"] <= tick and d.get("cycle_id") == cycle_id:
                plan = d.get("after")
    if not plan or not plan.get("planned_off_at") or plan["planned_off_at"] <= tick:
        return None
    lim = plan.get("runtime_shutdown_limits") or {}
    if any(lim.get(k) is None for k in ("configured_minimum", "minimum", "applied_minimum")):
        return None
    learned = max(lim["minimum"], lim.get("long_term_bracket_minimum") or 0)
    gate = lim["applied_minimum"]
    if lim.get("planned_by") == "shortfall":
        original = plan.get("original_planned_minutes", plan.get("planned_minutes"))
        if original is None or lim.get("model_minutes") is None:
            return None
        # Start-plan proxy only. Live early_minimum_minutes is not in these reviews.
        initial = max(lim["model_minutes"], lim["configured_minimum"], learned,
                      lim.get("average_floor") or 0)
        gate = (initial + original)/2
    return dict(configured=lim["configured_minimum"], learned=learned,
                gate=max(gate, learned, lim["configured_minimum"]))


# Build a new candidate from the observed ON prefix. There is no final runtime,
# original forecast or live OFF gate in the input. Related: curve_tracker.py.
def prefix_case(h, start_temp, deadline, elapsed, readings):
    start = stamp(h["started_at"])
    target = h["target_temperature"]
    return base.Case(start_temp, target, target-h["cold_tolerance"], target+h["hot_tolerance"],
                     h["outdoor_start"], elapsed, (deadline-start)/60, 0., 0., 0., None,
                     {t: value for t, value in readings.items() if t <= elapsed})


def margins(errors, cutoff):
    past = [(abs(p), abs(lag)) for at, p, lag in errors if at < cutoff]
    if len(past) < 5:
        return None
    p, lag = [quantiles(column, n=4, method="inclusive")[2] for column in zip(*past)]
    return max(.2, p), max(30., lag)


# Stress losses only. Scaling a positive rebound upward would subsidize a short run.
# Related: morning_curve_replay.cool and the legacy stress-08 group.
def faster(m):
    def scale(rows):
        return {i: (min(delta, 1.2*delta), w, n) for i, (delta, w, n) in rows.items()}
    return replace(m, upper=scale(m.upper), lower=scale(m.lower))


# Keep the exact same plan for each shock. Check the entire post-peak path,
# including gaps and rebounds. Related: morning_curve_replay.cool and at_stop.
def envelope(q, m, plan, bounds):
    if not m or not plan or not bounds:
        return None
    dp, dt = bounds
    stressed = faster(m)
    now = q.temperatures[min(plan["minutes"], q.run)]
    lows = []
    for p in (-dp, 0, dp):
        for lag in (-dt, 0, dt):
            delay = max(0., plan["lag"]+lag)
            peak = max(now, plan["peak"]+p)
            remaining = q.horizon - plan["minutes"] - delay
            if remaining < 0:
                low = now + (peak-now)*(q.horizon-plan["minutes"])/delay
            else:
                result = cr.cool(stressed, peak, remaining, q.target)
                if result is None:
                    return None
                low = result["low"]
            lows.append(low)
    return min(lows)


# A rebound in the mean curve cannot undo a first passage. Keep truncated histories
# out of the denominator unless a hit was already seen. Related: cr.first_passages.
def passage_check(q, m, plan, bounds):
    if not bounds:
        return None, None, None
    dp, dt = bounds
    minutes = q.horizon - q.run - max(0., plan["lag"]-dt)
    peak = max(q.temperatures[q.run], plan["peak"]-dp)
    result = cr.cool(faster(m), peak, minutes, q.target)
    if result is None:
        return None, None, None
    cross = next((t for t, temp in result["points"] if temp <= q.target), None)
    if cross is None:
        return 0., 0, 0
    # Normalize the post-setpoint interval to ordinary elapsed minutes once.
    needed = max(0., minutes-cross)*1.2
    known = [hit and elapsed <= needed for elapsed, hit in m.survival
             if hit or elapsed >= needed]
    return (mean(known) if len(known) >= 3 else None), sum(known), len(known)


def trial(q, trained, speed, bounds, limits):
    t = q.run
    m = cr.build("V10", trained, q)
    if not m or m.gain is None or not m.minimum <= t <= m.maximum:
        return None
    now = q.temperatures[t]
    if t-5 not in q.temperatures or now < max(q.floor+.05, q.temperatures[t-5]-EPS):
        return None
    plan = cr.at_stop(q, m, "V10", t, speed)
    if not plan:
        return None
    risk = cr.exposure(q, m, plan, speed)
    nominal = (plan["peak"] >= q.target and plan["low"] >= q.floor+.2
               and plan["end"] <= q.target and risk is not None and risk <= .25)
    worst = envelope(q, m, plan, bounds)
    fast = cr.at_stop(q, faster(m), "V10", t, 1.)
    thermal = nominal and worst is not None and worst > q.floor + base.START_MARGIN + EPS
    adverse, hits, observed = passage_check(q, m, plan, bounds)
    supported = thermal and adverse is not None and adverse <= .25
    allowed = limits is not None and t >= limits["gate"]
    return dict(minutes=t, peak=plan["peak"], lag=plan["lag"], end=plan["end"],
                low=plan["low"], exposure=risk, nominal=nominal,
                fast_low=fast["low"] if fast else None, worst=worst, thermal=thermal,
                adverse=adverse, hits=hits, observed=observed, supported=supported,
                gate=limits["gate"] if limits else None, allowed=allowed, stop=supported and allowed)


# Post-decision diagnostics only. Never feed the archive-anchored score back into a trial.
# Related: morning_optimization_replay.score, morning_curve_replay.evaluate.
def paired(q, response, t):
    if not response:
        return None
    m = base.Response(**response)
    anchor = q.original if q.original is not None else q.start + m.gain*q.run
    peak = anchor + (t-q.run)*m.gain
    trace = base.path(m, q.start, t, peak, q.target, q.horizon, readings=q.temperatures)
    return base.metrics(trace, q.target, q.floor)


def legacy_prediction(q, row, v, response):
    if v in cr.NEW:
        return row["decision"]
    if v in ("V0", "V1") or not response:
        return None
    m = base.Response(**response)
    t = row["minutes"]
    if t < q.run:
        peak = q.start + t*m.gain
    elif q.original is not None and row["reason"] in ("enough", "longer", "cost_hold", "cap"):
        peak = q.original + (m.bias if v == "V5" else 0) + (t-q.run)*m.gain
    else:
        return None
    trace = base.path(m, q.start, t, peak, q.target, q.horizon, readings=q.temperatures)
    return dict(minutes=t, end=trace[-1][1], peak=peak, lag=m.lag,
                low=min(y for x, y in trace if x >= min(t+m.lag, q.horizon)))


def avg(values):
    return mean(values) if values else None


def summarize(daily):
    groups = defaultdict(list)
    for row in daily:
        for group in [row["group"]] + (["all-08"] if row["group"] in ("workday", "virtual-08") else []):
            groups[row["trim"], group, row["version"]].append(row)
    for (trim, group, v), rows in groups.items():
        short = [r for r in rows if r["change"] < 0]
        paired_rows = [r for r in short if r["difference"] is not None]
        errors = [r["reference_error"] for r in rows if r["reference_error"] is not None]
        yield dict(trim=trim, group=group, version=v, days=len(rows),
                   mean_minutes=avg([r["minutes"] for r in rows]), shorter=len(short),
                   longer=sum(r["change"] > 0 for r in rows),
                   before_restart=sum(r["restarts"] > 0 for r in short),
                   before_floor=sum(r["floor_hit"] for r in short),
                   verified_unchanged=sum(r["unchanged_observed"] for r in rows),
                   estimated=sum(r["decision_low"] is not None for r in rows),
                   floor_risk=sum(r["floor_risk"] is True for r in rows),
                   restart_proxy=sum(r["restart_proxy"] is True for r in rows),
                   stress_known=sum(r["worst"] is not None for r in rows),
                   stress_floor=sum(r["stress_floor"] is True for r in rows),
                   stress_proxy=sum(r["stress_proxy"] is True for r in rows),
                   reference_pairs=len(errors), reference_bias=avg(errors),
                   reference_mae=avg([abs(e) for e in errors]), paired_shorts=len(paired_rows),
                   decision_minus_paired=avg([r["difference"] for r in paired_rows]),
                   mean_abs_difference=avg([abs(r["difference"]) for r in paired_rows]),
                   proxy_disagreement=sum(r["restart_proxy"] != r["paired_proxy"] for r in paired_rows))

# Compare all policies on the original case manifest. Only the evaluator sees
# final OFF, reference errors, subsequent starts or observed temperatures.
# Related: morning_curve_replay.compare, morning_optimization_replay.make_case.
def run(learning, prediction, trim):
    previous = cr.compare(learning, prediction, trim=trim)
    cycles = learning["cycles"]["rows"]
    holds = sorted(learning["heating_holds"]["rows"], key=lambda h: stamp(h["started_at"]))
    sessions = {stamp(h["started_at"]): h for h in holds}
    warm = {c["id"]: c for c in cycles if c["curve_type"] in base.WARM}
    events = prediction["operation_history"]["events"]
    daily, trials, errors, audit = [], [], [], []
    seen = set()
    for item in previous["cases"]:
        start, deadline = item["start"], item["deadline"]
        h = sessions[start]
        c = warm[h["cycle_id"]]
        archive = base.comparison(c)["off_control"]
        hist = archive.get("extension_history") or {}
        q = base.make_case(h, c, deadline)
        key = dict(trim=trim, day=item["day"], group=item["group"])
        stress = item["group"].startswith("stress")
        speed = 1.2 if stress else 1.
        past = [z for z in cycles if z.get("ended_at") and stamp(z["ended_at"]) < start]
        prior = [u for u in holds if u.get("off_at") and stamp(u["off_at"]) < start]
        trained = cr.collect(past, prior, [e for e in events if e["at"] < start], start, q.target)
        if trained != cr.collect(cycles, holds, events, start, q.target):
            raise AssertionError("Training changed after removal of future rows")
        if trim:
            trained, _ = cr.trim_training(trained)
        bounds = margins(errors, start)
        choices = []
        # The recorded OFF is only the end of the stream. Discard the OFF reading.
        for t in sorted(q.temperatures):
            if not 0 < t < q.run:
                continue
            limits = reservation(hist, h["cycle_id"], start, start+60*t)
            prefix = prefix_case(h, c["start_temperature"], deadline, t, q.temperatures)
            check = trial(prefix, trained, speed, bounds, limits)
            if check:
                choices.append(check)
                trials.append(dict(**key, **check, peak_margin=bounds[0] if bounds else None,
                                   lag_margin=bounds[1] if bounds else None,
                                   old_choice=t == item["models"]["V10"]["minutes"]))
        first = next((a for a in choices if a["stop"]), None)
        models = item["models"].copy()
        model = cr.build("V10", trained, q)
        # Only if we get to OFF may we review the unmodified V10 extension options.
        at_off = replace(q, temperatures={q.run: q.temperatures[q.run]} if q.run in q.temperatures else {})
        if model and model.gain and q.run in at_off.temperatures:
            off_choice, ref, reason = cr.decide(at_off, model, "V10", speed)
        else:
            off_choice, ref, reason = None, None, "insufficient"
        choice = first or off_choice
        duration = choice["minutes"] if choice else q.run
        models["V11"] = dict(minutes=duration, change=duration-q.run,
                             reason="guard_stop" if first else reason, decision=choice,
                             reference=ref["end"] if ref else None)
        if start not in seen:
            seen.add(start)
            limits = reservation(hist, h["cycle_id"], start, item["off"]-.001)
            ready = max(stamp(c["ended_at"]), stamp(base.comparison(c).get("completed_at") or c["ended_at"]))
            err = None
            if (model and model.gain and c.get("accepted") and h.get("peak_confirmed")
                    and c.get("peak_at") and c.get("peak_temperature") is not None):
                # The peak and lag do not depend on the selected departure deadline.
                short = replace(at_off, horizon=q.run)
                raw = cr.at_stop(short, model, "V10", q.run, 1.)
                if raw:
                    err = (ready, c["peak_temperature"]-raw["peak"],
                           (stamp(c["peak_at"])-item["off"])/60-raw["lag"])
                    errors.append(err)
            audit.append(dict(trim=trim, day=item["day"], source=trained[5],
                              prefix_samples=len([t for t in q.temperatures if 0 < t < q.run]),
                              reserved_learned=limits["learned"] if limits else None,
                              archived_learned=q.learned, gate=limits["gate"] if limits else None,
                              archived_early=q.early, observed_off=q.run,
                              peak_margin=bounds[0] if bounds else None, lag_margin=bounds[1] if bounds else None,
                              peak_error=err[1] if err else None, lag_error=err[2] if err else None))
        for v, row in models.items():
            t = row["minutes"]
            plan = row["decision"] if v == "V11" else legacy_prediction(q, row, v, item["response"])
            end, low = (plan["end"], plan["low"]) if plan else (None, None)
            evaluation = paired(q, item["response"], t) or {}
            score = evaluation.get("end")
            if v != "V11" and (score != row.get("end") or evaluation.get("risk") != row.get("risk")):
                raise AssertionError("Paired score drift")
            reference = row.get("reference") if v in (*cr.NEW, "V11") else None
            if v in cr.NEW:
                active = cr.build(v, trained, q)
            elif v == "V11":
                active = model
            else:
                active = None
            worst = envelope(q, active, plan, bounds)
            if v == "V11" and first and worst != first["worst"]:
                raise AssertionError("Guard evaluation drift")
            actual = item["actual_end"] if not stress and item["quality"] == "observed" and not item["restarts"] else None
            def risk(value, margin=0.):
                return None if value is None else value <= q.floor + margin + EPS
            check = next((r for r in choices if r["minutes"] == t), None)
            if v == "V10" and t < q.run:
                if not check or not check["nominal"] or abs(check["end"]-end) > EPS:
                    raise AssertionError("Prefix replay disagrees with archived candidate")
            daily.append(dict(**key, version=v, minutes=t, change=t-q.run, reason=row["reason"],
                              floor=q.floor, restarts=item["restarts"], floor_hit=item["floor_hit"] is not None,
                              quality=item["quality"], heater_verified=item["verified"], observed=actual,
                              unchanged_observed=actual is not None and t == q.run,
                              reference=reference,
                              reference_error=reference-actual if actual is not None and reference is not None else None,
                              decision_end=end, decision_low=low, floor_risk=risk(low),
                              restart_proxy=risk(low, base.START_MARGIN), worst=worst,
                              stress_floor=risk(worst), stress_proxy=risk(worst, base.START_MARGIN),
                              paired_end=score, paired_proxy=evaluation.get("risk"),
                              difference=end-score if end is not None and score is not None else None,
                              early_thermal_pass=check["thermal"] if check else None,
                              early_passage_pass=check["supported"] if check else None,
                              early_gate_pass=check["allowed"] if check else None))
    return daily, trials, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("learning", type=Path)
    parser.add_argument("prediction", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = [p.read_bytes() for p in (args.learning, args.prediction)]
    data = [json.loads(b.decode("utf-8-sig")) for b in raw]
    daily, trials, audit = [a+b for a, b in zip(run(*data, False), run(*data, True))]
    results = dict(daily=daily, trials=trials, audit=audit, comparison=list(summarize(daily)))
    payload = json.dumps(dict(sha256=[hashlib.sha256(b).hexdigest() for b in raw], **results),
                         allow_nan=False, ensure_ascii=False)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, rows in results.items():
        base.write_csv(args.output / (name+".csv"), rows)
    (args.output / "results.json").write_text(payload+"\n", encoding="utf-8")
    print(len(daily), "evaluations,", len(trials), "candidate checks")


if __name__ == "__main__":
    main()
