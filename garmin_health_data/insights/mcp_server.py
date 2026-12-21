"""
Minimal read-only MCP server over stdio for the Garmin database.

Implements the subset of the Model Context Protocol needed for tools (initialize,
tools/list, tools/call, ping) using newline-delimited JSON-RPC, so it has no
dependencies beyond the standard library.
"""

import json
import sys
from typing import Any, Callable, Dict, Optional, TextIO

from garmin_health_data.__version__ import __version__
from garmin_health_data.insights.readonly import (
    DEFAULT_MAX_ROWS,
    HARD_MAX_ROWS,
    connect_readonly,
    describe_database,
    run_query,
)
from garmin_health_data.insights.rollup import build_summary

PROTOCOL_VERSION = "2025-06-18"

TOOLS = [
    {
        "name": "query",
        "description": (
            "Run one read-only SQL (SQLite) statement against Matt's Garmin "
            "database and return columns and rows as JSON. Any SELECT is allowed, "
            "including joins, CTEs and window functions. The database cannot be "
            "modified. Results are capped (default "
            f"{DEFAULT_MAX_ROWS}, max {HARD_MAX_ROWS} rows) and queries time out "
            "after 30 seconds, so aggregate in SQL rather than pulling raw rows. "
            "Call describe_database first if unsure of the schema."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One SQL statement."},
                "max_rows": {
                    "type": "integer",
                    "description": f"Row cap, 1 to {HARD_MAX_ROWS}.",
                },
            },
            "required": ["sql"],
        },
    },
    {
        "name": "describe_database",
        "description": (
            "List tables and analysis views with their columns, plus notes on "
            "units, time zones and where metrics live. Pass a table name for its "
            "column types and definition (with column comments)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {
                    "type": "string",
                    "description": "Optional table or view name.",
                }
            },
        },
    },
    {
        "name": "daily_summary",
        "description": (
            "Shortcut for v_daily_summary rows (sleep, HRV, resting HR, "
            "readiness, stress, body battery, steps, workouts, training load) "
            "for an inclusive local date range. Defaults to the last 14 days."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "YYYY-MM-DD."},
            },
        },
    },
    {
        "name": "health_summary",
        "description": (
            "Markdown rollup: last 30 days vs the prior 90-day baseline, the "
            "last 7 days, and recent workouts."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class GarminMCPServer:
    """
    Stdio MCP server exposing read-only Garmin database tools.
    """

    def __init__(self, db_path: str) -> None:
        """
        Store the database path; the connection opens lazily.

        :param db_path: Path to the SQLite database file.
        """
        self.db_path = db_path
        self._conn = None

    @property
    def conn(self):
        """
        Return the shared read-only connection, opening it if needed.

        :return: SQLite connection.
        """
        if self._conn is None:
            self._conn = connect_readonly(self.db_path)
        return self._conn

    def _tool_query(self, args: Dict[str, Any]) -> str:
        """
        Handle the query tool.

        :param args: Tool arguments.
        :return: JSON text result.
        """
        result = run_query(
            self.conn, args["sql"], max_rows=args.get("max_rows", DEFAULT_MAX_ROWS)
        )
        return json.dumps(result, default=str, separators=(",", ":"))

    def _tool_describe(self, args: Dict[str, Any]) -> str:
        """
        Handle the describe_database tool.

        :param args: Tool arguments.
        :return: JSON text result.
        """
        return json.dumps(
            describe_database(self.conn, args.get("table")), default=str, indent=1
        )

    def _tool_daily(self, args: Dict[str, Any]) -> str:
        """
        Handle the daily_summary tool.

        :param args: Tool arguments.
        :return: JSON text result.
        """
        end = (
            args.get("end_date")
            or self.conn.execute("SELECT MAX(day) FROM v_daily_summary").fetchone()[0]
        )
        start = (
            args.get("start_date")
            or self.conn.execute("SELECT DATE(?, '-13 days')", (end,)).fetchone()[0]
        )
        cursor = self.conn.execute(
            "SELECT * FROM v_daily_summary WHERE day BETWEEN ? AND ? ORDER BY day",
            (start, end),
        )
        cols = [d[0] for d in cursor.description]
        rows = [list(r) for r in cursor.fetchmany(HARD_MAX_ROWS)]
        return json.dumps(
            {"columns": cols, "rows": rows}, default=str, separators=(",", ":")
        )

    def _tool_health(self, _args: Dict[str, Any]) -> str:
        """
        Handle the health_summary tool.

        :param _args: Tool arguments (unused).
        :return: Markdown text.
        """
        return build_summary(self.conn)

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Dispatch a tool call and wrap the result for MCP.

        :param name: Tool name.
        :param args: Tool arguments.
        :return: MCP tool result object.
        """
        handlers: Dict[str, Callable[[Dict[str, Any]], str]] = {
            "query": self._tool_query,
            "describe_database": self._tool_describe,
            "daily_summary": self._tool_daily,
            "health_summary": self._tool_health,
        }
        if name not in handlers:
            return {
                "content": [{"type": "text", "text": f"Unknown tool: {name}."}],
                "isError": True,
            }
        try:
            text = handlers[name](args or {})
            return {"content": [{"type": "text", "text": text}]}
        except Exception as exc:  # Report errors to the model, not as crashes.
            return {
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                "isError": True,
            }

    def handle(self, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Handle one JSON-RPC message.

        :param message: Parsed JSON-RPC request or notification.
        :return: Response object, or None for notifications.
        """
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:
            return None
        params = message.get("params") or {}
        if method == "initialize":
            result: Dict[str, Any] = {
                "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "garmin-health-data", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = self.call_tool(params.get("name", ""), params.get("arguments"))
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}."},
            }
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        """
        Read requests from stdin and write responses to stdout until EOF.

        :param stdin: Input stream.
        :param stdout: Output stream.
        """
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response: Optional[Dict[str, Any]] = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error."},
                }
            else:
                response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response, default=str) + "\n")
                stdout.flush()
