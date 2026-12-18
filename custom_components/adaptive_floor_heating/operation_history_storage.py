"""Persist operation history; related: curve_storage.py, history.py, runtime.py."""

from contextlib import closing
import json


def write_operation_history(connect, events, migration=None):
    """Atomically record observations and claim an optional migration."""
    with closing(connect()) as conn, conn:
        if migration is not None and not conn.execute(
            "INSERT OR IGNORE INTO schema_meta VALUES (?, '1')", (migration,)
        ).rowcount:
            return
        conn.executemany(
            "INSERT OR IGNORE INTO operation_history VALUES (?,?,?)",
            [(kind, stamp, json.dumps(payload, allow_nan=False)) for kind, stamp, payload in events],
        )


def operation_backfilled(connect, migration):
    """Check whether an operation-history migration was committed."""
    with closing(connect()) as conn:
        return conn.execute("SELECT 1 FROM schema_meta WHERE key=?", (migration,)).fetchone() is not None


def read_operation_history(connect, start, end):
    """Read the requested period and the preceding observation of each kind."""
    with closing(connect()) as conn:
        rows = conn.execute(
            """SELECT kind, recorded_at, payload FROM operation_history
               WHERE recorded_at BETWEEN ? AND ?
                  OR (kind, recorded_at) IN (
                      SELECT kind, max(recorded_at) FROM operation_history
                      WHERE recorded_at < ? GROUP BY kind)
               ORDER BY recorded_at, kind""", (start, end, start),
        ).fetchall()
    return [{"kind": kind, "at": stamp, "data": json.loads(payload)} for kind, stamp, payload in rows]
