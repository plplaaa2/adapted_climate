"""Walk forward through a local learning export. Related: departure_cooling.py,
start_learning.py and tests/components/adaptive_floor_heating/test_departure_cooling.py.
Run from the project root with python -m tests.morning_replay <learning-export.json>.
"""
from argparse import ArgumentParser
from datetime import datetime
import json
from pathlib import Path
from statistics import mean

from custom_components.adaptive_floor_heating.departure_cooling import forecast_remaining
from custom_components.adaptive_floor_heating.start_learning import cooling_bins, finite


def _segment(row):
    return row.get("below_target_cooling") or {}


def _stamp(value):
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError("Expected an offset-aware timestamp")
    return when.timestamp()


def _trace(row):
    """Stop before a gap or saving rebound, without discarding earlier comparisons."""
    previous = None
    for sample in _segment(row)["samples"]:
        seconds, temp = sample.get("seconds"), sample.get("temperature")
        if not finite(seconds) or not finite(temp) or seconds < 0:
            break
        if previous is None:
            if seconds > 30:
                break
        elif (not 0 < seconds - previous["seconds"] <= 330
              or (row.get("sunrise_saving") and temp > previous["temperature"] + 1e-6)):
            break
        yield sample
        previous = sample


def _training_row(row):
    """Sensitivity check only. Do not change evaluation traces or source records."""
    segment = _segment(row)
    samples = []
    for sample in _trace(row):
        if samples and sample["temperature"] > samples[-1]["temperature"] + 1e-6:
            break
        samples.append(sample)
    return dict(row, below_target_cooling=dict(segment, samples=samples))


def replay(rows, minutes, *, trim_training=False):
    """Score a fixed horizon only when the actual heater stayed off through it."""
    ordered = sorted((r for r in rows if _segment(r).get("samples") and r.get("completed")
                      and r.get("preset") == "home" and not r.get("possible_solar_gain")
                      and not r.get("exclusion_reason") and r.get("cooling_eligible", True)),
                     key=lambda row: _stamp(_segment(row)["started_at"]))
    errors, baseline, lows, shortfalls = [], [], [], []
    observed = issued = 0
    for i, row in enumerate(ordered):
        now = _stamp(_segment(row)["started_at"])
        history = [h for h in ordered[:i] if _segment(h).get("ended_at")
                   and _stamp(_segment(h)["ended_at"]) < now]
        samples = list(_trace(row))
        if not samples:
            continue
        initial = samples[0]["temperature"]
        training = history[-200:]
        if trim_training:
            training = [_training_row(h) for h in training]
        prediction = forecast_remaining(cooling_bins(training), initial, 0, minutes)
        issued += int(prediction is not None)
        end = next((j for j, sample in enumerate(samples)
                    if abs(sample["seconds"] - minutes * 60) <= 30), None)
        if end is None:
            continue
        observed += 1
        if prediction is None:
            continue
        actual = samples[end]["temperature"]
        minimum = min(s["temperature"] for s in samples[:end + 1])
        floor = row["target_temperature"] - min(.5, row["cold_tolerance"])
        errors.append(abs(actual - prediction.at_deadline))
        baseline.append(abs(actual - initial))
        lows.append(abs(minimum - prediction.minimum))
        shortfalls.append(max(0, floor - minimum))

    def average(values):
        return round(mean(values), 4) if values else None

    return dict(minutes=minutes, traces=len(ordered), forecasts=issued,
                observed=observed, compared=len(errors), mae=average(errors),
                unchanged_mae=average(baseline), minimum_mae=average(lows),
                within_02=sum(error <= .20001 for error in errors),
                below_floor=sum(value > .00001 for value in shortfalls),
                worst_error=round(max(errors), 4) if errors else None)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--trim-training", action="store_true",
                        help="Exclude past rebounds from training only, retaining identical evaluation data.")
    args = parser.parse_args()
    rows = json.loads(args.export.read_text(encoding="utf-8-sig"))["heating_holds"]["rows"]
    for horizon in (30, 60, 120, 180):
        print(json.dumps(replay(rows, horizon, trim_training=args.trim_training)))
