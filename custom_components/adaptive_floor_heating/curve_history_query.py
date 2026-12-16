"""Read curve history snapshots; related: curve_storage.py, curve_api.py, frontend/panel.js."""

from contextlib import closing
from datetime import datetime
import json
import sqlite3

from .const import OFF_MODELS
from .curve_learning import stop_target_error, stop_target_outcome
from .curve_types import CURVE_TYPES


# Read committed history without changing learning data; related: curve_storage.py, curve_api.py.
def read_cycles(path, limit: int, curve_type: str | None, accepted: bool | None,
                offset: int, snapshot: int | None, heating_only: bool, *,
                safe_evidence, raw_retention_days: int, cycle_retention_days: int) -> dict:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        latest_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM cycles").fetchone()[0]
        snapshot = latest_row if snapshot is None else snapshot
        # Hide retired curve types from every analysis page and JSON export.
        # Legacy rows remain in SQLite for compatibility but are never active data.
        placeholders = ",".join("?" for _ in CURVE_TYPES)
        clauses, parameters = [f"curve_type IN ({placeholders})"], list(CURVE_TYPES)
        if heating_only:
            clauses.append("curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')")
        if curve_type is not None:
            clauses.append("curve_type=?")
            parameters.append(curve_type)
        if accepted is not None:
            clauses.append("accepted=?")
            parameters.append(int(accepted))
        clauses.append("rowid<=?")
        parameters.append(snapshot)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = conn.execute("SELECT count(*) FROM cycles" + where, parameters).fetchone()[0]
        rows = conn.execute("SELECT * FROM cycles" + where +
                            " ORDER BY ended_at DESC, rowid DESC LIMIT ? OFFSET ?",
                            [*parameters, limit, offset]).fetchall()
        cycles = []
        for row in rows:
            cycle = dict(row)
            cycle["accepted"] = bool(cycle["accepted"])
            raw = conn.execute("SELECT bucket_index,delta_c FROM cycle_buckets "
                               "WHERE cycle_id=? AND curve_type=? ORDER BY bucket_index",
                               (cycle["id"], cycle["curve_type"])).fetchall()
            cycle["buckets"] = [{"index": bucket[0], "minutes": (bucket[0]+1)*5,
                                 "delta": safe_evidence(bucket[1])} for bucket in raw]
            cycle["raw_status"] = ("available" if raw else "expired" if cycle.pop("raw_pruned")
                                   else "empty" if cycle["bucket_count"] == 0 else "unavailable")
            cycle.pop("raw_pruned", None)
            try:
                analysis = json.loads(cycle.pop("analysis_json") or "null")
                cycle["analysis"] = analysis if isinstance(analysis, dict) else None
            except (ValueError, TypeError):
                cycle["analysis"] = None
            # Read the original stop target even for records whose raw buckets have expired.
            # Related: curve_learning.py stop_target_error, frontend/panel.js.
            if (cycle["curve_type"] in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING", "SUNRISE_HEATING")
                    and cycle["off_at"] and cycle["peak_at"] and cycle["peak_at"] >= cycle["off_at"]):
                error = stop_target_error(cycle["target_peak_temperature"], cycle["peak_temperature"])
            else:
                error = None
            cycle["stop_target_error"] = error
            cycle["stop_target_outcome"] = stop_target_outcome(error)
            # Timestamps are exact stored UTC values; legacy durations need no temperature reconstruction.
            for field, end, start in (("heating_duration_minutes", "off_at", "started_at"),
                                      ("peak_delay_minutes", "peak_at", "off_at")):
                if cycle[field] is None and cycle[end] and cycle[start]:
                    try:
                        cycle[field] = (datetime.fromisoformat(cycle[end])-datetime.fromisoformat(cycle[start])).total_seconds()/60
                    except (ValueError, TypeError):
                        cycle[field] = None
            cycles.append(cycle)
        # Aggregate covers every committed comparison, independently of list limits and raw TTL.
        accuracy = conn.execute("SELECT comparison_count,absolute_error_total FROM prediction_accuracy WHERE model='curve'").fetchone()
        model_accuracy = {model: {"count": count, "mean_absolute_error": total_error/count if count else None}
                          for model, count, total_error in conn.execute(
                              "SELECT model,comparison_count,absolute_error_total FROM prediction_accuracy WHERE model IN (?,?,?)", OFF_MODELS)}
        paired_accuracy = {model: {"count": count, "mean_absolute_error": total_error / count}
                           for model, count, total_error in conn.execute("""
                               SELECT model,comparison_count,absolute_error_total FROM prediction_accuracy
                               WHERE model IN ('hybrid_paired','hybrid_summary') AND comparison_count > 0
                           """)}
        # Count confirmed coverage even when residual control abstained; related: runtime.py and panel.js.
        coverage = {available: count for available, count in conn.execute(
            """SELECT json_extract(analysis_json, '$.prediction_comparison.off_control.forecast_available'),
                      count(*) FROM cycles""" + where + """
               AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
               AND json_valid(analysis_json) AND peak_at IS NOT NULL
               GROUP BY 1""", parameters) if available in (0, 1)}
        stop_counts = {"overshoot": 0, "within": 0, "undershoot": 0}
        total_overshoot = 0.0
        for target, peak in conn.execute(
            """SELECT target_peak_temperature, peak_temperature FROM cycles""" + where + """
               AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
               AND accepted=1 AND off_reason='PREDICTIVE_STOP'
               AND off_at IS NOT NULL AND peak_at>=off_at
               AND target_peak_temperature IS NOT NULL AND peak_temperature IS NOT NULL""", parameters):
            error = stop_target_error(target, peak)
            outcome = stop_target_outcome(error)
            if outcome is not None:
                stop_counts[outcome] += 1
                if outcome == "overshoot":
                    total_overshoot += error
        return {"status": "ready", "unit": "°C", "cycles": cycles,
                "accuracy": {"count": accuracy[0] if accuracy else 0,
                             "mean_absolute_error": accuracy[1]/accuracy[0] if accuracy and accuracy[0] else None},
                "accuracy_by_model": model_accuracy,
                "hybrid_summary_accuracy": paired_accuracy,
                "residual_coverage": {"predicted": coverage.get(1, 0), "withheld": coverage.get(0, 0)},
                "stop_accuracy": {**stop_counts,
                                  "mean_overshoot": (total_overshoot / stop_counts["overshoot"]
                                                     if stop_counts["overshoot"] else None)},
                "total": total, "limit": limit, "offset": offset,
                "snapshot": snapshot, "raw_retention_days": raw_retention_days,
                "cycle_retention_days": cycle_retention_days}
