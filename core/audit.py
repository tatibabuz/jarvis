"""Append-only audit log (SQLite table guarded by triggers).

Callers pass details through redact before logging; this module redacts
again defensively.
"""
from __future__ import annotations
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .redact import redact_obj


def log_event(conn: sqlite3.Connection, event_type: str, project_id: str, details: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, type, project, details) VALUES (?, ?, ?, ?)",
        (
            datetime.now(timezone.utc).isoformat(),
            event_type,
            project_id,
            json.dumps(redact_obj(details), ensure_ascii=False),
        ),
    )


def tail_events(conn: sqlite3.Connection, project_id: str | None = None, n: int = 20) -> list[dict]:
    if project_id:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE project = ? ORDER BY id DESC LIMIT ?", (project_id, n)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    return [
        {"id": r["id"], "ts": r["ts"], "type": r["type"], "project": r["project"], **json.loads(r["details"])}
        for r in reversed(rows)
    ]
