"""Persist per-entry curve standards and recent raw buckets; related: curve_learning.py, runtime.py."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import closing
from datetime import UTC, datetime, timedelta
import logging
import json
from copy import deepcopy
from pathlib import Path
import sqlite3
from math import isfinite

from .curve_learning import (
    BUCKET_SECONDS, CURVE_TYPES, HYBRID_BIN_MINUTES, MAX_HYBRID_RUNTIME_MINUTES,
    MAX_RESIDUAL_RISE, MAX_RUNTIME_SUMMARY_RISE, NEW_CYCLE_WEIGHT, RUNTIME_SAMPLE_QUALITY,
    CurveResult, CurveStandards, StopTargetSample, cooling_decline_profile, heating_outcome,
    stop_target_error, stop_target_outcome,
)
from .curve_memory import CurveMemory
from . import curve_history_query
from .start_feedback import feedback_result
from .start_learning import cooling_bins, delay_errors, finite, load_starts, start_result, start_summary
from .start_minimum import minimum_errors
from . import operation_history_storage
from .peak_prediction import control_holds, heating_outdoor_bucket, long_term_control_supported, solar_excess, valid_peak_snapshot
from .peak_prediction import sample as peak_sample
from .off_response import MAX_OFF_PROFILES, valid_profile
from .history import PEAK_CONFIRM_DROP, PEAK_CONFIRM_EXTRA_DROP, PEAK_CONFIRM_REPORTS
from .const import DEFAULT_PEAK_OBSERVATION_HOURS, OFF_MODELS

_LOGGER = logging.getLogger(__name__)
# Keep databases opened by the manual exclusion branch readable. Related: test_curve_storage.py.
SCHEMA_VERSION = 22
# Retain raw evidence and its owning cycle together; related: curve_api.py and panel.js.
RAW_RETENTION_DAYS = 120
CYCLE_RETENTION_DAYS = 120
HEATER_HISTORY_BACKFILL = "operation_history_backfill"
FORECAST_HISTORY_BACKFILL = "operation_forecast_backfill"
OUTDOOR_COOLING_MEMORY = "outdoor_cooling"
PEAK_COOLING_WEATHER = "peak_cooling_weather"
HYBRID_RESIDUAL_MEMORY = "hybrid_residual_measured"
RUNTIME_RISE_MEMORY = "runtime_rise_measured"
HYBRID_DURATION_MEMORY = "hybrid_duration"
RUNTIME_DURATION_MEMORY = "runtime_duration"
HEATING_METRIC_WINDOW = 10
PEAK_ERROR_TOLERANCE = 0.3
_SUNRISE_RUNTIME_FILTER = """curve_type='SUNRISE_HEATING' AND off_at IS NOT NULL
    AND peak_at>=off_at AND peak_temperature>start_temperature
    AND json_extract(analysis_json,'$.sunrise_peak_excess.first_at') IS NULL
    AND (json_extract(analysis_json,'$.sunrise_peak_excess.sunrise_at') IS NULL
         OR unixepoch(peak_at)<json_extract(analysis_json,'$.sunrise_peak_excess.sunrise_at'))"""


# Store bounded model summaries independently of cycle history; related: curve_learning.py.
def _summary_payload(groups: dict[str, CurveMemory]) -> str:
    return json.dumps({group: memory.dump() for group, memory in groups.items() if memory.current},
                      allow_nan=False)


def _restore_summary(payload: str, groups: dict[str, CurveMemory], max_index: int | None,
                     max_delta: float = 3.0) -> None:
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError("Invalid summary groups")
    restored = {}
    for group in groups.keys() & data.keys():
        memory = CurveMemory.restore(data[group], max_delta=max_delta)
        if memory.responses or (max_index is not None and
                                any(index > max_index for index in memory.current.keys() | memory.long_term.keys())):
            raise ValueError("Invalid summary bins")
        restored[group] = memory
    groups.update(restored)


def _stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


# Derive the ON-to-rise delay from preserved five-minute reports; related: curve_learning.py.
# Store diagnostic evidence independently of raw TTL; related: curve_learning.py, curve_api.py.
def _safe_evidence(value):
    if isinstance(value, float) and not isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _safe_evidence(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_evidence(item) for item in value]
    return value


def _learning_state(memory, result: CurveResult) -> dict:
    """Freeze promotion gates with the cycle, independent of raw TTL; related: curve_memory.py, panel.js."""
    return {"diagnostics": memory.diagnostics(result.ended_at),
            "promotion": memory.promotion_diagnostics(result.ended_at),
            "current": [{"index": index, "delta": memory.current[index].mean,
                         "samples": memory.current[index].samples}
                        for index in sorted(result.buckets) if index in memory.current]}


class CurveStore:
    """Serialize SQLite work in a worker thread so HA's event loop stays free."""

    def __init__(self, hass, entry_id: str,
                 max_peak_wait_minutes: float = DEFAULT_PEAK_OBSERVATION_HOURS * 60) -> None:
        # HA config.path keeps the database in its private .storage directory.
        self.path = Path(hass.config.path(".storage", f"adaptive_floor_heating_{entry_id}_curves.sqlite3"))
        self.lock = asyncio.Lock()
        self.max_peak_wait_minutes = max_peak_wait_minutes
        self.model = CurveStandards(max_peak_wait_minutes)
        self.sunrise_runtime_model = CurveStandards(max_peak_wait_minutes)
        self.heating_metrics: dict = {}
        self.control_feedback: list = []
        self.common_on_curve: list[dict] = []
        self.start_records = []
        self.start_summary = start_summary([])
        self.peak_bins = {}
        self.below_bins = {}
        self.solar_history = []
        self.morning_holds = []

    # Summarize committed heating history; related: sensor.py and runtime.py.
    def _read_heating_metrics(self, conn: sqlite3.Connection | None = None) -> dict:
        if conn is None:
            with closing(self._connect()) as connection:
                return self._read_heating_metrics(connection)
        rows = conn.execute("""
            SELECT COALESCE(heating_duration_minutes,(julianday(off_at)-julianday(started_at))*1440),
                   quality_reason, analysis_json
            FROM cycles
            WHERE curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING') AND off_at IS NOT NULL
            ORDER BY off_at DESC, rowid DESC
        """)
        latest_duration = latest_error = None
        durations, errors = [], []
        for duration, reason, payload in rows:
            if type(duration) not in (int, float) or not isfinite(duration) or duration <= 0:
                continue
            try:
                analysis = json.loads(payload or "{}") or {}
                comparison = analysis.get("prediction_comparison") or {}
                predicted = comparison.get("predictions", {}).get("curve")
                actual = comparison.get("actual_peak")
                error = predicted - actual if all(
                    type(value) in (int, float) and isfinite(value) for value in (predicted, actual)
                ) else None
            except (ValueError, TypeError, AttributeError):
                analysis, error = {}, None
            if error is not None and not isfinite(error):
                error = None
            if latest_duration is None:
                latest_duration, latest_error = duration, error
            if len(durations) < HEATING_METRIC_WINDOW and reason in RUNTIME_SAMPLE_QUALITY and not analysis.get("sunrise_saving"):
                durations.append(duration)
            if len(errors) < HEATING_METRIC_WINDOW and error is not None:
                errors.append(abs(error))
            if len(durations) == len(errors) == HEATING_METRIC_WINDOW:
                break
        return {
            "last_heating_duration": latest_duration,
            "average_heating_duration": sum(durations) / len(durations) if durations else None,
            "last_peak_error": latest_error,
            "mean_absolute_peak_error": sum(errors) / len(errors) if errors else None,
            "peak_prediction_accuracy": (
                100 * sum(error <= PEAK_ERROR_TOLERANCE + 1e-9 for error in errors) / len(errors)
                if errors else None
            ),
            "duration_count": len(durations),
            "comparison_count": len(errors),
        }

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _open_sync(self) -> tuple:
        with closing(self._connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_history (
                    kind TEXT NOT NULL, recorded_at REAL NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(kind, recorded_at)
                );
                CREATE INDEX IF NOT EXISTS operation_history_time ON operation_history(recorded_at);
                CREATE TABLE IF NOT EXISTS natural_cooling (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id TEXT NOT NULL UNIQUE,
                    confirmed_at REAL NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cycles (
                    id TEXT NOT NULL, curve_type TEXT NOT NULL,
                    start_reason TEXT NOT NULL, off_reason TEXT NOT NULL,
                    end_reason TEXT NOT NULL, mode TEXT NOT NULL,
                    started_at TEXT NOT NULL, off_at TEXT, peak_at TEXT,
                    ended_at TEXT NOT NULL, accepted INTEGER NOT NULL,
                    quality_reason TEXT NOT NULL,
                    PRIMARY KEY (id, curve_type)
                );
                CREATE TABLE IF NOT EXISTS cycle_buckets (
                    cycle_id TEXT NOT NULL, curve_type TEXT NOT NULL,
                    bucket_index INTEGER NOT NULL, delta_c REAL NOT NULL,
                    PRIMARY KEY (cycle_id, curve_type, bucket_index),
                    FOREIGN KEY (cycle_id, curve_type) REFERENCES cycles(id, curve_type)
                        ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS curve_buckets (
                    curve_type TEXT NOT NULL, bucket_index INTEGER NOT NULL,
                    mean_delta_c REAL NOT NULL, sample_count INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (curve_type, bucket_index)
                );
                CREATE TABLE IF NOT EXISTS curve_features (
                    curve_type TEXT PRIMARY KEY, residual_mean REAL NOT NULL,
                    residual_count INTEGER NOT NULL, peak_delay_mean REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outdoor_cooling_buckets (
                    outdoor_group TEXT NOT NULL, bucket_index INTEGER NOT NULL,
                    mean_delta_c REAL NOT NULL, sample_count INTEGER NOT NULL,
                    PRIMARY KEY (outdoor_group, bucket_index)
                );
                CREATE INDEX IF NOT EXISTS idx_cycles_ended ON cycles(ended_at);
                CREATE TABLE IF NOT EXISTS off_response_profiles (
                    cycle_id TEXT NOT NULL, curve_type TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (cycle_id, curve_type)
                );
                CREATE TABLE IF NOT EXISTS curve_memory (
                    curve_type TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime_average (
                    cycle_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT NOT NULL,
                    minutes REAL NOT NULL, admission_floor REAL NOT NULL, included INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sunrise_runtime_average (
                    cycle_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT NOT NULL,
                    minutes REAL NOT NULL, admission_floor REAL NOT NULL, included INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS prediction_accuracy (
                    model TEXT PRIMARY KEY,
                    comparison_count INTEGER NOT NULL,
                    absolute_error_total REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS heating_holds (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cycle_counts (
                    curve_type TEXT NOT NULL, accepted INTEGER NOT NULL, total INTEGER NOT NULL,
                    PRIMARY KEY (curve_type, accepted)
                );
                CREATE TABLE IF NOT EXISTS common_on_buckets (
                    bucket_index INTEGER PRIMARY KEY, seed_rise REAL,
                    sample_count INTEGER NOT NULL DEFAULT 0, total_rise REAL NOT NULL DEFAULT 0,
                    min_rise REAL, max_rise REAL
                );
                CREATE TABLE IF NOT EXISTS common_on_cycles (
                    cycle_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS pending_tracker (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    saved_at REAL NOT NULL,
                    payload TEXT NOT NULL
                );
            """)
            existing = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
            if existing is not None and int(existing[0]) not in range(1, SCHEMA_VERSION + 1):
                raise ValueError("Unsupported curve database version")
            version = int(existing[0]) if existing is not None else 0
            # Schema 4 permits observed dips and optional thermal context; existing payloads stay intact.
            # Related: curve_learning.py and model_operation.md.
            columns = {row[1] for row in conn.execute("PRAGMA table_info(cycles)")}
            if "control_learning_hold" not in columns:
                conn.execute("ALTER TABLE cycles ADD COLUMN control_learning_hold TEXT")
            if "preset" not in columns:
                conn.execute("ALTER TABLE cycles ADD COLUMN preset TEXT NOT NULL DEFAULT 'unknown'")
            # Nullable evidence keeps legacy omissions honest; related: curve_api.py, panel.js.
            for name, sql_type in {
                "start_temperature": "REAL", "outdoor_temperature": "REAL", "off_temperature": "REAL",
                "outdoor_mean": "REAL", "outdoor_end": "REAL",
                "peak_temperature": "REAL", "slope_at_off": "REAL", "residual_rise": "REAL",
                "peak_delay_minutes": "REAL", "heating_duration_minutes": "REAL",
                "heating_lag_minutes": "REAL",
                "bucket_count": "INTEGER", "analysis_json": "TEXT",
                # Preserve legacy rows with unknown goals; related: curve_learning.py, runtime.py.
                "target_peak_temperature": "REAL", "observed_peak_temperature": "REAL",
                "heating_outcome": "TEXT", "outcome_weight": "REAL",
                "raw_pruned": "INTEGER NOT NULL DEFAULT 0",
            }.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE cycles ADD COLUMN {name} {sql_type}")
            if version < 13:
                # Restore measured lag from retained raw bins and keep old unknown zeros null.
                # Related: curve_learning.py and runtime.py predictive ON.
                conn.execute("UPDATE cycles SET heating_lag_minutes=NULL WHERE heating_lag_minutes=0")
                pending_lags = conn.execute(
                    """SELECT id,curve_type FROM cycles WHERE heating_lag_minutes IS NULL
                       AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')"""
                ).fetchall()
                for cycle_id, curve_type in pending_lags:
                    buckets = conn.execute(
                        """SELECT bucket_index,delta_c FROM cycle_buckets
                           WHERE cycle_id=? AND curve_type=? ORDER BY bucket_index""",
                        (cycle_id, curve_type),
                    )
                    lag = CurveStandards.runtime_lag_from_buckets(buckets)
                    if lag is not None:
                        conn.execute(
                            "UPDATE cycles SET heating_lag_minutes=? WHERE id=? AND curve_type=?",
                            (lag, cycle_id, curve_type),
                        )
            conn.execute("""UPDATE cycles SET bucket_count=(
                SELECT count(*) FROM cycle_buckets b WHERE b.cycle_id=cycles.id
                AND b.curve_type=cycles.curve_type) WHERE bucket_count IS NULL AND EXISTS (
                SELECT 1 FROM cycle_buckets b WHERE b.cycle_id=cycles.id AND b.curve_type=cycles.curve_type)
            """)
            if version < 12:
                # Preserve lifetime totals when their detail rows expire.
                # Related: curve_learning.py and diagnostics.py.
                conn.execute("""INSERT OR IGNORE INTO cycle_counts
                    SELECT curve_type, accepted, count(*) FROM cycles GROUP BY curve_type, accepted""")
            conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('version', ?)", (str(SCHEMA_VERSION),))
            rows = conn.execute(
                "SELECT curve_type, bucket_index, mean_delta_c, sample_count FROM curve_buckets"
            ).fetchall()
            counts = conn.execute(
                "SELECT curve_type, accepted, total FROM cycle_counts"
            ).fetchall()
            features = conn.execute(
                "SELECT curve_type, residual_mean, residual_count, peak_delay_mean FROM curve_features"
            ).fetchall()
            profiles = self._profile_rows(conn)
            memories = conn.execute("SELECT curve_type, payload FROM curve_memory").fetchall()
            if version < 15:
                self._rebuild_control_learning(conn)
                memories = conn.execute("SELECT curve_type, payload FROM curve_memory").fetchall()
            runtime_samples, peak_samples, shortfalls, held_shortfalls, stop_targets = self._control_samples(conn)
            average = self._runtime_average_state(conn)
            memories.append(("runtime_average_state", json.dumps(average)))
            outdoor_cooling = conn.execute(
                "SELECT outdoor_group, bucket_index, mean_delta_c, sample_count FROM outdoor_cooling_buckets"
            ).fetchall()
            return (rows, counts, features, profiles, memories, runtime_samples, peak_samples,
                    shortfalls, held_shortfalls, stop_targets, outdoor_cooling,
                    self._control_feedback(conn), self._sunrise_runtime(conn))

    # Rebuild retained OFF evidence from the same candidates on migration and save.
    # Related: peak_prediction.py, runtime.py, frontend/panel.js.
    @staticmethod
    def _control_candidates(conn):
        rows = conn.execute("""SELECT rowid,start_temperature,off_temperature,peak_temperature,
            COALESCE(heating_duration_minutes,(julianday(off_at)-julianday(started_at))*1440),
            outdoor_temperature,CAST(strftime('%s',ended_at) AS REAL),outcome_weight,
            (julianday(peak_at)-julianday(off_at))*1440, off_at, accepted, outdoor_mean, outdoor_end,
            unixepoch(started_at), unixepoch(off_at), unixepoch(peak_at),
            CASE WHEN json_valid(analysis_json) THEN json_extract(analysis_json,'$.sunrise_peak_excess') END
            FROM cycles WHERE preset!='away' AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
            AND quality_reason IN (?,?,?) AND peak_at>=off_at ORDER BY ended_at,rowid""",
            RUNTIME_SAMPLE_QUALITY)
        candidates = {}
        # Reuse measured sunrises without editing archived observations. Related: peak_prediction.py.
        sunrises = set()
        for rowid, *features, delay, off_at, accepted, mean, end, start, off, peak_at, raw in rows:
            evidence = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
            sunrise = evidence.get("sunrise_at")
            if type(sunrise) in (int, float) and isfinite(sunrise):
                sunrises.add(sunrise)
            item = peak_sample(*features)
            if item is not None and delay is not None and off is not None:
                candidates[rowid] = {**item, "delay": delay, "off_at": off_at,
                                     "off_timestamp": off,
                                     "solar_excess": solar_excess(evidence, sunrises, start, peak_at, item["peak"]),
                                     "accepted": bool(accepted), "outdoor_mean": mean, "outdoor_end": end}
        return candidates

    def _rebuild_control_learning(self, conn, *, preserve_global=False):
        candidates = self._control_candidates(conn)
        holds = control_holds(candidates)
        conn.executemany("UPDATE cycles SET control_learning_hold=? WHERE rowid=?",
                         [(hold, rowid) for rowid, hold in holds.items()])
        runtime, peaks, shortfalls, held_shortfalls, stop_targets = self._control_samples(conn)
        summary = CurveStandards(self.max_peak_wait_minutes)
        for item in peaks:
            summary.learn_runtime_rise({**item, "outdoor": item["outdoor_mean"]})
            summary.learn_hybrid_residual(item)
        # Build the seasonal layer separately so recent-only samples cannot influence promotions.
        # Related: peak_prediction.py, curve_learning.py and curve_memory.py.
        admitted = list({item["off_at"]: item for rowid, item in candidates.items()
                         if holds[rowid] is None and item["accepted"]}.values())
        admitted.sort(key=lambda item: item["completed"])
        seasonal = CurveStandards(self.max_peak_wait_minutes)
        for item in admitted:
            if long_term_control_supported(item, admitted, HYBRID_BIN_MINUTES):
                seasonal.learn_runtime_rise(item, groups=("GLOBAL",))
                seasonal.learn_hybrid_residual(item, groups=("GLOBAL",))
            for field, learn in (("outdoor_mean", seasonal.learn_runtime_rise),
                                 ("outdoor_end", seasonal.learn_hybrid_residual)):
                if long_term_control_supported(item, admitted, HYBRID_BIN_MINUTES, weather_field=field):
                    learn(item, groups=(heating_outdoor_bucket(item[field]),))
        for key in ("runtime_rise_memory", "runtime_duration_memory",
                    "hybrid_residual_memory", "hybrid_duration_memory"):
            recent, qualified = getattr(summary, key), getattr(seasonal, key)
            for group, memory in recent.items():
                memory.long_term = qualified[group].long_term
            for group, memory in qualified.items():
                recent.setdefault(group, memory)
        payloads = self._off_summary_payloads(summary)
        if preserve_global:
            # Keep common summaries whose historical source cycles have expired; related: cleanup().
            conn.executemany("""INSERT INTO curve_memory VALUES (?,?)
                ON CONFLICT(curve_type) DO UPDATE SET payload=
                    CASE WHEN json_valid(curve_memory.payload) THEN
                        CASE WHEN json_type(curve_memory.payload,'$.GLOBAL')='object'
                            THEN json_set(excluded.payload,'$.GLOBAL',json_extract(curve_memory.payload,'$.GLOBAL'))
                            ELSE excluded.payload END
                        ELSE excluded.payload END""", payloads)
        else:
            conn.executemany("INSERT OR REPLACE INTO curve_memory VALUES (?,?)", payloads)
        return runtime, peaks, shortfalls, held_shortfalls, stop_targets, summary

    # Freeze admission against completed evidence available before ON; preserve across raw/cycle TTL.
    # Related: curve_learning.py runtime_shutdown_limits, runtime.py and learning reset.
    @staticmethod
    def _runtime_average_state(conn, *, sunrise=False):
        table = "sunrise_runtime_average" if sunrise else "runtime_average"
        candidates = conn.execute("""SELECT id, started_at, ended_at, heating_duration_minutes
            FROM cycles WHERE accepted=1 AND preset!='away' AND control_learning_hold IS NULL
            AND peak_at IS NOT NULL AND heating_duration_minutes>0 AND """ + (
                _SUNRISE_RUNTIME_FILTER if sunrise else "curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')"
            ) + " ORDER BY ended_at,rowid").fetchall()
        # Revoke retained evidence quarantined by a later control-quality rebuild.
        if sunrise:
            conn.execute("""DELETE FROM sunrise_runtime_average WHERE cycle_id IN (
                SELECT id FROM cycles WHERE curve_type='SUNRISE_HEATING'
                AND (control_learning_hold IS NOT NULL OR NOT COALESCE(("""
                + _SUNRISE_RUNTIME_FILTER + "), 0)))")
        else:
            conn.execute("""DELETE FROM runtime_average WHERE cycle_id IN
                (SELECT id FROM cycles WHERE control_learning_hold IS NOT NULL)""")
        for cycle_id, started, ended, minutes in candidates:
            if conn.execute(f"SELECT 1 FROM {table} WHERE cycle_id=?", (cycle_id,)).fetchone():
                continue
            prior = conn.execute(f"""SELECT minutes FROM {table}
                WHERE included=1 AND ended_at<? ORDER BY ended_at DESC,cycle_id DESC LIMIT 10""",
                (started,)).fetchall()
            floor = .6 * sum(row[0] for row in prior) / len(prior) if prior else 0.0
            conn.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?)",
                         (cycle_id, started, ended, minutes, floor, int(minutes + 1e-9 >= floor)))
        samples = conn.execute(f"""SELECT minutes FROM {table} WHERE included=1
            ORDER BY ended_at DESC,cycle_id DESC LIMIT 10""").fetchall()
        count = conn.execute("SELECT count(*) FROM sunrise_runtime_average" if sunrise else """
            SELECT COALESCE(sum(total),0) FROM cycle_counts
            WHERE accepted=1 AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')""").fetchone()[0]
        return {"samples": [row[0] for row in samples], "accepted_cycles": count}

    # Restore confirmed saving cycles without mixing them into regular runtime learning.
    # Related: curve_learning.py SUNRISE_HEATING and runtime.py predictive OFF.
    def _sunrise_runtime(self, conn):
        rows = conn.execute("""SELECT heating_duration_minutes, peak_temperature-start_temperature,
                   heating_lag_minutes, outdoor_mean, CAST(strftime('%s',ended_at) AS REAL), outcome_weight,
                   CASE WHEN target_peak_temperature IS NOT NULL AND peak_temperature IS NOT NULL
                        THEN max(0.1, 1.0-abs(target_peak_temperature-peak_temperature)) END,
                   start_temperature, off_temperature, peak_temperature, outdoor_end
            FROM cycles WHERE accepted=1 AND preset!='away' AND control_learning_hold IS NULL
            AND heating_duration_minutes>0 AND """
            + _SUNRISE_RUNTIME_FILTER + " ORDER BY ended_at,rowid").fetchall()
        state = self._runtime_average_state(conn, sunrise=True)
        model = CurveStandards(self.max_peak_wait_minutes)
        # Keep qualified sunrise peaks separate for short-duration fallback only.
        # Related: peak_prediction.py, predictive_off_control.py, curve_learning.py.
        model.load_runtime_samples([row[:7] for row in rows])
        for row in rows[-200:]:
            item = peak_sample(row[7], row[8], row[9], row[0], row[10], row[4], row[5])
            if item is not None:
                model.peak_samples.append(item)
        model.runtime_average_samples = state["samples"]
        model.runtime_accepted_cycles = state["accepted_cycles"]
        return model

    @staticmethod
    def _control_feedback(conn):
        rows = conn.execute("""SELECT analysis_json FROM cycles
            WHERE control_learning_hold IS NULL AND accepted=1
            AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
            AND json_extract(analysis_json,'$.control_feedback')=1
            ORDER BY ended_at DESC,rowid DESC LIMIT 200""")
        return [json.loads(row[0])["prediction_comparison"] for row in reversed(rows.fetchall())]

    @staticmethod
    def _control_samples(conn):
            # Reconstruct the curve-only target error weight without changing stored outcomes.
            # Related: curve_learning.py runtime sample loading.
            runtime_samples = conn.execute(
                """SELECT COALESCE(heating_duration_minutes,(julianday(off_at)-julianday(started_at))*1440),
                          peak_temperature-start_temperature, heating_lag_minutes,
                          outdoor_mean, CAST(strftime('%s', ended_at) AS REAL), outcome_weight,
                          CASE WHEN target_peak_temperature IS NOT NULL AND peak_temperature IS NOT NULL
                               THEN max(0.1, 1.0-abs(target_peak_temperature-peak_temperature)) END
                   FROM cycles
                   WHERE curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING') AND preset!='away'
                     AND off_at IS NOT NULL AND start_temperature IS NOT NULL
                     AND peak_temperature IS NOT NULL AND peak_at >= off_at
                     AND quality_reason IN (?,?,?) AND control_learning_hold IS NULL
                   ORDER BY ended_at, rowid""", RUNTIME_SAMPLE_QUALITY
            ).fetchall()
            # Restore only accepted confirmed outcomes; legacy missing outdoor remains unknown.
            # Related: peak_prediction.py, curve_learning.py.
            peak_rows = conn.execute("""SELECT start_temperature, off_temperature, peak_temperature,
COALESCE(heating_duration_minutes,(julianday(off_at)-julianday(started_at))*1440), outdoor_end,
                CAST(strftime('%s', ended_at) AS REAL), outcome_weight, outdoor_mean,
                (julianday(peak_at)-julianday(off_at))*1440 FROM cycles
                WHERE accepted=1 AND preset!='away' AND peak_at IS NOT NULL AND control_learning_hold IS NULL
                AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
                ORDER BY ended_at,rowid""")
            peak_samples = deque(maxlen=200)
            for row in peak_rows:
                # Keep measured delay with each live duration sample. Related: history.py, runtime.py.
                item = peak_sample(*row[:-2])
                if item is None:
                    continue
                peak_samples.append({**item, "outdoor_mean": row[-2], "delay": row[-1]})
            shortfalls = conn.execute("""SELECT heating_duration_minutes, start_temperature,
                target_peak_temperature, outdoor_mean, CAST(strftime('%s', ended_at) AS REAL)
                FROM cycles WHERE off_reason='PREDICTIVE_STOP'
                AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
                AND quality_reason NOT IN ('SUNRISE_SAVING','SUNRISE_PEAK_EXCESS')
                AND NOT EXISTS (
                    SELECT 1 FROM json_each(cycles.analysis_json, '$.checks') AS checks
                    WHERE json_extract(checks.value, '$.code') IN
                        ('HEATING_RUNTIME_BELOW_MINIMUM','INSUFFICIENT_ON_BUCKETS')
                    AND json_extract(checks.value, '$.passed')=0
                )
                AND control_learning_hold IS NULL
                AND heating_outcome IN ('missed','restarted_below_target')
                AND heating_duration_minutes > 0 AND start_temperature IS NOT NULL
                AND target_peak_temperature IS NOT NULL ORDER BY ended_at DESC LIMIT 200""").fetchall()
            # Restore confirmed held misses at startup and after each rebuild; related: curve_learning.py.
            held_shortfalls = []
            for off_at, minutes, start, target, outdoor, ended_at, peak in conn.execute("""
                SELECT off_at, heating_duration_minutes, start_temperature, target_peak_temperature,
                       outdoor_mean, ended_at, peak_temperature
                FROM cycles WHERE control_learning_hold='INCONSISTENT_RESIDUAL'
                  AND accepted=1 AND preset!='away' AND off_reason='PREDICTIVE_STOP'
                  AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
                  AND end_reason='PEAK_CONFIRMED' AND peak_at>=off_at AND ended_at>=peak_at
                  AND heating_duration_minutes>0 AND start_temperature IS NOT NULL
                  AND target_peak_temperature IS NOT NULL
                  AND COALESCE(json_extract(analysis_json, '$.sunrise_saving'), 0)=0
                  AND NOT EXISTS (
                    SELECT 1 FROM json_each(cycles.analysis_json, '$.checks') AS checks
                    WHERE json_extract(checks.value, '$.code') IN
                        ('HEATING_RUNTIME_BELOW_MINIMUM','INSUFFICIENT_ON_BUCKETS')
                    AND json_extract(checks.value, '$.passed')=0
                  )
                ORDER BY ended_at DESC, rowid DESC"""):
                if (stop_target_outcome(stop_target_error(target, peak)) != "undershoot"
                        or heating_outdoor_bucket(outdoor) is None
                        or not all(isfinite(value) for value in (minutes, start))):
                    continue
                try:
                    off = datetime.fromisoformat(off_at).timestamp()
                    ended = datetime.fromisoformat(ended_at).timestamp()
                except (ValueError, TypeError, OSError, OverflowError):
                    continue
                held_shortfalls.append((off, minutes, start, target, outdoor, ended))
            # Derive recent stop outcomes from committed cycle evidence; related: curve_learning.py, runtime.py.
            stop_targets = []
            for off_at, ended_at, start, target, peak, outdoor, extended in conn.execute("""
                SELECT off_at, ended_at, start_temperature, target_peak_temperature, peak_temperature,
                       outdoor_mean, CASE
                           WHEN json_valid(analysis_json) THEN
                               json_extract(analysis_json, '$.prediction_comparison.off_control.action')='plan_off'
                               AND COALESCE(json_extract(analysis_json,
                                   '$.prediction_comparison.off_control.reserved_runtime_shutdown_limits.planned_by'),
                                   json_extract(analysis_json,
                                   '$.prediction_comparison.off_control.runtime_shutdown_limits.planned_by'))='shortfall'
                           ELSE 0 END
                FROM cycles
                WHERE curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING') AND preset!='away'
                  AND accepted=1 AND control_learning_hold IS NULL AND off_reason='PREDICTIVE_STOP'
                  AND off_at IS NOT NULL AND peak_at>=off_at AND start_temperature IS NOT NULL
                  AND target_peak_temperature IS NOT NULL AND peak_temperature IS NOT NULL
                  AND outdoor_mean IS NOT NULL
                ORDER BY ended_at DESC, rowid DESC LIMIT 200"""):
                error = stop_target_error(target, peak)
                if (error is not None and type(start) in (int, float) and isfinite(start)
                        and heating_outdoor_bucket(outdoor) is not None):
                    try:
                        ended = datetime.fromisoformat(ended_at).timestamp()
                    except (ValueError, TypeError, OSError, OverflowError):
                        continue
                    stop_targets.append(StopTargetSample(
                        off_at, ended, start, target, outdoor, error, bool(extended)))
            return runtime_samples, list(peak_samples), shortfalls, held_shortfalls, stop_targets

    async def open(self) -> None:
        async with self.lock:
            await self._reload_locked()

    # Refresh the model after database changes; related: runtime.py and save().
    # Publish only committed ON evidence. Related: start_learning.py, runtime.py.
    def _read_starts(self, backfill=False):
        with closing(self._connect()) as conn, conn:
            return load_starts(conn, backfill=backfill)

    # Keep DB reads out of live start decisions. Related: departure_cooling.py, solar_observation.py.
    def _read_solar_history(self):
        with closing(self._connect()) as conn:
            rows = conn.execute("""SELECT analysis_json FROM cycles
                WHERE curve_type='SOLAR_GAIN' AND accepted=1 AND preset='home'
                AND json_valid(analysis_json) ORDER BY ended_at DESC LIMIT 30""")
            return [json.loads(row[0]) for row in rows]

    # Pair confirmed heating with its own measured cooling. Related: departure_cooling.py.
    # Independent pre-ON snapshot for shadow comparisons. Never update model inputs.
    # Related: morning_optimizer.py, runtime.py, curve_history_query.py.
    def _read_v19_snapshot(self, cutoff):
        cycles = self._read_cycles_sync(400, None, True, 0, None)["cycles"]
        holds = self._read_heating_holds_sync(200, 0, None)["rows"]
        events = []
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as conn:
            for at, payload in conn.execute(
                    "SELECT recorded_at,payload FROM operation_history WHERE kind='cooling_prediction' "
                    "AND recorded_at<? ORDER BY recorded_at DESC LIMIT 10", (cutoff,)):
                data = json.loads(payload)
                if isinstance(data, dict) and data.get("status") == "ready" and data.get("trajectory"):
                    events.append(dict(kind="cooling_prediction", at=at, data=data))
        for c in cycles:
            analysis = c.get("analysis") or {}
            c["analysis"] = {k: analysis[k] for k in ("learning", "start_trace") if k in analysis}
        return cycles, holds, events

    async def v19_snapshot(self, cutoff):
        # Hold refresh replaces the list on reload, completion, cleanup and reset.
        generation = self.morning_holds
        cache = getattr(self, "_v19_cache", None)
        if cache and cache[0] is generation and cache[1] == cutoff:
            return cache[2]
        data = await asyncio.to_thread(self._read_v19_snapshot, cutoff)
        if generation is not self.morning_holds:
            return None
        self._v19_cache = (generation, cutoff, data)
        return data

    def _read_morning_holds(self):
        with closing(self._connect()) as conn:
            rows = conn.execute("""SELECT h.payload,w.start_temperature,w.off_temperature,
                    w.peak_temperature,w.peak_delay_minutes,w.outdoor_mean,c.id
                FROM heating_holds h JOIN cycles c ON c.id=h.cycle_id AND c.curve_type='COOLING'
                JOIN cycles w ON w.id=c.id AND w.curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING','SUNRISE_HEATING')
                WHERE c.accepted=1 AND c.preset='home' AND c.end_reason='TARGET_REACHED'
                AND w.accepted=1 AND w.control_learning_hold IS NULL AND w.preset='home'
                AND json_valid(h.payload) AND (w.curve_type!='SUNRISE_HEATING' OR w.residual_rise IS NOT NULL)
                ORDER BY h.sequence DESC LIMIT 60""")
            holds = []
            for payload, start, off, peak, lag, outdoor, cycle_id in rows:
                hold = json.loads(payload)
                if not isinstance(hold, dict) or not hold.get("cooling_eligible", True):
                    continue
                cooling = conn.execute("""SELECT bucket_index,delta_c FROM cycle_buckets
                    WHERE cycle_id=? AND curve_type='COOLING' ORDER BY bucket_index""", (cycle_id,))
                holds.append(dict(hold, start=start, off=off, peak=peak, lag=lag,
                                  outdoor=outdoor, cooling=dict(cooling)))
            return holds

    def _read_below_bins(self):
        with closing(self._connect()) as conn:
            rows = conn.execute("""SELECT payload FROM heating_holds WHERE json_valid(payload)
                AND json_type(payload,'$.below_target_cooling')='object' ORDER BY sequence DESC LIMIT 200""")
            return cooling_bins(json.loads(row[0]) for row in rows)

    async def _refresh_starts(self, backfill=False):
        self.start_records = await asyncio.to_thread(self._read_starts, backfill)
        self.start_summary = start_summary(self.start_records)

    async def _reload_locked(self) -> None:
        (rows, counts, features, profiles, memories, runtime_samples, peak_samples,
         shortfalls, held_shortfalls, stop_targets, outdoor_cooling, self.control_feedback,
         self.sunrise_runtime_model) = await asyncio.to_thread(self._open_sync)
        self.heating_metrics = await asyncio.to_thread(self._read_heating_metrics)
        await self._refresh_starts(backfill=True)
        self.below_bins = await asyncio.to_thread(self._read_below_bins)
        self.solar_history = await asyncio.to_thread(self._read_solar_history)
        self.morning_holds = await asyncio.to_thread(self._read_morning_holds)
        self.peak_bins = {}
        self.model = CurveStandards(self.max_peak_wait_minutes)
        self.model.load(rows)
        self.model.outdoor_cooling = {
            (group, index): (mean, count) for group, index, mean, count in outdoor_cooling
            if isinstance(index, int) and index >= 0 and isfinite(mean) and count > 0
        }
        self.model.load_runtime_samples(runtime_samples)
        self.model.peak_samples = peak_samples
        self.model.shortfall_samples = list(reversed(shortfalls))
        self.model.held_shortfall_samples = held_shortfalls
        self.model.stop_target_samples = stop_targets
        max_index = MAX_HYBRID_RUNTIME_MINUTES // HYBRID_BIN_MINUTES
        summaries = {
            OUTDOOR_COOLING_MEMORY: (self.model.outdoor_cooling_memory, None, 3),
            HYBRID_RESIDUAL_MEMORY: (self.model.hybrid_residual_memory, max_index, MAX_RESIDUAL_RISE),
            RUNTIME_RISE_MEMORY: (self.model.runtime_rise_memory, max_index, MAX_RUNTIME_SUMMARY_RISE),
            HYBRID_DURATION_MEMORY: (self.model.hybrid_duration_memory, max_index, MAX_HYBRID_RUNTIME_MINUTES),
            RUNTIME_DURATION_MEMORY: (self.model.runtime_duration_memory, max_index, MAX_HYBRID_RUNTIME_MINUTES),
        }
        for curve, payload in memories:
            # Legacy groups do not identify temperatures. Related: start_learning.py.
            if curve == PEAK_COOLING_WEATHER:
                try:
                    self.peak_bins = {int(i): [(delta, temp) for delta, temp in rows
                                              if isfinite(delta) and abs(delta) <= 3 and isfinite(temp)
                                              and -60 <= temp <= 60]
                                      for i, rows in json.loads(payload).items() if int(i) >= 0}
                except (ValueError, TypeError, AttributeError, OverflowError):
                    _LOGGER.warning("Invalid cooling weather data excluded")
                continue
            if curve == "runtime_average_state":
                state = json.loads(payload)
                self.model.runtime_average_samples = state["samples"]
                self.model.runtime_accepted_cycles = state["accepted_cycles"]
                continue
            if curve in summaries:
                try:
                    _restore_summary(payload, *summaries[curve])
                except (ValueError, TypeError, AttributeError):
                    _LOGGER.warning("Stored conditioned summary excluded: %s", curve)
                continue
            if curve not in CURVE_TYPES:
                continue
            try:
                data = json.loads(payload)
                self.model.memory[curve] = CurveMemory.restore(data)
            except (ValueError, TypeError, AttributeError):
                # A damaged Long-term layer must not discard valid Current data.
                # Related: curve_memory.py and runtime.py safety fallback.
                _LOGGER.warning("Curve memory invalid; attempting Current-only restore: %s", curve)
                try:
                    data = json.loads(payload)
                    data["long_term"] = {}
                    for group in data["responses"].values():
                        group["long_term"] = {}
                    self.model.memory[curve] = CurveMemory.restore(data)
                except (ValueError, TypeError, AttributeError, KeyError):
                    _LOGGER.warning("Stored curve memory excluded: %s", curve)
        self._load_profiles(profiles)
        for curve, mean, count, delay in features:
            if curve in CURVE_TYPES and count > 0:
                self.model.residual[curve] = (mean, count)
                self.model.peak_delay[curve] = (delay, count)
        for curve, accepted, count in counts:
            if curve in CURVE_TYPES:
                target = self.model.accepted if accepted else self.model.rejected
                target[curve] = count
        # Freeze one historical reference and bootstrap retained ON observations; related: curve_api.py.
        seed = []
        cumulative = 0.0
        for index, bucket in sorted(self.model.memory["WARM_HEATING"].long_term.items()):
            if index != len(seed) or not isfinite(bucket.mean):
                break
            cumulative += bucket.mean
            seed.append((index, cumulative))
        self.common_on_curve = await asyncio.to_thread(self._initialize_common_on_sync, seed)

    # Keep only contiguous completed ON intervals, once per physical cycle; related: curve_api.py.
    @staticmethod
    def _accumulate_common_on(conn, cycle_id, started, off, buckets):
        if off is None or not isfinite(started) or not isfinite(off) or off <= started:
            return
        points = []
        cumulative = 0.0
        for index, delta in sorted(buckets):
            if index != len(points) or type(delta) not in (int, float) or not isfinite(delta):
                break
            if started + (index + 1) * 300 > off + 1e-6:
                break
            cumulative += delta
            points.append((index, cumulative))
        if not points or not conn.execute(
            "INSERT OR IGNORE INTO common_on_cycles VALUES (?)", (cycle_id,)
        ).rowcount:
            return
        conn.executemany("""INSERT INTO common_on_buckets
            (bucket_index,sample_count,total_rise,min_rise,max_rise) VALUES (?,1,?,?,?)
            ON CONFLICT(bucket_index) DO UPDATE SET
            sample_count=sample_count+1,total_rise=total_rise+excluded.total_rise,
            min_rise=min(COALESCE(min_rise,excluded.min_rise),excluded.min_rise),
            max_rise=max(COALESCE(max_rise,excluded.max_rise),excluded.max_rise)""",
            [(index, value, value, value) for index, value in points])

    @staticmethod
    def _read_common_on(conn):
        rows = conn.execute("SELECT bucket_index,seed_rise,sample_count,total_rise,min_rise,max_rise "
                            "FROM common_on_buckets ORDER BY bucket_index").fetchall()
        return [{"index": index, "minutes": (index + 1) * 5, "seed_rise": seed,
                 "samples": count, "observed_mean": total / count if count else None,
                 "minimum": minimum, "maximum": maximum,
                 "rise": ((total + seed) / (count + 1) if seed is not None else total / count)}
                for index, seed, count, total, minimum, maximum in rows if count or seed is not None]

    def _initialize_common_on_sync(self, seed):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            initialized = conn.execute("SELECT 1 FROM schema_meta WHERE key='common_on_initialized'").fetchone()
            if not initialized:
                conn.executemany("INSERT INTO common_on_buckets (bucket_index,seed_rise) VALUES (?,?)", seed)
                conn.execute("INSERT INTO schema_meta VALUES ('common_on_initialized','1')")
            # Include eligible cycles without relearning previous IDs; related: curve_learning.py.
            cycles = conn.execute("""SELECT id,curve_type,started_at,off_at FROM cycles
                WHERE accepted=1 AND curve_type IN ('WARM_HEATING','PREDICTIVE_WARM_HEATING')
                AND off_at IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM common_on_cycles c WHERE c.cycle_id=cycles.id)
                ORDER BY started_at,id""").fetchall()
            for cycle_id, kind, started, off in cycles:
                buckets = conn.execute("SELECT bucket_index,delta_c FROM cycle_buckets "
                                       "WHERE cycle_id=? AND curve_type=? ORDER BY bucket_index",
                                       (cycle_id, kind)).fetchall()
                try:
                    self._accumulate_common_on(conn, cycle_id, datetime.fromisoformat(started).timestamp(),
                                               datetime.fromisoformat(off).timestamp(), buckets)
                except (TypeError, ValueError, OverflowError):
                    _LOGGER.warning("Invalid retained ON observation excluded")
            return self._read_common_on(conn)

    def _common_on_snapshot_sync(self):
        with closing(self._connect()) as conn:
            return self._read_common_on(conn)

    @staticmethod
    def _off_summary_payloads(model: CurveStandards) -> list[tuple[str, str]]:
        return [
            (HYBRID_RESIDUAL_MEMORY, _summary_payload(model.hybrid_residual_memory)),
            (RUNTIME_RISE_MEMORY, _summary_payload(model.runtime_rise_memory)),
            (HYBRID_DURATION_MEMORY, _summary_payload(model.hybrid_duration_memory)),
            (RUNTIME_DURATION_MEMORY, _summary_payload(model.runtime_duration_memory)),
        ]

    @staticmethod
    def _profile_rows(conn):
        return conn.execute("""SELECT p.curve_type, p.payload, c.ended_at
            FROM off_response_profiles p LEFT JOIN cycles c ON c.id=p.cycle_id AND c.curve_type=p.curve_type
            ORDER BY p.rowid""").fetchall()

    def _load_profiles(self, rows) -> None:
        self.model.off_profiles = {curve: [] for curve in CURVE_TYPES}
        self.model.off_profile_updated.clear()
        for curve, payload, ended_at in rows:
            try:
                profile = json.loads(payload)
                if curve not in CURVE_TYPES or not valid_profile(profile):
                    raise ValueError("Invalid OFF profile")
                self.model.off_profiles[curve].append(profile)
                del self.model.off_profiles[curve][:-MAX_OFF_PROFILES]
                if ended_at is not None:
                    self.model.off_profile_updated[curve] = datetime.fromisoformat(ended_at).timestamp()
            except (ValueError, TypeError):
                _LOGGER.warning("Invalid stored OFF profile excluded: %s", curve)

    def _save_sync(self, result: CurveResult, accepted: bool, reason: str,
                   updated: dict[int, tuple[float, int]],
                   residual: tuple[float, int, float] | None, memory_payload: str | None,
                   evidence: dict, outdoor_cooling: list[tuple[str, int, float, int]],
                   summaries: list[tuple[str, str]]) -> tuple[bool, dict | None]:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            ended_at = _stamp(result.ended_at)
            cutoff = conn.execute("SELECT value FROM schema_meta WHERE key='cycle_cutoff'").fetchone()
            if cutoff is not None and ended_at < cutoff[0]:
                return False, None
            cursor = conn.execute("""
                INSERT OR IGNORE INTO cycles
                (rowid,id,curve_type,start_reason,off_reason,end_reason,mode,
                 started_at,off_at,peak_at,ended_at,accepted,quality_reason,preset)
                VALUES (max(COALESCE((SELECT max(rowid) FROM cycles),0),
                            COALESCE((SELECT CAST(value AS INTEGER) FROM schema_meta
                                      WHERE key='cycle_rowid'),0))+1,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (result.cycle_id, result.curve_type, result.start_reason,
                  result.off_reason, result.end_reason, result.mode,
                  _stamp(result.started_at), _stamp(result.off_at) if result.off_at is not None else None,
                  _stamp(result.peak_at) if result.peak_at is not None else None,
                  ended_at, int(accepted), reason, result.preset))
            if cursor.rowcount == 0:
                return False, None
            # Persist with the owning curve transaction; related: curve_learning.py, curve_api.py.
            if result.heating_hold is not None:
                hold = dict(result.heating_hold)
                # Keep the original heating exclusions when restoring cooling bins.
                # Related: start_learning.py, curve_tracker.py.
                if result.sunrise_saving:
                    hold["cooling_eligible"] = (result.invalid_reason is None and
                        all(check["passed"] for check in result.heating_learning_checks))
                for field in ("started_at", "off_at", "ended_at", "peak_at"):
                    if hold[field] is not None:
                        hold[field] = _stamp(hold[field])
                conn.execute("INSERT OR IGNORE INTO heating_holds (cycle_id,payload) VALUES (?,?)",
                             (result.cycle_id, json.dumps(_safe_evidence(hold), allow_nan=False)))
            conn.execute("""INSERT INTO cycle_counts VALUES (?,?,1)
                ON CONFLICT(curve_type,accepted) DO UPDATE SET total=total+1""",
                (result.curve_type, int(accepted)))
            outcome, outcome_weight = heating_outcome(result)
            conn.execute("""UPDATE cycles SET start_temperature=?,outdoor_temperature=?,off_temperature=?,peak_temperature=?,
                slope_at_off=?,residual_rise=?,peak_delay_minutes=?,heating_duration_minutes=?,heating_lag_minutes=?,
                bucket_count=?,analysis_json=?,target_peak_temperature=?,observed_peak_temperature=?,
                heating_outcome=?,outcome_weight=?,outdoor_mean=?,outdoor_end=? WHERE id=? AND curve_type=?""", (
                _safe_evidence(result.start_temperature), _safe_evidence(result.outdoor_temperature), _safe_evidence(result.off_temperature),
                _safe_evidence(result.peak_temperature), _safe_evidence(result.slope_at_off),
                _safe_evidence(result.residual_rise),
                (result.peak_at-result.off_at)/60 if result.peak_at is not None and result.off_at is not None else None,
                (result.off_at-result.started_at)/60 if result.off_at is not None else None,
                self.model._runtime_lag(result),
                len(result.buckets), json.dumps(_safe_evidence(evidence), allow_nan=False),
                _safe_evidence(result.target_peak_temperature), _safe_evidence(result.observed_peak_temperature),
                outcome, outcome_weight, _safe_evidence(result.outdoor_mean), _safe_evidence(result.outdoor_end),
                result.cycle_id, result.curve_type,
            ))
            # Publish measured minima atomically with the matching heating analysis.
            # Related: start_learning.py, operation_history_storage.py, frontend/panel.js.
            if "start_trace" in evidence:
                on_result = {"cycle_id": result.cycle_id, "trace_id": evidence["start_trace"].get("trace_id"),
                             "confirmed_at": result.started_at, "accepted": accepted,
                             "quality_reason": reason, "start_result": evidence.get("start_result")}
                conn.execute("INSERT OR IGNORE INTO operation_history VALUES (?,?,?)",
                             ("on_result", result.ended_at, json.dumps(_safe_evidence(on_result), allow_nan=False)))
            # Accumulate absolute error once in the same cycle transaction; related: panel.js, curve_api.py.
            comparison = evidence.get("prediction_comparison") or {}
            # Score the explicitly frozen representative; legacy rows retain their original forecast.
            # Related: runtime.py primary_forecast and frontend/panel.js historical accuracy.
            primary = comparison.get("primary_forecast")
            primary = primary if valid_peak_snapshot(primary) else None
            predicted = primary["predicted_peak"] if primary else comparison.get("predictions", {}).get("curve")
            actual = comparison.get("actual_peak")
            if (not result.sunrise_saving and result.invalid_reason != "SUNRISE_PEAK_EXCESS"
                    and type(predicted) in (int, float) and type(actual) in (int, float)
                    and isfinite(predicted) and isfinite(actual)):
                model = primary["model"] if primary else comparison.get("off_model")
                labels = ("curve", model) if model in OFF_MODELS else ("curve",)
                errors = [(label, abs(predicted - actual)) for label in labels]
                runtime = comparison.get("runtime_forecast")
                if model != "runtime" and valid_peak_snapshot(runtime) and runtime["model"] == "runtime":
                    errors.append(("runtime", abs(runtime["predicted_peak"] - actual)))
                summary_peak = comparison.get("hybrid_summary_peak")
                if model == "hybrid" and type(summary_peak) in (int, float) and isfinite(summary_peak):
                    errors.extend((("hybrid_paired", abs(predicted - actual)),
                                   ("hybrid_summary", abs(summary_peak - actual))))
                conn.executemany("""INSERT INTO prediction_accuracy VALUES (?,1,?)
                    ON CONFLICT(model) DO UPDATE SET
                    comparison_count=comparison_count+1,
                    absolute_error_total=absolute_error_total+excluded.absolute_error_total""",
                    errors)
            conn.executemany(
                "INSERT INTO cycle_buckets VALUES (?,?,?,?)",
                [(result.cycle_id, result.curve_type, index, value)
                 for index, value in result.buckets.items()],
            )
            if accepted:
                if result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING"):
                    self._accumulate_common_on(conn, result.cycle_id, result.started_at,
                                               result.off_at, result.buckets.items())
                # Commit the outdoor aggregate with the unique cooling cycle; related: curve_learning.py.
                conn.executemany("""
                    INSERT INTO outdoor_cooling_buckets VALUES (?,?,?,?)
                    ON CONFLICT(outdoor_group,bucket_index) DO UPDATE SET
                      mean_delta_c=excluded.mean_delta_c, sample_count=excluded.sample_count
                """, outdoor_cooling)
                conn.executemany("INSERT OR REPLACE INTO curve_memory VALUES (?,?)", summaries)
                if valid_profile(result.off_profile):
                    conn.execute("INSERT INTO off_response_profiles (cycle_id,curve_type,payload) VALUES (?,?,?)", (
                        result.cycle_id, result.curve_type,
                        json.dumps(result.off_profile, allow_nan=False),
                    ))
                    conn.execute("""
                        DELETE FROM off_response_profiles WHERE curve_type=? AND rowid NOT IN
                        (SELECT rowid FROM off_response_profiles WHERE curve_type=?
                         ORDER BY rowid DESC LIMIT ?)
                    """, (result.curve_type, result.curve_type, MAX_OFF_PROFILES))
                self._write_curve_standard(conn, result, updated, residual, memory_payload)
            control = (self._rebuild_control_learning(conn)
                       if result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING") else None)
            if control is not None:
                state = self._runtime_average_state(conn)
                *_, summary = control
                summary.runtime_average_samples = state["samples"]
                summary.runtime_accepted_cycles = state["accepted_cycles"]
            metrics = self._read_heating_metrics(conn) if control is not None else None
            sunrise = self._sunrise_runtime(conn) if result.curve_type == "SUNRISE_HEATING" else None
            # Clear stale pending snapshot once the matching cooling segment commits.
            if result.curve_type == "COOLING":
                pending = conn.execute("SELECT payload FROM pending_tracker WHERE id=1").fetchone()
                if pending is not None:
                    try:
                        saved = json.loads(pending[0])
                        if isinstance(saved, dict) and (saved.get("cycle") or {}).get("id") == result.cycle_id:
                            conn.execute("DELETE FROM pending_tracker WHERE id=1")
                    except (ValueError, TypeError):
                        pass
            return True, (metrics, control, self._control_feedback(conn) if control is not None else None, sunrise)

    # Persist aggregate changes for live and recovered cycles; related: curve_learning.py.
    @staticmethod
    def _write_curve_standard(conn, result, updated, residual, memory_payload):
        kind = result.curve_type
        ended_at = _stamp(result.ended_at)
        conn.execute("INSERT OR REPLACE INTO curve_memory VALUES (?,?)", (kind, memory_payload))
        conn.executemany("""
            INSERT INTO curve_buckets VALUES (?,?,?,?,?)
            ON CONFLICT(curve_type,bucket_index) DO UPDATE SET
              mean_delta_c=excluded.mean_delta_c, sample_count=excluded.sample_count,
              updated_at=max(curve_buckets.updated_at,excluded.updated_at)
        """, [(kind, index, mean, count, ended_at) for index, (mean, count) in updated.items()])
        if residual is not None:
            conn.execute("""
                INSERT INTO curve_features VALUES (?,?,?,?,?)
                ON CONFLICT(curve_type) DO UPDATE SET
                  residual_mean=excluded.residual_mean, residual_count=excluded.residual_count,
                  peak_delay_mean=excluded.peak_delay_mean,
                  updated_at=max(curve_features.updated_at,excluded.updated_at)
            """, (kind, *residual, ended_at))

    # Freeze the matching outcome with existing cycle evidence; related: runtime.py, curve_api.py, panel.js.
    async def save(self, result: CurveResult, comparison: dict | None = None) -> tuple[bool, str]:
        """Commit cycle, raw buckets and aggregate together; duplicate IDs do nothing."""
        if result.curve_type not in CURVE_TYPES:
            raise ValueError("Invalid curve type")
        async with self.lock:
            accepted, reason = self.model.assess(result)
            standard = self.model.buckets[result.curve_type]
            updated = {}
            residual = None
            summaries = []
            peak_bins = None
            if accepted:
                candidate = deepcopy(self.model)
                candidate.apply(result)
                if result.curve_type == "COOLING" and result.cooling_outdoor_groups:
                    summaries.append((OUTDOOR_COOLING_MEMORY, _summary_payload(candidate.outdoor_cooling_memory)))
                    # Keep a bounded per-interval sample window in the cycle transaction. Related: curve_tracker.py.
                    if result.cooling_weather:
                        peak_bins = dict(self.peak_bins)
                        for index, weather in result.cooling_weather.items():
                            if index in result.buckets and heating_outdoor_bucket(weather) is not None:
                                pair = (result.buckets[index], weather)
                                peak_bins[index] = [*peak_bins.get(index, ())[-59:], pair]
                        summaries.append((PEAK_COOLING_WEATHER, json.dumps(peak_bins, allow_nan=False)))
                memory_payload = json.dumps(candidate.memory[result.curve_type].dump(), allow_nan=False)
                for index, value in result.buckets.items():
                    previous = standard.get(index)
                    mean = value if previous is None else (
                        previous[0] * (1 - NEW_CYCLE_WEIGHT) + value * NEW_CYCLE_WEIGHT
                    )
                    updated[index] = (mean, 1 if previous is None else previous[1] + 1)
                if result.residual_rise is not None:
                    previous = self.model.residual.get(result.curve_type)
                    mean = result.residual_rise if previous is None else (
                        previous[0] * (1 - NEW_CYCLE_WEIGHT)
                        + result.residual_rise * NEW_CYCLE_WEIGHT
                    )
                    delay = (result.peak_at - result.off_at) / 60
                    old_delay = self.model.peak_delay.get(result.curve_type)
                    delay_mean = delay if old_delay is None else (
                        old_delay[0] * (1 - NEW_CYCLE_WEIGHT)
                        + delay * NEW_CYCLE_WEIGHT
                    )
                    residual = (mean, 1 if previous is None else previous[1] + 1, delay_mean)
            else:
                candidate = None
                memory_payload = None
            before_memory = self.model.memory[result.curve_type]
            after_memory = candidate.memory[result.curve_type] if candidate else before_memory
            before = _learning_state(before_memory, result)
            after = _learning_state(after_memory, result)
            # Detect promotions per bucket/group, not the maximum promotion counter; related: curve_memory.py.
            def promotions(memory):
                return {**{f"bucket:{index}": bucket.promotions for index, bucket in memory.long_term.items()},
                        **{f"response:{group}:{name}": bucket.promotions
                           for group, rows in memory.responses.items() for name, bucket in rows["long_term"].items()}}
            old_promotions, new_promotions = promotions(before_memory), promotions(after_memory)
            evidence = {"version": 1, "checks": self.model.quality_details(result),
                        "peak_confirmation": {"minimum_drop_c": PEAK_CONFIRM_DROP,
                                              "minimum_reports": PEAK_CONFIRM_REPORTS,
                                              "minimum_extra_drop_c": PEAK_CONFIRM_EXTRA_DROP,
                                              "observed_drop_c": result.peak_confirmation_drop,
                                              "observed_extra_drop_c": result.peak_confirmation_extra_drop,
                                              "observed_first_drop_c": (result.peak_confirmation_drop-result.peak_confirmation_extra_drop
                                                                        if result.peak_confirmation_drop is not None
                                                                        and result.peak_confirmation_extra_drop is not None else None),
                                              "observed_reports": result.peak_confirmation_reports,
                                              "maximum_wait_minutes": (None if
                                                  (result.sunrise_peak_excess or {}).get("ends_observation")
                                                  else self.max_peak_wait_minutes)},
                        "learning": {"applied": accepted, "before": before, "after": after,
                                     "promoted": any(count > old_promotions.get(key, 0)
                                                     for key, count in new_promotions.items())}}
            # Store the actual ON decision separately from the OFF comparison. Related: start_learning.py.
            if result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING"):
                minutes = (result.off_at - result.started_at) / 60 if result.off_at is not None else None
                start = start_result(result.start_temperature, minutes, result.buckets.items(),
                                     result.start_request, result.started_at)
                if start:
                    evidence["start_result"] = start
                # Preserve the decision independently of training. Related: start_learning.py, runtime.py.
                if result.start_trace and result.start_trace.get("cycle_id") == result.cycle_id:
                    evidence["start_trace"] = result.start_trace
                    # Measure threshold misses without inventing a predictive request. Related: start_learning.py.
                    request = result.start_trace.get("request")
                    # Evaluate frozen candidates only after the measured rebound. Related: start_learning.py.
                    if errors := delay_errors(request, start.get("delay_minutes")):
                        start["delay_comparison"] = errors
                    # Score a confirmed start only, independent of feedback. Related: start_minimum.py.
                    if errors := minimum_errors(request, start.get("actual_minimum")):
                        start["minimum_comparison"] = errors
                    if (isinstance(request, dict) and finite(request.get("threshold"))
                            and finite(start.get("actual_minimum"))):
                        start["lower_shortfall"] = max(0, round(request["threshold"] - start["actual_minimum"], 4))
            # Solar-rise windows end before a physical Peak; do not label them as Peak-confirmed.
            # Related: curve_learning.py SolarGainObservation and frontend/panel.js.
            if result.curve_type == "SOLAR_GAIN":
                evidence.pop("peak_confirmation", None)
                if result.solar_observation is not None:
                    evidence["solar_observation"] = result.solar_observation
            # Expose the recorded OFF threshold inputs to frontend/panel.js; related: curve_learning.py.
            if result.off_setpoint is not None:
                evidence["off_setpoint"] = result.off_setpoint
            if result.off_stop_tolerance is not None:
                evidence["off_stop_tolerance"] = result.off_stop_tolerance
            if result.solar_samples is not None:
                evidence["solar_samples"] = result.solar_samples
            # Keep compact cooling diagnostics after raw bucket retention; related: curve_learning.py.
            if accepted and result.curve_type == "COOLING" and result.peak_at is not None:
                evidence["cooling_decline"] = cooling_decline_profile(result.buckets)
            # Preserve only the same heating round's original prediction; never reconstruct legacy forecasts.
            if result.sunrise_peak_excess is not None:
                evidence["sunrise_peak_excess"] = result.sunrise_peak_excess
            if result.sunrise_saving:
                evidence["sunrise_saving"] = True
                if result.sunrise_prediction is not None:
                    evidence["sunrise_prediction"] = result.sunrise_prediction
            # Related: runtime.py _queue_curve_results and panel.js prediction history.
            if (result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING") and isinstance(comparison, dict)
                    and result.off_at is not None and isinstance(comparison.get("off_at"), (int, float))
                    and abs(comparison["off_at"] - result.off_at) <= 30):
                # Keep unmatched OFF forecasts out of comparison and feedback queries.
                # Related: runtime.py, curve_history_query.py, frontend/panel.js.
                if "off_snapshot" in comparison:
                    evidence["off_snapshot"] = deepcopy(comparison["off_snapshot"])
                else:
                    evidence["prediction_comparison"] = deepcopy(comparison)
                if (accepted and "off_snapshot" not in comparison and not result.sunrise_saving
                        and comparison.get("off_model") in ("hybrid", "runtime")):
                    evidence["control_feedback"] = 1
            # Score the original ON snapshot only after matching OFF and saving evidence.
            # Related: start_feedback.py, start_learning.py, operation_history_storage.py.
            if "start_trace" in evidence and "start_result" in evidence:
                evidence["start_result"]["start_feedback"] = feedback_result(result, evidence, accepted)
            outdoor_cooling = [
                (group, index, *candidate.outdoor_cooling[group, index])
                for index, group in result.cooling_outdoor_groups.items()
                if candidate is not None and result.curve_type == "COOLING" and index in result.buckets
                and (group, index) in candidate.outdoor_cooling
            ]
            inserted, saved = await asyncio.to_thread(
                self._save_sync, result, accepted, reason, updated, residual, memory_payload,
                evidence, outdoor_cooling, summaries
            )
            if inserted:
                if peak_bins is not None:
                    self.peak_bins = peak_bins
                if accepted and result.curve_type == "SOLAR_GAIN":
                    self.solar_history = await asyncio.to_thread(self._read_solar_history)
                if accepted and result.curve_type == "COOLING":
                    self.morning_holds = await asyncio.to_thread(self._read_morning_holds)
                if accepted and result.curve_type in ("WARM_HEATING", "PREDICTIVE_WARM_HEATING"):
                    self.common_on_curve = await asyncio.to_thread(self._common_on_snapshot_sync)
                    await self._refresh_starts()
                metrics, control, feedback, sunrise = saved
                if sunrise is not None:
                    self.sunrise_runtime_model = sunrise
                if metrics is not None:
                    self.heating_metrics = metrics
                if accepted:
                    self.model = candidate
                else:
                    self.model.rejected[result.curve_type] += 1
                if control is not None:
                    self.control_feedback = feedback
                    runtime, peaks, shortfalls, held_shortfalls, stop_targets, summary = control
                    self.model.load_runtime_samples(runtime)
                    self.model.runtime_average_samples = summary.runtime_average_samples
                    self.model.runtime_accepted_cycles = summary.runtime_accepted_cycles
                    self.model.peak_samples = peaks
                    self.model.shortfall_samples = list(reversed(shortfalls))
                    self.model.held_shortfall_samples = held_shortfalls
                    self.model.stop_target_samples = stop_targets
                    self.model.hybrid_residual_memory = summary.hybrid_residual_memory
                    self.model.hybrid_duration_memory = summary.hybrid_duration_memory
                    self.model.runtime_rise_memory = summary.runtime_rise_memory
                    self.model.runtime_duration_memory = summary.runtime_duration_memory
                self.model.last_reason = reason
                if accepted:
                    _LOGGER.info("Curve segment learned: %s", result.curve_type)
                elif result.sunrise_saving:
                    _LOGGER.info("Sunrise saving segment recorded: %s", result.curve_type)
                else:
                    _LOGGER.warning("Curve segment excluded: %s (%s)", result.curve_type, reason)
            return accepted and inserted, reason

    # Read an immutable SQLite snapshot without migrations, PRAGMAs or writes; related: curve_api.py.
    # Update diagnostic evidence without changing admitted learning; related: runtime.py, panel.js.
    def _update_sunrise_excess_sync(self, cycle_id: str, curve_type: str, excess: dict) -> CurveStandards | None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """UPDATE cycles SET analysis_json=json_set(
                       COALESCE(analysis_json, '{}'), '$.sunrise_peak_excess', json(?))
                   WHERE id=? AND curve_type=?""",
                (json.dumps(excess, allow_nan=False), cycle_id, curve_type),
            )
            return self._sunrise_runtime(conn) if curve_type == "SUNRISE_HEATING" else None

    async def update_sunrise_excess(self, cycle_id: str, curve_type: str, excess: dict) -> None:
        async with self.lock:
            model = await asyncio.to_thread(self._update_sunrise_excess_sync, cycle_id, curve_type, excess)
            if model is not None:
                self.sunrise_runtime_model = model

    # Attach the measured OFF interval to the existing hold; related: curve_learning.py, runtime.py.
    def _save_below_target_cooling_sync(self, cycle_id: str, observation: dict) -> None:
        record = {**observation, "started_at": _stamp(observation["started_at"]),
                  "ended_at": _stamp(observation["ended_at"])}
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """UPDATE heating_holds SET payload=json_set(payload, '$.below_target_cooling', json(?))
                   WHERE cycle_id=? AND json_type(payload, '$.below_target_cooling') IS NULL""",
                (json.dumps(_safe_evidence(record), allow_nan=False), cycle_id),
            )

    async def save_below_target_cooling(self, cycle_id: str, observation: dict) -> None:
        async with self.lock:
            await asyncio.to_thread(self._save_below_target_cooling_sync, cycle_id, observation)
            self.below_bins = await asyncio.to_thread(self._read_below_bins)
            self.morning_holds = await asyncio.to_thread(self._read_morning_holds)

    # Preserve the storage API while querying a read-only snapshot; related: curve_history_query.py.
    def _read_cycles_sync(self, limit: int, curve_type: str | None, accepted: bool | None,
                          offset: int, snapshot: int | None, heating_only: bool = False) -> dict:
        return curve_history_query.read_cycles(
            self.path, limit, curve_type, accepted, offset, snapshot, heating_only,
            safe_evidence=_safe_evidence, raw_retention_days=RAW_RETENTION_DAYS,
            cycle_retention_days=CYCLE_RETENTION_DAYS,
        )

    # Calculate observed cumulative cooling from retained, accepted raw cycles.
    # Related: curve_api.py, curve_history_query.py, frontend/panel.js.
    def _read_cooling_chart_sync(self, active_id):
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            conn.execute("BEGIN")
            rows = conn.execute("""SELECT c.id,c.accepted,c.raw_pruned,c.bucket_count,
                b.bucket_index,b.delta_c FROM cycles c LEFT JOIN cycle_buckets b
                ON b.cycle_id=c.id AND b.curve_type=c.curve_type
                WHERE c.curve_type='COOLING' AND c.peak_at IS NOT NULL
                ORDER BY c.ended_at DESC,c.rowid DESC,b.bucket_index""").fetchall()
        cycles = {}
        for cycle_id, accepted, pruned, count, index, delta in rows:
            cycle = cycles.setdefault(cycle_id, {"id": cycle_id, "accepted": bool(accepted),
                "raw_status": "expired" if pruned else "empty" if count == 0 else "unavailable", "values": []})
            if index is None:
                continue
            cycle["raw_status"] = "available"
            values = cycle["values"]
            if index == len(values) and type(delta) in (int, float) and isfinite(delta):
                values.append((values[-1] if values else 0.0) + delta)
        sums, counts = {}, {}
        for cycle in cycles.values():
            if cycle["accepted"] and cycle["id"] != active_id:
                for index, value in enumerate(cycle["values"]):
                    sums[index] = sums.get(index, 0.0) + value
                    counts[index] = counts.get(index, 0) + 1
        previous = next((row for row in cycles.values() if row["id"] != active_id), None)
        return {"mean": [{"index": index, "value": sums[index] / counts[index], "samples": counts[index]}
                         for index in sorted(sums)], "previous": previous,
                "raw_retention_days": RAW_RETENTION_DAYS}

    async def read_cooling_chart(self, active_id=None):
        async with self.lock:
            return await asyncio.to_thread(self._read_cooling_chart_sync, active_id)

    # Store independent, idempotent observations. Related: runtime.py and curve_api.py.
    def _write_operation_history(self, events, migration=None):
        return operation_history_storage.write_operation_history(self._connect, events, migration)

    async def save_operation_history(self, events, *, migration=None):
        async with self.lock:
            await asyncio.to_thread(self._write_operation_history, events, migration)

    def _operation_backfilled(self, migration):
        return operation_history_storage.operation_backfilled(self._connect, migration)

    async def operation_backfilled(self, migration):
        return await asyncio.to_thread(self._operation_backfilled, migration)

    def _read_operation_history(self, start, end):
        return operation_history_storage.read_operation_history(self._connect, start, end)

    async def read_operation_history(self, start, end):
        return await asyncio.to_thread(self._read_operation_history, start, end)

    # Persist collection-only evidence at ON, independent of cycle completion and model rebuilds.
    # Related: natural_cooling.py, runtime.py, curve_api.py.
    def _save_natural_cooling(self, record):
        from .natural_cooling import valid_record
        if not valid_record(record):
            raise ValueError("Invalid natural cooling record")
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO natural_cooling(cycle_id,confirmed_at,payload) VALUES (?,?,?)",
                         (record["cycle_id"], record["confirmed_at"], json.dumps(record, allow_nan=False)))

    async def save_natural_cooling(self, record):
        async with self.lock:
            await asyncio.to_thread(self._save_natural_cooling, deepcopy(record))

    def _read_natural_cooling(self, limit=30, offset=0, snapshot=None):
        if (type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0
                or (snapshot is not None and (type(snapshot) is not int or snapshot < 0))):
            raise ValueError("Invalid natural cooling query")
        # Keep count and payloads in one snapshot even across other SQLite connections.
        # Related: runtime.py learning reset/cleanup, curve_api.py and test_natural_cooling.py.
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN")
            snapshot = snapshot if snapshot is not None else conn.execute(
                "SELECT COALESCE(max(id),0) FROM natural_cooling").fetchone()[0]
            total = conn.execute("SELECT count(*) FROM natural_cooling WHERE id<=?", (snapshot,)).fetchone()[0]
            rows = conn.execute("SELECT payload FROM natural_cooling WHERE id<=? ORDER BY id DESC LIMIT ? OFFSET ?",
                                (snapshot,limit,offset)).fetchall()
        return dict(status="ready", total=total, snapshot=snapshot,
                    records=[json.loads(row[0]) for row in rows], prediction_applied=False)

    async def read_natural_cooling(self, limit=30, offset=0, snapshot=None):
        # Match existing cycle reads: serialize with writes, cleanup and reset. Related: curve_api.py.
        async with self.lock:
            return await asyncio.to_thread(self._read_natural_cooling, limit, offset, snapshot)

    async def read_cycles(self, limit: int = 30, curve_type: str | None = None,
                          accepted: bool | None = None, offset: int = 0,
                          snapshot: int | None = None, heating_only: bool = False) -> dict:
        """Serialize a bounded permission-scoped read with committed writes; related: curve_api.py."""
        if (type(heating_only) is not bool or type(limit) is not int or not 1 <= limit <= 100
                or type(offset) is not int or offset < 0
                or snapshot is not None and (type(snapshot) is not int or snapshot < 0)
                or curve_type is not None and curve_type not in CURVE_TYPES
                or accepted is not None and type(accepted) is not bool):
            raise ValueError("Invalid cycle query")
        async with self.lock:
            return await asyncio.to_thread(self._read_cycles_sync, limit, curve_type, accepted, offset, snapshot, heating_only)

    # Page hold records independently of expired curve metadata; related: curve_api.py, panel.js.
    def _read_heating_holds_sync(self, limit: int, offset: int, snapshot: int | None) -> dict:
        with closing(self._connect()) as conn:
            if snapshot is None:
                snapshot = conn.execute("SELECT COALESCE(MAX(sequence),0) FROM heating_holds").fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM heating_holds WHERE sequence <= ?", (snapshot,)).fetchone()[0]
            rows = conn.execute(
                "SELECT payload FROM heating_holds WHERE sequence <= ? ORDER BY sequence DESC LIMIT ? OFFSET ?",
                (snapshot, limit, offset),
            )
            return {"status": "ready", "snapshot": snapshot, "total": total,
                    "rows": [json.loads(row[0]) for row in rows]}

    async def read_heating_holds(self, limit: int, offset: int, snapshot: int | None) -> dict:
        async with self.lock:
            return await asyncio.to_thread(self._read_heating_holds_sync, limit, offset, snapshot)

    def _cleanup_sync(self, cutoff: str, cycle_cutoff: str) -> tuple[str, list]:
        with closing(self._connect()) as conn, conn:
            conn.execute("""UPDATE cycles SET raw_pruned=1 WHERE ended_at < ? AND EXISTS (
                SELECT 1 FROM cycle_buckets b WHERE b.cycle_id=cycles.id AND b.curve_type=cycles.curve_type)
            """, (cutoff,))
            conn.execute("""
                DELETE FROM cycle_buckets WHERE (cycle_id, curve_type) IN
                (SELECT id, curve_type FROM cycles WHERE ended_at < ?)
            """, (cutoff,))
            conn.execute("""INSERT INTO schema_meta VALUES ('cycle_cutoff',?)
                ON CONFLICT(key) DO UPDATE SET value=max(value,excluded.value)""", (cycle_cutoff,))
            cutoff = conn.execute("SELECT value FROM schema_meta WHERE key='cycle_cutoff'").fetchone()[0]
            # Keep pagination snapshots valid even if every retained cycle is removed; related: curve_api.py.
            conn.execute("""INSERT INTO schema_meta VALUES ('cycle_rowid',(SELECT COALESCE(max(rowid),0) FROM cycles))
                ON CONFLICT(key) DO UPDATE SET value=max(CAST(value AS INTEGER),CAST(excluded.value AS INTEGER))""")
            conn.execute("""DELETE FROM off_response_profiles WHERE (cycle_id,curve_type) IN
                (SELECT id,curve_type FROM cycles WHERE ended_at < ?)""", (cutoff,))
            conn.execute("DELETE FROM cycles WHERE ended_at < ?", (cutoff,))
            conn.execute("DELETE FROM operation_history WHERE recorded_at < ?",
                         (datetime.fromisoformat(cutoff).timestamp(),))
            conn.execute("DELETE FROM natural_cooling WHERE confirmed_at < ?",
                         (datetime.fromisoformat(cutoff).timestamp(),))
            return cutoff, self._profile_rows(conn), self._control_feedback(conn)

    async def cleanup(self, *, now: datetime | None = None) -> None:
        """Expire detailed cycles and raw buckets independently of persistent summaries."""
        now = (datetime.now(UTC) if now is None else now.astimezone(UTC)).replace(microsecond=0)
        cutoff = (now - timedelta(days=RAW_RETENTION_DAYS)).isoformat()
        cycle_cutoff = (now - timedelta(days=CYCLE_RETENTION_DAYS)).isoformat()
        async with self.lock:
            persisted, profiles, self.control_feedback = await asyncio.to_thread(self._cleanup_sync, cutoff, cycle_cutoff)
            self.model.expire_cycle_samples(datetime.fromisoformat(persisted).timestamp())
            self.morning_holds = await asyncio.to_thread(self._read_morning_holds)
            self.sunrise_runtime_model.expire_cycle_samples(datetime.fromisoformat(persisted).timestamp())
            self._load_profiles(profiles)
            self.heating_metrics = await asyncio.to_thread(self._read_heating_metrics)

    # Persist and consume-once an in-progress CurveTracker across restarts; related: curve_learning.py, runtime.py.
    def _save_pending_tracker_sync(self, saved_at: float, payload: dict | None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if payload is None:
                conn.execute("DELETE FROM pending_tracker")
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO pending_tracker (id, saved_at, payload) VALUES (1, ?, ?)",
                    (float(saved_at), json.dumps(_safe_evidence(payload), allow_nan=False)),
                )

    async def save_pending_tracker(self, saved_at: float, payload: dict | None) -> None:
        async with self.lock:
            await asyncio.to_thread(self._save_pending_tracker_sync, saved_at, payload)

    def _take_pending_tracker_sync(self) -> tuple[float, dict, set[str]] | None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT saved_at, payload FROM pending_tracker WHERE id=1").fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM pending_tracker WHERE id=1")
            saved_at, raw = row
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError):
                return None
            if not isinstance(payload, dict):
                return None
            saved_types: set[str] = set()
            cycle = payload.get("cycle")
            if isinstance(cycle, dict) and isinstance(cycle.get("id"), str):
                saved_types = {
                    item[0] for item in conn.execute(
                        "SELECT curve_type FROM cycles WHERE id=?", (cycle["id"],)
                    ).fetchall()
                }
            return float(saved_at), payload, saved_types

    async def take_pending_tracker(self) -> tuple[float, dict, set[str]] | None:
        """Atomically consume the saved in-progress tracker so it can never be restored twice."""
        async with self.lock:
            return await asyncio.to_thread(self._take_pending_tracker_sync)

    # Reset one entry transactionally without touching the schema or any other entry; related: runtime.py.
    def _reset_sync(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM cycle_buckets")
            conn.execute("DELETE FROM cycles")
            conn.execute("DELETE FROM cycle_counts")
            conn.execute("DELETE FROM heating_holds")
            conn.execute("DELETE FROM natural_cooling")
            conn.execute("DELETE FROM curve_buckets")
            conn.execute("DELETE FROM outdoor_cooling_buckets")
            conn.execute("DELETE FROM curve_features")
            conn.execute("DELETE FROM curve_memory")
            conn.execute("DELETE FROM runtime_average")
            conn.execute("DELETE FROM sunrise_runtime_average")
            conn.execute("DELETE FROM off_response_profiles")
            conn.execute("DELETE FROM prediction_accuracy")
            conn.execute("DELETE FROM common_on_buckets")
            conn.execute("DELETE FROM common_on_cycles")
            conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('common_on_initialized','1')")
            conn.execute("DELETE FROM operation_history WHERE kind != 'heater'")
            conn.execute("DELETE FROM pending_tracker")

    async def reset(self) -> None:
        """Clear learned data and prediction history, then publish the empty model."""
        async with self.lock:
            await asyncio.to_thread(self._reset_sync)
            self.model = CurveStandards(self.max_peak_wait_minutes)
            self.sunrise_runtime_model = CurveStandards(self.max_peak_wait_minutes)
            self.heating_metrics = {}
            self.control_feedback = []
            self.common_on_curve = []
            self.start_records = []
            self.start_summary = start_summary([])
            self.below_bins = {}
            self.peak_bins = {}
            self.solar_history = []
            self.morning_holds = []

    async def remove(self) -> None:
        """Delete this entry's private database only after config entry removal."""
        async with self.lock:
            for suffix in ("", "-wal", "-shm"):
                await asyncio.to_thread(Path(str(self.path) + suffix).unlink, missing_ok=True)
