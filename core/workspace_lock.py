"""Single-writer workspace lock and interactive-session detection (Phase B).

One active writer per workspace: a durable row in SQLite, acquired under BEGIN IMMEDIATE.
A lock is only considered stale when BOTH its lease has expired AND its holder process is
gone (by PID and creation time, so a reused PID does not keep a dead lock alive); otherwise it stays held (a slow writer is never pre-empted). A human can always force
a release, which is audited.

Before Jarvis takes a workspace it also refuses if any Claude profile shows a recently active
interactive session for that directory (session files modified within the window that were
not started by Jarvis): an interactive human session is never taken over without a handoff.
"""
from __future__ import annotations
import os
import socket
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from .audit import log_event
from .claude_sessions import encode_project_dir
from .db import transaction
from .procs import owner_alive


class LockHeld(RuntimeError):
    pass


class InteractiveSessionActive(RuntimeError):
    pass


@dataclass
class LockInfo:
    workspace: str
    holder: str
    task_key: str
    pid: int
    host: str
    acquired_at: str
    lease_expires_at: str


def _key(workspace: Path) -> str:
    return os.path.normcase(str(Path(workspace).resolve()))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    try:  # pragma: no cover
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def current(conn: sqlite3.Connection, workspace: Path) -> Optional[LockInfo]:
    row = conn.execute("SELECT * FROM workspace_locks WHERE workspace = ?", (_key(workspace),)).fetchone()
    return LockInfo(**{k: row[k] for k in row.keys()}) if row else None


def acquire(conn: sqlite3.Connection, workspace: Path, holder: str, task_key: str, *, lease_s: int = 1800,
            pid: Optional[int] = None, now: Optional[datetime] = None,
            alive: Optional[Callable[[int], bool]] = None) -> LockInfo:
    now = now or _now()
    pid = pid or os.getpid()
    ws = _key(workspace)
    with transaction(conn):
        row = conn.execute("SELECT * FROM workspace_locks WHERE workspace = ?", (ws,)).fetchone()
        if row and row["holder"] != holder:
            expired = datetime.fromisoformat(row["lease_expires_at"]) <= now
            holder_alive = alive(row["pid"]) if alive else owner_alive(row["pid"], row["acquired_at"])
            if not (expired and not holder_alive):
                raise LockHeld(f"workspace is locked by {row['holder']} (task {row['task_key']}, pid {row['pid']}, "
                               f"lease until {row['lease_expires_at']})")
            log_event(conn, "lock_stale_recovered", task_key.split(":")[0],
                      {"workspace": ws, "previous_holder": row["holder"], "previous_pid": row["pid"]})
        info = LockInfo(ws, holder, task_key, pid, socket.gethostname(), now.isoformat(),
                        (now + timedelta(seconds=lease_s)).isoformat())
        conn.execute("INSERT OR REPLACE INTO workspace_locks(workspace, holder, task_key, pid, host, acquired_at, "
                     "lease_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (info.workspace, info.holder, info.task_key, info.pid, info.host, info.acquired_at,
                      info.lease_expires_at))
        log_event(conn, "lock_acquired", task_key.split(":")[0], {"workspace": ws, "holder": holder, "pid": pid})
    return info


def renew(conn: sqlite3.Connection, workspace: Path, holder: str, lease_s: int = 1800) -> None:
    with transaction(conn):
        cur = conn.execute("UPDATE workspace_locks SET lease_expires_at = ? WHERE workspace = ? AND holder = ?",
                           ((_now() + timedelta(seconds=lease_s)).isoformat(), _key(workspace), holder))
        if cur.rowcount != 1:
            raise LockHeld("lock is not held by this holder")


def release(conn: sqlite3.Connection, workspace: Path, holder: str) -> bool:
    with transaction(conn):
        cur = conn.execute("DELETE FROM workspace_locks WHERE workspace = ? AND holder = ?", (_key(workspace), holder))
        if cur.rowcount:
            log_event(conn, "lock_released", holder, {"workspace": _key(workspace), "holder": holder})
        return bool(cur.rowcount)


def force_release(conn: sqlite3.Connection, workspace: Path, actor: str, reason: str) -> Optional[LockInfo]:
    """Human-only escape hatch (CLI). Audited with the previous holder."""
    prev = current(conn, workspace)
    with transaction(conn):
        conn.execute("DELETE FROM workspace_locks WHERE workspace = ?", (_key(workspace),))
        log_event(conn, "lock_force_released", "jarvis", {"workspace": _key(workspace), "actor": actor,
                                                          "reason": reason, "previous": prev.__dict__ if prev else None})
    return prev


def interactive_sessions(workspace: Path, projects_dirs: Iterable[tuple[str, Path]], exclude: set[str],
                         window_s: int = 900, now: Optional[float] = None) -> list[tuple[str, str, int]]:
    """(profile, session_id, age_s) for session files of `workspace` touched within the window and
    not started by Jarvis. Session contents are never read."""
    now = now or time.time()
    found = []
    for profile_name, projects in projects_dirs:
        folder = projects / encode_project_dir(workspace)
        if not folder.is_dir():
            continue
        for f in folder.glob("*.jsonl"):
            age = int(now - f.stat().st_mtime)
            if age <= window_s and f.stem not in exclude:
                found.append((profile_name, f.stem, age))
    return sorted(found, key=lambda x: x[2])
