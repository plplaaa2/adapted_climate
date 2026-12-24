"""Compare ON minima without changing actuation. Related: runtime.py, start_learning.py, curve_storage.py."""
from copy import copy
from math import ceil
from statistics import median

from .outdoor_learning import outdoor_neighborhood
from .start_learning import below_prediction, finite


def _trend(samples, now, horizon, since):
    """Give each five-minute bin one vote and ignore a single transient reversal."""
    bins = {}
    for sample in samples:
        age = now - sample.timestamp
        if 0 <= age <= 1800 and sample.timestamp >= since and finite(sample.temperature):
            bins[int(age // 300)] = sample
    points = [bins[k] for k in sorted(bins, reverse=True)]
    if not points or now - points[-1].timestamp > 330:
        return None, "stale"
    if len(points) < 3 or points[-1].timestamp - points[0].timestamp < 600:
        return None, "short_history"
    if any(b.timestamp - a.timestamp > 630 for a, b in zip(points, points[1:])):
        return None, "gap"
    if horizon > 45:
        return None, "long_horizon"
    slopes = [(b.temperature - a.temperature) * 3600 / (b.timestamp - a.timestamp)
              for i, a in enumerate(points) for b in points[i+1:] if b.timestamp - a.timestamp >= 600]
    slope = median(slopes)
    declines = sum(b.temperature < a.temperature - .01 for a, b in zip(points, points[1:]))
    if declines < 2 or slope >= 0 or sum(v < 0 for v in slopes) * 2 <= len(slopes):
        return None, "no_consistent_decline"
    if points[-1].temperature > points[-2].temperature > points[-3].temperature:
        return None, "rebound"
    return min(0, slope * horizon / 60), "declining"


def _observed(records, at, context, horizon):
    """Compare the same elapsed ON interval, without filling missing raw buckets."""
    if not context:
        return None, 0
    peers = []
    for stamp, row in records:
        other = row.get("delay_context")
        if (stamp >= at or not other or other["group"] != context["group"]
                or round(abs(other["gap"] - context["gap"]), 4) > .5):
            continue
        deltas = row.get("_on_deltas", ())
        if len(deltas) < ceil(horizon / 5):
            continue
        change = low = 0.0
        for i in range(ceil(horizon / 5)):
            change += deltas[i] * min(1, horizon / 5 - i)
            low = min(low, change)
        peers.append((low, other["outdoor"]))
    outdoor = context["outdoor"]
    if outdoor is not None and sum(weather is not None for _, weather in peers) >= 3:
        peers = outdoor_neighborhood(peers, outdoor, lambda p: p[1]) or []
    return (median(v for v, _ in peers) if len(peers) >= 3 else None), len(peers)


def _peak(store, elapsed, horizon, outdoor, at):
    """Isolate the source and weight metadata updated by CurveStandards.estimate."""
    model = copy(store.model)
    model.memory = dict(model.memory)
    model.memory["COOLING"] = copy(model.memory["COOLING"])
    bins = getattr(store, "peak_bins", {})
    group = model.legacy_cooling_group(outdoor, bins)
    if group is not None:
        local = model.predict_cooling(elapsed, horizon, outdoor_group=group, lowest=True, now=at)
        if local:
            return local[0], "outdoor"
    common = model.predict_cooling(elapsed, horizon, lowest=True, now=at)
    if not common:
        return None, "incomplete"
    adjusted = below_prediction(bins, elapsed, horizon, outdoor, peak_delta=common[0])
    if adjusted:
        return adjusted["cooling_delta"], adjusted["cooling_source"]
    return common[0], "global"


def minimum_forecast(row, store, samples, now, since, below_at=None, peak_at=None):
    """Combine independent evidence groups, counting both passive curves together."""
    estimate = row["delay_estimate"]
    horizon = estimate["estimated_minutes"]
    temperature, at = row["temperature"], row["at"]
    if not finite(horizon) or not 0 < horizon <= 1440 or not finite(temperature):
        return None
    outdoor = row.get("outdoor_temperature")
    deltas, sources = {}, {}
    if finite(below_at) and below_at <= at:
        below = below_prediction(getattr(store, "below_bins", {}), (at-below_at)/60, horizon, outdoor)
        sources["below_target"] = below["cooling_source"] if below else "incomplete"
        if below:
            deltas["below_target"] = below["cooling_delta"]
    if finite(peak_at) and peak_at <= at and getattr(store, "model", None) is not None:
        peak, sources["peak"] = _peak(store, (at-peak_at)/60, horizon, outdoor, at)
        if finite(peak):
            deltas["peak"] = min(0, peak)
    groups = [sum(deltas.values()) / len(deltas)] if deltas else []
    trend, sources["trend"] = _trend(samples, now, horizon, since)
    if trend is not None:
        deltas["trend"] = trend
        groups.append(trend)
    observed, count = _observed(getattr(store, "start_records", ()), at, estimate["context"], horizon)
    if observed is not None:
        deltas["observed_on"] = observed
        groups.append(observed)
    result = dict(mode="shadow", horizon_minutes=horizon, sources=sources, observed_samples=count,
                  group_count=len(groups), spread_c=round(max(groups)-min(groups), 4) if len(groups) > 1 else None,
                  deltas=deltas, baseline_minimum=row.get("predicted_minimum"))
    if not groups:
        return dict(result, status="unavailable", predicted_minimum=None)
    # A median limits the impact of one extreme among three groups.
    delta = median(groups)
    low = round(temperature + delta, 4)
    return dict(result, status="hybrid" if len(groups) >= 2 else "single", predicted_minimum=low,
                threshold_crossed=low <= row["threshold"])


def minimum_errors(request, actual):
    """Only score the frozen request, never a prior waiting estimate."""
    hybrid = request.get("minimum_estimate") if isinstance(request, dict) else None
    if not isinstance(hybrid, dict) or hybrid.get("status") != "hybrid":
        return None
    candidate, baseline = hybrid.get("predicted_minimum"), request.get("predicted_minimum")
    if finite(actual) and finite(candidate):
        return {"candidate_error": round(actual-candidate, 4),
                "baseline_error": round(actual-baseline, 4) if finite(baseline) else None}
