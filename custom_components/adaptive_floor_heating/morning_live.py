"""Workday OFF review using a measured peak, contiguous cooling and incremental ON rise."""

from bisect import bisect_left
from math import floor, isfinite

EPS = 1e-8


def _at(points, minute):
    i = bisect_left(points, minute, key=lambda point: point[0])
    if i == len(points):
        return points[-1][1] if minute <= points[-1][0] + EPS else None
    x, y = points[i]
    if x == minute:
        return y
    if not i:
        return None
    a, b = points[i - 1]
    return b + (y - b) * (minute - a) / (x - a)


def simulate(*, peak, delay, remaining, elapsed, target, lower, upper, maximum, cooling, rise):
    """Times in minutes. Return a whole-second review deadline or abstain.

    The peak is the corrected live OFF estimate. Only differences in the ON
    curve are applied to it. Each extra second also shortens the cooling window.
    """
    if (any(v is None or not isfinite(v) for v in
            (peak, delay, remaining, elapsed, target, lower, upper, maximum))
            or delay < 0 or remaining < delay or maximum <= 0 or len(cooling) < 2):
        return None
    horizon = remaining - delay
    end = _at(cooling, horizon)
    if end is None:
        return None
    lows = []
    low = 0.
    for minute, delta in cooling:
        low = min(low, delta)
        lows.append(low)

    def minimum(minutes):
        index = bisect_left(cooling, minutes, key=lambda point: point[0])
        return min(lows[index-1] if index else 0., _at(cooling, minutes))

    result = dict(peak=peak, delay=delay, cooling_minutes=horizon, departure=peak+end,
                  minimum=peak+minimum(horizon), upper=upper, lower=lower)
    if peak >= upper-EPS:
        return dict(result, action="stop", reason="peak_limit", seconds=0)
    if peak >= target-EPS and result["minimum"] >= lower-EPS:
        return dict(result, action="stop", reason="covered", seconds=0)
    if not rise:
        return None
    base = _at(rise, elapsed)
    if base is None:
        return None
    limit = floor(60 * min(maximum, horizon, rise[-1][0]-elapsed) + EPS)
    if limit < 1:
        return None

    def candidate(seconds):
        return peak + (_at(rise, elapsed + seconds/60) - base)

    # The pooled rise is monotone and the minimum over a shorter prefix
    # cannot decrease, even if the cooling curve includes a rebound.
    left, right = 1, limit
    while left < right:
        mid = (left + right) // 2
        value = candidate(mid)
        if value >= upper-EPS or (value >= target-EPS and
                                 value + minimum(horizon-mid/60) >= lower-EPS):
            right = mid
        else:
            left = mid + 1
    seconds = left
    if candidate(seconds) > upper+EPS:
        seconds -= 1
    if not seconds:
        return dict(result, action="stop", reason="peak_limit", seconds=0)
    value = candidate(seconds)
    covered = value >= target-EPS and value + minimum(horizon-seconds/60) >= lower-EPS
    if not covered and seconds == limit and value < upper-EPS and rise[-1][0]-elapsed < min(maximum, horizon):
        # Never grant extra heat just because the evidence ends.
        return None
    return dict(result, action="continue", reason="coverage" if covered else ("time_limit" if seconds == limit and value < upper-EPS else "peak_limit"),
                seconds=seconds, projected_peak=value)
