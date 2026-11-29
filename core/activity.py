"""What Jarvis is doing right now, per project (owner requirement 2026-10-24: "başladın mı?" was answered from a
stale record while Jarvis was running the tests). Every long step records itself here while it runs — the checks
before a takeover starts, a Writer turn, the tests (with "17/26"), a review — and every status answer reads it.

Written on a short connection of its own (callers may be inside a transaction) and never allowed to fail the
work. A record whose process is gone is not reported: it describes nothing that is still happening."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, Optional

KEY = "activity:{}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_file(conn: sqlite3.Connection) -> Optional[str]:
    try:
        return next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main") or None
    except Exception:  # noqa: BLE001 - an in-memory or closed database: nothing is recorded
        return None


def _write(conn: sqlite3.Connection, project: str, value: Optional[dict]) -> None:
    path = _db_file(conn)
    if not path:
        return
    try:
        c = sqlite3.connect(path, timeout=5)
        try:
            if value is None:
                c.execute("DELETE FROM kv WHERE key = ?", (KEY.format(project),))
            else:
                c.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = "
                          "excluded.value", (KEY.format(project), json.dumps(value, ensure_ascii=False)))
            c.commit()
        finally:
            c.close()
    except Exception:  # noqa: BLE001 - reporting never stops the work
        pass


def begin(conn: sqlite3.Connection, project: str, what: str) -> None:
    """`what`: the step in the owner's words, e.g. "işini kontrol etmek için testleri çalıştırıyorum"."""
    _write(conn, project, {"what": what, "since": _now(), "pid": os.getpid(), "step": None, "total": None,
                           "label": None})


def step(conn: sqlite3.Connection, project: str, i: int, total: int, label: str) -> None:
    a = current(conn, project, alive_only=False) or {"what": "testleri çalıştırıyorum", "since": _now(),
                                                      "pid": os.getpid()}
    a.update(step=i, total=total, label=label[:120], step_since=_now())
    _write(conn, project, a)


def end(conn: sqlite3.Connection, project: str) -> None:
    _write(conn, project, None)


def current(conn: sqlite3.Connection, project: str, alive_only: bool = True) -> Optional[dict]:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (KEY.format(project),)).fetchone()
    if row is None:
        return None
    try:
        a = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    if alive_only:
        from .procs import owner_alive
        if not owner_alive(a.get("pid"), a.get("since") or _now()):
            return None
    return a


def describe(a: Optional[dict]) -> Optional[str]:
    """The record in one plain sentence: "… (12 dakikadır; şu an 17/26: pnpm db:test:timeline)"."""
    if not a:
        return None
    try:
        mins = int((datetime.now(timezone.utc) - datetime.fromisoformat(a["since"])).total_seconds() // 60)
    except (KeyError, TypeError, ValueError):
        mins = None
    parts = ([f"{mins} dakikadır"] if mins is not None else []) + \
        ([f"şu an {a['step']}/{a['total']}: {a['label']}"] if a.get("step") else [])
    return a["what"] + (f" ({'; '.join(parts)})" if parts else "")


@contextmanager
def during(conn: sqlite3.Connection, project: str, what: str) -> Iterator[None]:
    """Records `what` for the duration of the block; the tests it runs report their progress ("17/26")."""
    from .evidence import TEST_PROGRESS
    begin(conn, project, what)
    token = TEST_PROGRESS.set(lambda i, n, argv: step(conn, project, i, n, " ".join(argv)))
    try:
        yield
    finally:
        TEST_PROGRESS.reset(token)
        end(conn, project)
