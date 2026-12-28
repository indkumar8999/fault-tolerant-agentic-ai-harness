"""A small generic MCP server with one tool for each recovery policy.

It writes its own log of effects to SQLite, so tests can count what really happened without
trusting the runtime's database. Run it with: python -m agent_harness.toolbox
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS effects (
    id INTEGER PRIMARY KEY, tool TEXT NOT NULL, operation_key TEXT, detail TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_add_per_key
    ON effects (operation_key) WHERE tool = 'counter_add';
"""


def create_server(path: str | Path, *, delay_after_effect: float = 0) -> MCPServer:
    """`delay_after_effect` holds back responses, so tests can break a call after it acts."""
    server = MCPServer("toolbox")

    @contextmanager
    def database() -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(path, timeout=10)
        try:
            conn.executescript(SCHEMA)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def record(conn: sqlite3.Connection, tool: str, key: str | None, detail: str) -> None:
        conn.execute(
            "INSERT INTO effects (tool, operation_key, detail) VALUES (?, ?, ?)",
            (tool, key, detail),
        )

    @server.tool()
    def kv_get(key: str) -> dict[str, Any]:
        """Read a value. Read-only."""
        with database() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        time.sleep(delay_after_effect)
        return {"value": row[0] if row else None}

    @server.tool()
    def kv_set(key: str, value: str) -> dict[str, Any]:
        """Write a value. Naturally idempotent: repeating it changes nothing more."""
        with database() as conn:
            conn.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, value))
            record(conn, "kv_set", None, f"{key}={value}")
        time.sleep(delay_after_effect)
        return {"ok": True}

    @server.tool()
    def counter_add(name: str, amount: int, idempotency_key: str) -> dict[str, Any]:
        """Add to a counter. Idempotent because repeated keys are ignored."""
        with database() as conn:
            seen = conn.execute(
                "SELECT 1 FROM effects WHERE tool = 'counter_add' AND operation_key = ?",
                (idempotency_key,),
            ).fetchone()
            if not seen:
                conn.execute(
                    """INSERT INTO kv VALUES (?, ?) ON CONFLICT (key)
                       DO UPDATE SET value = CAST(value AS INTEGER) + excluded.value""",
                    (f"counter:{name}", str(amount)),
                )
                record(conn, "counter_add", idempotency_key, f"{name}+{amount}")
            total = conn.execute(
                "SELECT value FROM kv WHERE key = ?", (f"counter:{name}",)
            ).fetchone()[0]
        time.sleep(delay_after_effect)
        return {"total": int(total)}

    @server.tool()
    def ledger_append(entry: str, operation_key: str) -> dict[str, Any]:
        """Append to a ledger. Repeating it duplicates the entry; ledger_status can tell."""
        with database() as conn:
            record(conn, "ledger_append", operation_key, entry)
        time.sleep(delay_after_effect)
        return {"appended": entry}

    @server.tool()
    def ledger_status(operation_key: str) -> dict[str, Any]:
        """Report whether a ledger_append with this key took effect. Read-only."""
        with database() as conn:
            row = conn.execute(
                "SELECT detail FROM effects WHERE tool = 'ledger_append' AND operation_key = ?",
                (operation_key,),
            ).fetchone()
        if row is None:
            return {"status": "not_found"}
        return {"status": "done", "result": {"appended": row[0]}}

    @server.tool()
    def send_message(text: str) -> dict[str, Any]:
        """Send a message. It can't be repeated safely, or checked afterwards."""
        with database() as conn:
            record(conn, "send_message", None, text)
        time.sleep(delay_after_effect)
        return {"sent": text}

    return server


if __name__ == "__main__":
    create_server(
        os.environ.get("TOOLBOX_DB", "toolbox.db"),
        delay_after_effect=float(os.environ.get("TOOLBOX_DELAY_AFTER_EFFECT", "0")),
    ).run("stdio")
