"""
Build a compact Markdown health summary from the Garmin database.

The summary compares the most recent 30 days with the 90 days before them, lists the
last 7 days, and recent workouts. It is designed to be small enough to keep in an AI
assistant's context at all times.
"""

import sqlite3
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

# (column, label, decimals, higher_is_better). None means neutral.
_METRICS: List[Tuple[str, str, int, Optional[bool]]] = [
    ("sleep_hours", "Sleep (h)", 2, True),
    ("sleep_score", "Sleep score", 0, True),
    ("hrv_overnight", "Overnight HRV (ms)", 0, True),
    ("resting_hr", "Resting HR (bpm)", 0, False),
    ("readiness_max", "Training readiness", 0, True),
    ("avg_stress", "All-day stress", 0, False),
    ("body_battery_max", "Body battery peak", 0, True),
    ("steps", "Steps", 0, True),
    ("intensity_minutes", "Intensity min/day", 0, True),
    ("workout_min", "Workout min/day", 1, True),
]


def _rows(conn: sqlite3.Connection, sql: str, params: Sequence = ()) -> List[Dict]:
    """
    Run a query and return rows as dictionaries.

    :param conn: Read-only connection with analysis views.
    :param sql: SQL statement.
    :param params: Statement parameters.
    :return: List of row dictionaries.
    """
    cursor = conn.execute(sql, params)
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, r)) for r in cursor.fetchall()]


def _fmt(value: Any, decimals: int = 0) -> str:
    """
    Format a number for a Markdown table.

    :param value: Number or None.
    :param decimals: Decimal places.
    :return: Formatted string, or an em dash for missing values.
    """
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:,.{decimals}f}"
    return str(value)


def _window_averages(
    conn: sqlite3.Connection, start: str, end: str
) -> Dict[str, Optional[float]]:
    """
    Average each metric over an inclusive local-date window.

    :param conn: Read-only connection with analysis views.
    :param start: First day (YYYY-MM-DD).
    :param end: Last day (YYYY-MM-DD).
    :return: Mapping of metric column to its average.
    """
    selects = ", ".join(f"AVG({col}) AS {col}" for col, *_ in _METRICS)
    row = _rows(
        conn,
        f"SELECT {selects}, COUNT(*) AS days, SUM(workouts) AS workouts "
        "FROM v_daily_summary WHERE day BETWEEN ? AND ?",
        (start, end),
    )[0]
    return row


def _trend_word(
    recent: Optional[float], base: Optional[float], better: Optional[bool]
) -> str:
    """
    Describe the change from baseline to recent.

    :param recent: Recent-window average.
    :param base: Baseline-window average.
    :param better: True if higher is better, False if lower is better.
    :return: Short change description.
    """
    if recent is None or base is None or base == 0:
        return "—"
    pct = 100.0 * (recent - base) / abs(base)
    if abs(pct) < 3:
        return "steady"
    arrow = "up" if pct > 0 else "down"
    text = f"{arrow} {abs(pct):.0f}%"
    if better is None:
        return text
    good = (pct > 0) == better
    return f"{text} ({'better' if good else 'worse'})"


def build_summary(
    conn: sqlite3.Connection, generated_at: Optional[datetime] = None
) -> str:
    """
    Build the Markdown summary.

    :param conn: Read-only connection with analysis views.
    :param generated_at: Timestamp to print in the header (defaults to now).
    :return: Markdown text.
    """
    generated_at = generated_at or datetime.now()
    last_day = conn.execute(
        "SELECT MAX(day) FROM v_daily_summary WHERE sleep_hours IS NOT NULL "
        "OR avg_stress IS NOT NULL"
    ).fetchone()[0]
    if not last_day:
        return "# Garmin health summary\n\nNo data in the database yet.\n"

    def shift(days: int) -> str:
        """
        Offset the last data day.

        :param days: Days to add (negative for earlier).
        :return: Shifted date as YYYY-MM-DD.
        """
        return conn.execute("SELECT DATE(?, ?)", (last_day, f"{days} days")).fetchone()[
            0
        ]

    recent_start, base_start, base_end = shift(-29), shift(-119), shift(-30)
    recent = _window_averages(conn, recent_start, last_day)
    base = _window_averages(conn, base_start, base_end)

    lines: List[str] = [
        "# Garmin health summary",
        "",
        f"Generated {generated_at:%Y-%m-%d %H:%M} local. Data through {last_day}. "
        f"Recent = {recent_start} to {last_day}; baseline = {base_start} to "
        f"{base_end}.",
        "",
        "## Last 30 days vs prior 90-day baseline",
        "",
        "| Metric | Last 30d | Baseline | Change |",
        "|---|---|---|---|",
    ]
    for col, label, decimals, better in _METRICS:
        lines.append(
            f"| {label} | {_fmt(recent[col], decimals)} | "
            f"{_fmt(base[col], decimals)} | "
            f"{_trend_word(recent[col], base[col], better)} |"
        )
    lines.append(
        f"| Workouts (count) | {_fmt(recent['workouts'])} | "
        f"{_fmt(base['workouts'])} (90d) | — |"
    )

    lines += [
        "",
        "## Last 7 days",
        "",
        "| Day | Sleep h | Score | HRV | RHR | Readiness | Stress | BB peak | "
        "Steps | Workout min |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in _rows(
        conn,
        "SELECT * FROM v_daily_summary WHERE day BETWEEN ? AND ? ORDER BY day DESC",
        (shift(-6), last_day),
    ):
        lines.append(
            f"| {r['day']} | {_fmt(r['sleep_hours'], 1)} | {_fmt(r['sleep_score'])} "
            f"| {_fmt(r['hrv_overnight'])} | {_fmt(r['resting_hr'])} "
            f"| {_fmt(r['readiness_max'])} | {_fmt(r['avg_stress'])} "
            f"| {_fmt(r['body_battery_max'])} | {_fmt(r['steps'])} "
            f"| {_fmt(r['workout_min'], 0)} |"
        )

    workouts = _rows(
        conn,
        "SELECT day, activity_type, activity_name, duration_min, distance_mi, "
        "pace_min_per_mi, avg_hr, max_hr, aerobic_training_effect, training_load "
        "FROM v_activity_summary WHERE activity_type != 'incident_detected' "
        "ORDER BY start_local DESC LIMIT 5",
    )
    lines += ["", "## Recent workouts", ""]
    if workouts:
        days_since = (
            date.fromisoformat(last_day) - date.fromisoformat(workouts[0]["day"])
        ).days
        lines.append(f"Days since last workout: {days_since}.")
        lines += [
            "",
            "| Day | Type | Name | Min | Mi | Pace min/mi | Avg HR | Max HR | "
            "Aerobic TE | Load |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for w in workouts:
            lines.append(
                f"| {w['day']} | {w['activity_type']} | {w['activity_name']} "
                f"| {_fmt(w['duration_min'], 0)} | {_fmt(w['distance_mi'], 2)} "
                f"| {_fmt(w['pace_min_per_mi'], 2)} | {_fmt(w['avg_hr'])} "
                f"| {_fmt(w['max_hr'])} | {_fmt(w['aerobic_training_effect'], 1)} "
                f"| {_fmt(w['training_load'], 0)} |"
            )
    else:
        lines.append("No workouts recorded.")

    vo2 = conn.execute(
        "SELECT date, vo2_max_generic FROM vo2_max "
        "WHERE vo2_max_generic IS NOT NULL ORDER BY date DESC LIMIT 1"
    ).fetchone()
    lines += ["", "## Other", ""]
    if vo2:
        lines.append(f"- Latest VO2 max: {vo2[1]} (measured {vo2[0]}).")
    lines.append(
        "- For detail beyond this summary, query the database (views "
        "v_daily_summary and v_activity_summary)."
    )
    return "\n".join(lines) + "\n"
