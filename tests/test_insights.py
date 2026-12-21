"""
Tests for the read-only insights package: views, query limits, rollup and MCP.
"""

import io
import json
import sqlite3

import pytest

from garmin_health_data.db import create_tables
from garmin_health_data.insights.mcp_server import GarminMCPServer
from garmin_health_data.insights.readonly import (
    connect_readonly,
    describe_database,
    run_query,
)
from garmin_health_data.insights.rollup import build_summary

USER_ID = 1


@pytest.fixture
def seeded_db(temp_db_path: str) -> str:
    """
    Create a schema-complete database with a few days of sample data.

    :param temp_db_path: Path to temporary database.
    :return: Path to the seeded database.
    """
    create_tables(temp_db_path)
    conn = sqlite3.connect(temp_db_path)
    conn.execute("INSERT INTO user (user_id, full_name) VALUES (?, 'Test')", (USER_ID,))
    for i, day in enumerate(["2026-12-01", "2026-12-02", "2026-12-03"]):
        conn.execute(
            "INSERT INTO sleep (sleep_id, user_id, start_ts, end_ts, "
            "timezone_offset_hours, calendar_date, sleep_time_seconds, "
            "score_overall_value, avg_overnight_hrv, resting_heart_rate) "
            "VALUES (?, ?, ?, ?, -5, ?, 25200, 70, 40, 55)",
            (
                i + 1,
                USER_ID,
                f"{day} 04:00:00",
                f"{day} 11:00:00",
                day,
            ),
        )
        conn.execute(
            "INSERT INTO stress (user_id, timestamp, value) VALUES (?, ?, 30)",
            (USER_ID, f"{day} 18:00:00"),
        )
        conn.execute(
            "INSERT INTO stress (user_id, timestamp, value) VALUES (?, ?, -1)",
            (USER_ID, f"{day} 18:03:00"),
        )
    conn.execute(
        "INSERT INTO activity (activity_id, user_id, activity_type_id, "
        "activity_type_key, event_type_id, event_type_key, activity_name, start_ts, end_ts, timezone_offset_hours, duration, "
        "moving_duration, distance, average_hr) VALUES "
        "(10, ?, 1, 'running', 9, 'uncategorized', 'Easy', '2026-12-02 17:00:00', '2026-12-02 17:30:00', "
        "-5, 1800, 1800, 4828.032, 140)",
        (USER_ID,),
    )
    conn.commit()
    conn.close()
    return temp_db_path


def test_daily_summary_view(seeded_db: str) -> None:
    """
    Daily summary joins sleep, stress and workouts by local day.

    :param seeded_db: Seeded database path.
    """
    conn = connect_readonly(seeded_db)
    rows = run_query(
        conn,
        "SELECT day, sleep_hours, avg_stress, workouts, workout_mi "
        "FROM v_daily_summary ORDER BY day",
    )["rows"]
    assert rows[1] == ["2026-12-02", 7.0, 30.0, 1, 3.0]
    assert rows[0][3] == 0


def test_activity_summary_pace(seeded_db: str) -> None:
    """
    Activity view converts to miles and min/mi pace.

    :param seeded_db: Seeded database path.
    """
    conn = connect_readonly(seeded_db)
    row = run_query(
        conn, "SELECT distance_mi, pace_min_per_mi, day FROM v_activity_summary"
    )["rows"][0]
    assert row == [3.0, 10.0, "2026-12-02"]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM sleep",
        "UPDATE sleep SET resting_heart_rate = 0",
        "DROP TABLE sleep",
        "CREATE TABLE x (a INTEGER)",
        "PRAGMA query_only = OFF",
        "ATTACH DATABASE ':memory:' AS other",
    ],
)
def test_writes_are_blocked(seeded_db: str, sql: str) -> None:
    """
    No statement can modify the database or escape read-only mode.

    :param seeded_db: Seeded database path.
    :param sql: Statement that must fail.
    """
    conn = connect_readonly(seeded_db)
    with pytest.raises(sqlite3.DatabaseError):
        run_query(conn, sql)
    assert run_query(conn, "SELECT COUNT(*) FROM sleep")["rows"] == [[3]]


def test_row_cap_truncates(seeded_db: str) -> None:
    """
    Results beyond max_rows are cut off and flagged.

    :param seeded_db: Seeded database path.
    """
    conn = connect_readonly(seeded_db)
    result = run_query(conn, "SELECT * FROM stress", max_rows=2)
    assert result["row_count"] == 2
    assert result["truncated"] is True


def test_timeout(seeded_db: str) -> None:
    """
    Long-running queries are interrupted.

    :param seeded_db: Seeded database path.
    """
    conn = connect_readonly(seeded_db)
    slow = (
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
        "SELECT COUNT(*) FROM n"
    )
    with pytest.raises(TimeoutError):
        run_query(conn, slow, timeout_seconds=0.2)


def test_describe_database(seeded_db: str) -> None:
    """
    Describe lists base tables and the TEMP analysis views.

    :param seeded_db: Seeded database path.
    """
    conn = connect_readonly(seeded_db)
    names = {o["name"] for o in describe_database(conn)["objects"]}
    assert {"sleep", "v_daily_summary", "v_activity_summary"} <= names
    detail = describe_database(conn, "v_daily_summary")
    assert any(c["name"] == "hrv_overnight" for c in detail["columns"])


def test_build_summary(seeded_db: str) -> None:
    """
    The rollup renders headline sections.

    :param seeded_db: Seeded database path.
    """
    conn = connect_readonly(seeded_db)
    text = build_summary(conn)
    assert "Data through 2026-12-03" in text
    assert "## Last 7 days" in text
    assert "Days since last workout: 1." in text


def test_mcp_round_trip(seeded_db: str) -> None:
    """
    The MCP server answers initialize, tools/list and tools/call.

    :param seeded_db: Seeded database path.
    """
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "query",
                "arguments": {"sql": "SELECT COUNT(*) AS n FROM sleep"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "query", "arguments": {"sql": "DELETE FROM sleep"}},
        },
    ]
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()
    GarminMCPServer(seeded_db).serve(stdin, stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4]
    assert len(responses[1]["result"]["tools"]) == 4
    payload = json.loads(responses[2]["result"]["content"][0]["text"])
    assert payload["rows"] == [[3]]
    assert responses[3]["result"]["isError"] is True
