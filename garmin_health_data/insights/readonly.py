"""
Read-only access to the Garmin SQLite database for analysis.

Connections are opened in SQLite read-only mode, the analysis views are added as TEMP
views, and then the connection is switched to query-only mode. Queries are limited to a
single statement, a maximum number of returned rows, and a time budget, so a mistaken
query cannot modify data, flood the caller with output, or run indefinitely.
"""

import sqlite3
import time
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_MAX_ROWS = 500
HARD_MAX_ROWS = 5000
DEFAULT_TIMEOUT_SECONDS = 30.0

# Authorizer action codes that are denied on read-only connections.
_DENIED_ACTIONS = {
    sqlite3.SQLITE_ATTACH,
    sqlite3.SQLITE_DETACH,
}

TABLE_NOTES = """
Notes for writing queries against this database:
- All *_ts and timestamp columns are UTC. Local time = UTC + timezone_offset_hours
  (present on activity, sleep and training_readiness). The analysis views below
  already convert to local dates.
- Analysis views (TEMP, created per connection):
  - v_daily_summary: one row per local day with sleep, HRV, resting HR, readiness,
    stress, body battery, steps, intensity minutes, workouts and training load.
    Start here for trends and averages.
  - v_activity_summary: one row per workout in friendly units (minutes, miles,
    pace in min/mi, HR zones in minutes, training effect, running dynamics).
  - v_daily_wellness: per-day stress, body battery, steps, intensity minutes.
- Nightly HRV, SpO2, resting HR, sleep score and sleep stress are COLUMNS on the
  sleep table (avg_overnight_hrv, average_spo2, resting_heart_rate,
  score_overall_value, avg_sleep_stress). The hrv, spo2, sleep_movement,
  sleep_restless_moment and breathing_disruption tables are empty.
- sleep.calendar_date is the local date the night ends on.
- activity_ts_metric is per-second workout data in long format
  (activity_id, timestamp, name, value, units); it holds ~7M rows. ALWAYS filter
  by activity_id (primary key prefix) and name, e.g. name IN ('heart_rate',
  'enhanced_speed', 'cadence', 'power', 'distance', 'enhanced_altitude').
  enhanced_speed is m/s; distance is meters.
- activity_lap_metric and activity_split_metric are long format per lap/split.
- stress.value < 0 means unmeasurable; exclude negatives when averaging.
- activity.distance is meters, durations are seconds.
- Wellness time series (heart_rate, stress, body_battery, respiration, steps,
  floors, intensity_minutes) are indexed on (user_id, timestamp).
"""


def _views_sql() -> str:
    """
    Load the analysis views SQL bundled with the package.

    :return: SQL script text.
    """
    return (
        resources.files("garmin_health_data.insights")
        .joinpath("views.sql")
        .read_text(encoding="utf-8")
    )


def _authorizer(action: int, arg1: Optional[str], *_args: Any) -> int:
    """
    Deny actions that could escape read-only mode.

    :param action: SQLite authorizer action code.
    :param arg1: First action argument (the pragma name for PRAGMA actions).
    :param _args: Remaining authorizer arguments (unused).
    :return: SQLITE_DENY for denied actions, otherwise SQLITE_OK.
    """
    if action in _DENIED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and (arg1 or "").lower() == "query_only":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def connect_readonly(db_path: str) -> sqlite3.Connection:
    """
    Open a read-only connection with analysis views available.

    :param db_path: Path to the SQLite database file.
    :return: An open, query-only SQLite connection.
    """
    path = Path(db_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Database not found: {path}.")
    uri = f"{path.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.executescript(_views_sql())
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_authorizer)
    return conn


def run_query(
    conn: sqlite3.Connection,
    sql: str,
    max_rows: int = DEFAULT_MAX_ROWS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """
    Run one read-only SQL statement with row and time limits.

    :param conn: Connection from connect_readonly.
    :param sql: A single SQL statement.
    :param max_rows: Maximum rows to return (capped at HARD_MAX_ROWS).
    :param timeout_seconds: Abort the query after this many seconds.
    :return: Dict with columns, rows, row_count, truncated and elapsed_seconds.
    """
    max_rows = max(1, min(int(max_rows), HARD_MAX_ROWS))
    deadline = time.monotonic() + timeout_seconds

    def _progress() -> int:
        """
        Abort the running statement once the deadline passes.

        :return: Non-zero to abort, zero to continue.
        """
        return 1 if time.monotonic() > deadline else 0

    started = time.monotonic()
    conn.set_progress_handler(_progress, 10000)
    try:
        cursor = conn.execute(sql)
        columns: List[str] = [d[0] for d in cursor.description or []]
        fetched = cursor.fetchmany(max_rows + 1)
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc):
            raise TimeoutError(
                f"Query exceeded {timeout_seconds:.0f}s. Add filters, for example "
                "on activity_id and name for activity_ts_metric."
            ) from exc
        raise
    finally:
        conn.set_progress_handler(None, 0)
    truncated = len(fetched) > max_rows
    rows = [list(r) for r in fetched[:max_rows]]
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def describe_database(
    conn: sqlite3.Connection, table: Optional[str] = None
) -> Dict[str, Any]:
    """
    Describe tables and views, or one table in detail.

    :param conn: Connection from connect_readonly.
    :param table: Optional table or view name for column-level detail.
    :return: Dict describing the schema plus query-writing notes.
    """
    if table:
        cols = conn.execute(
            "SELECT name, type FROM pragma_table_info(?)", (table,)
        ).fetchall()
        if not cols:
            raise ValueError(f"Unknown table or view: {table}.")
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = ? "
            "UNION ALL SELECT sql FROM sqlite_temp_master WHERE name = ?",
            (table, table),
        ).fetchone()
        return {
            "table": table,
            "columns": [{"name": c[0], "type": c[1]} for c in cols],
            "definition": row[0] if row else None,
        }
    objects = conn.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
        "AND name NOT LIKE 'sqlite_%' "
        "UNION ALL SELECT name, 'temp view' FROM sqlite_temp_master "
        "WHERE type = 'view' ORDER BY 2, 1"
    ).fetchall()
    summary = []
    for name, kind in objects:
        cols = [c[0] for c in conn.execute(f'PRAGMA table_info("{name}")')]
        summary.append({"name": name, "type": kind, "columns": cols})
    return {"objects": summary, "notes": TABLE_NOTES.strip()}
