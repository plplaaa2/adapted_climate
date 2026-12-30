"""V19 workday decisions. Related: curve_storage.py, runtime.py, tests/morning_boost_replay.py."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from statistics import mean, median, quantiles

from .start_learning import cooling_bins

EPS = 1e-5
START_MARGIN = .1
WARM = ("WARM_HEATING", "PREDICTIVE_WARM_HEATING")
DOSES = (0., .2, .3, .4, .5)


def stamp(s):
    if isinstance(s, (int, float)):
        return s
    d = datetime.fromisoformat(s)
    if not d.tzinfo:
        raise ValueError("An offset-aware timestamp is required")
    return d.timestamp()


def segment(h):
    return h.get("below_target_cooling") or {}


def samples(h):
    s = segment(h)
    return [(stamp(s["started_at"]) + v["seconds"], v["temperature"])
            for v in s.get("samples", [])]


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
    warm = {c["id"]: c for c in prior if c["curve_type"] in WARM}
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
        elif (c["curve_type"] in WARM and not c.get("control_learning_hold")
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
        s = segment(h)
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
    tails.sort(key=lambda h: stamp(segment(h)["ended_at"]))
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
        s = segment(h)
        if not h.get("completed") or h.get("possible_solar_gain") or h.get("exclusion_reason"):
            continue
        if h["preset"] != "home" or not s["samples"]:
            continue
        first = s["samples"][0]
        for v in s["samples"]:
            hit = v["temperature"] <= q.floor + START_MARGIN + 1e-5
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


# Reuse only time-independent bins prepared off the HA loop. Related: runtime.py.
def build(version, training, q, cached=None):
    heating, on, common, cooling, tails, source, traces = training
    nearby = [r for r in heating if abs(r[0]-q.run) <= max(5, .2*q.run)]
    if len(heating) < 3 or not common:
        return None

    def field(i):
        return mix(version, [(r[i], r[-1]) for r in nearby], q.outdoor)[0] if len(nearby) >= 3 else None

    if cached is not None:
        return replace(cached, gain=field(1), lag=field(3), residual=field(2))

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
                result = cool(stressed, peak, remaining, q.target)
                if result is None:
                    return None
                low = result["low"]
            lows.append(low)
    return min(lows)


# A rebound in the mean curve cannot undo a first passage. Keep truncated histories
# out of the denominator unless a hit was already seen. Related: first_passages.
def passage_check(q, m, plan, bounds):
    if not bounds:
        return None, None, None
    dp, dt = bounds
    minutes = q.horizon - q.run - max(0., plan["lag"]-dt)
    peak = max(q.temperatures[q.run], plan["peak"]-dp)
    result = cool(faster(m), peak, minutes, q.target)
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


def trial(q, trained, speed, bounds, limits, model=None):
    t = q.run
    m = model or build("V10", trained, q)
    if not m or m.gain is None or not m.minimum <= t <= m.maximum:
        return None
    now = q.temperatures[t]
    # Live reports may arrive a few seconds after the completed five-minute bin.
    previous = (int(t//5)-1)*5
    if previous not in q.temperatures or now < max(q.floor+.05, q.temperatures[previous]-EPS):
        return None
    plan = at_stop(q, m, "V10", t, speed)
    if not plan:
        return None
    risk = exposure(q, m, plan, speed)
    nominal = (plan["peak"] >= q.target and plan["low"] >= q.floor+.2
               and plan["end"] <= q.target and risk is not None and risk <= .25)
    worst = envelope(q, m, plan, bounds)
    fast = at_stop(q, faster(m), "V10", t, 1.)
    thermal = nominal and worst is not None and worst > q.floor + START_MARGIN + EPS
    adverse, hits, observed = passage_check(q, m, plan, bounds)
    supported = thermal and adverse is not None and adverse <= .25
    allowed = limits is not None and t >= limits["gate"]
    return dict(minutes=t, peak=plan["peak"], lag=plan["lag"], end=plan["end"],
                low=plan["low"], exposure=risk, nominal=nominal,
                fast_low=fast["low"] if fast else None, worst=worst, thermal=thermal,
                adverse=adverse, hits=hits, observed=observed, supported=supported,
                gate=limits["gate"] if limits else None, allowed=allowed, stop=supported and allowed)


def clip(x, low, high):
    return max(low, min(x, high))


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
    tail = segment(h)
    if not tail.get("started_at"):
        return []
    start = stamp(tail["started_at"])
    points = []
    for t, temp in samples(h):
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
        z = segment(h)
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
            hit = value <= floor + START_MARGIN + EPS
            if hit:
                break
        rows.append(Peer(h["outdoor_start"], lag, c["peak_temperature"]-c["off_temperature"],
                         upper/height, below, (t-trace[0][0])/60, hit,
                         slope(c, stamp(h["started_at"]))))
    bad = set()
    for key, width in (("upper", 30), ("lag", 30), ("residual", .2), ("below", .2)):
        pairs = [(i, getattr(r, key)) for i, r in enumerate(rows) if getattr(r, key) is not None]
        bad.update(pairs[j][0] for j in outliers([v for _, v in pairs], width))
    return [r for i, r in enumerate(rows) if i not in bad]


# Fit two independent 60-minute losses against the inherited mixed curves.
# Weather adjustment is bounded, with a pooled fallback. Related: morning_curve_replay.mix.
def calibration(m, history, q, trend, adaptive):
    if len(history) < 3 or not m:
        return None
    local = [r for r in history if abs(r.outdoor-q.outdoor) <= 5]
    share = weight("V8", len(local)) if adaptive else 0.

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



# Compare at the actual decision boundary only. The caller owns all commands.
# Related: predictive_off_control.py, tests/morning_guard_replay.py.
@dataclass(frozen=True)
class Review:
    cutoff: float
    start: float
    target: float
    floor: float
    outdoor: float
    run: float
    horizon: float
    minimum: float
    original: float | None
    temperatures: dict
    trend: float | None = None
    gate: float | None = None
    maximum: float = 120.


def restart_minutes(q, sessions, warm):
    values = []
    for h in sessions:
        c = warm.get(h["cycle_id"])
        if (not c or not c.get("accepted") or c.get("control_learning_hold") or c.get("manual_excluded")
                or h.get("sunrise_saving") or h["preset"] != "home" or h["target_temperature"] != q.target
                or c.get("off_reason") not in ("PREDICTIVE_STOP", "TARGET_REACHED")
                or h.get("start_reason") not in ("PREDICTIVE_START", "THRESHOLD_START")
                or c.get("start_temperature") is None
                or abs(c["start_temperature"]-q.floor-START_MARGIN) > .2+EPS
                or not h.get("off_at") or not c.get("ended_at")
                or max(stamp(c["ended_at"]), stamp(h["off_at"])) >= q.cutoff):
            continue
        minutes = h["boiler_on_seconds"]/60
        if isfinite(minutes) and minutes > 0:
            values.append((minutes, h.get("outdoor_start")))
    bad = outliers([d for d, _ in values], 5)
    values = [r for i, r in enumerate(values) if i not in bad]
    pool = [d for d, _ in values][-10:]
    local = [d for d, x in values if x is not None and abs(x-q.outdoor) <= 5][-10:]
    if len(pool) < 3:
        return None
    w = weight("V8", len(local))
    return mean(pool)*(1-w)+(mean(local)*w if w else 0.)


def select(q, choices, runtime):
    ref = choices[0]
    if ref["reason"] != "ok":
        return None
    valid = [ref]
    for row in choices[1:]:
        if row["reason"] != "ok":
            continue
        if row["risk"] >= ref["risk"]:
            row["reason"] = "no_improvement"
        elif row["low"] < max(q.floor+row["margin"], ref["low"])-EPS:
            row["reason"] = "low"
        else:
            valid.append(row)
    for row in choices:
        if row["risk"] is not None:
            row["cost"] = row["minutes"] + (runtime+10)*row["risk"]
    return min(valid, key=lambda r: (r["cost"], r["extra"]))


# Freeze training strictly before this cycle. Related: curve_storage.py, runtime.py.
def prepare(q, snapshot):
    cycles, holds, events = snapshot
    sessions = sorted((h for h in holds if stamp(h["started_at"]) < q.cutoff),
                      key=lambda h: stamp(h["started_at"]))
    warm = {c["id"]: c for c in cycles if c["curve_type"] in WARM and c.get("ended_at")
            and stamp(c["ended_at"]) < q.cutoff}
    runtime = restart_minutes(q, sessions, warm)
    history = peers(sessions, warm, q.cutoff, q.target, q.floor)
    if runtime is None or len(history) < 3:
        return runtime, history, None, 0, None
    trained, removed = trim_training(collect(cycles, sessions, events, q.cutoff, q.target))
    return runtime, history, trained, len(removed), build("V10", trained, q)


def compare(q, snapshot, *, stopping, prepared=None):
    result = dict(version="V19", action="abstain", reason="insufficient", applied=False)
    if ((not snapshot and prepared is None) or q.run <= 0 or q.run >= q.horizon or q.run not in q.temperatures
            or not all(isfinite(v) for v in (q.run, q.horizon, q.target, q.floor, q.outdoor,
                                             q.start, q.temperatures[q.run]))):
        return result
    runtime, history, trained, excluded, cached = prepared or prepare(q, snapshot)
    result.update(restart_minutes=runtime, peers=len(history), penalty=10)
    if cached is None:
        return result
    model = build("V10", trained, q, cached)
    fit = calibration(model, history, q, q.trend, True)
    if not fit or not model.gain:
        return result
    m, cal = fit
    result.update(source=m.source, excluded=excluded, gain=m.gain)
    doses = DOSES if stopping else (0., 5*m.gain)
    risks, support = risk_panel(q, history, cal, m.gain, 1., doses)
    choices = []
    for extra, risk in zip(doses, risks):
        run = q.run+extra/m.gain
        plan = at_stop(q, m, "V10", run, 1., extra) if run <= q.horizon else None
        reason = "ok"
        if not plan or risk is None:
            reason = "gap"
        elif extra and (run > min(q.maximum, m.maximum, 120) or run-q.run >= q.minimum):
            reason = "runtime"
        elif extra and max(plan["peak"], (q.original or 0)+extra) > q.target+1.3+EPS:
            reason = "peak_cap"
        elif extra and plan["end"] > q.target+.5+EPS:
            reason = "above_target"
        # Retain only the forecast from the review forward for the read-only panel.
        # Related: frontend/panel.js, runtime.py. Offsets are minutes since review.
        trace = [[round(t-q.run, 4), round(temp, 4)] for t, temp in plan["trace"]
                 if t >= q.run] if plan else []
        choices.append(dict(extra=extra, minutes=run, risk=risk, reason=reason, trace=trace,
                            cost=run+(runtime+10)*risk if risk is not None else None,
                            peak=plan["peak"] if plan else None, end=plan["end"] if plan else None,
                            low=plan["low"] if plan else None, margin=cal["margin"]))
    result.update(support=support, candidates=choices)
    if stopping:
        winner = select(q, choices, runtime)
        if winner:
            result.update(action="extend" if winner["extra"] else "hold", reason="cost",
                          extra=winner["extra"], minutes=winner["minutes"], risk=winner["risk"])
        return result
    # Conservative live envelope uses prior comparable residual and lag dispersion.
    # Related: tests/morning_guard_replay.py, runtime.py.
    near = [r for r in m.heating if abs(r[0]-q.run) <= max(5, .2*q.run)]
    if len(near) < 5 or q.gate is None or q.run < q.gate or any(r["reason"] != "ok" for r in choices):
        result["reason"] = "guard"
        return result
    bounds = tuple(max(width, quantiles([abs(r[i]-center) for r in near], n=4, method="inclusive")[2])
                   for i, center, width in ((2, m.residual, .2), (3, m.lag, 30)))
    check = trial(q, trained, 1., bounds, {"gate": q.gate}, model)
    stop = (check and check["stop"] and risks[0] <= .25 and
            choices[0]["low"] > q.floor+START_MARGIN+EPS and (risks[0]-risks[1])*(runtime+10) <= 5)
    result.update(action="shorten" if stop else "continue", reason="guard", guard=check)
    return result
