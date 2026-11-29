"""Phase C4: Human Presence Detection — the human's return hands control back.

Signals (Windows, interactive user session only; read-only, nothing is changed):
- idle time from GetLastInputInfo: real keyboard/mouse input only. Background CPU, network,
  audio or window activity does not reset it.
- session lock state from WTSQuerySessionInformation(WTSSessionInfoEx).

PresenceTracker keeps one durable state in the kv table (shared by every Jarvis process):
  ACTIVE -> AWAY       idle >= away_after_s (default 15 min) or the session is locked
  AWAY -> RETURNING    the session is unlocked and input is recent
  RETURNING -> ACTIVE  input seen AGAIN at least confirm_s later: the human is back ("returned")
  RETURNING -> AWAY    no further input (a bumped mouse, a stray key) — not a return
Only an AWAY -> ACTIVE transition is a return. A human who never left (e.g. ran `task-run` and
kept working) is not "returning", so Jarvis is not interrupted by ordinary use of the machine.

On a return (handle_return):
- JARVIS_RUNNING  -> RETURN_REQUESTED: the task loop starts no new Claude turn; the current
                     turn finishes (safe point), state is persisted, the lock is released and the
                     handback summary is sent; ownership ends HANDOFF_READY.
- PAUSED_RATE_LIMIT -> HUMAN_ACTIVE: the limit wait is cancelled; nothing resumes later.
- JARVIS_AUTHORIZED -> HUMAN_ACTIVE: an approved task that has not started does not start.
Nothing ever resumes because the machine becomes idle again: control returns to Jarvis only by a
fresh explicit delegation (`jarvis.py takeover`, which needs its own approval).

On going AWAY by inactivity, Jarvis may send one handoff OFFER per away period: its own unfinished runs, and the
step the owner's own work is really on (core/watch.away_offer_lines), each answerable in words. An offer
authorizes nothing.
"""
from __future__ import annotations
import ctypes
import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .audit import log_event
from .db import connect, transaction
from .ownership import OwnershipState as O
from .state import ProjectState, set_ownership
from .telegram import TelegramNotifier

KV_KEY = "presence"
ACTIVE, AWAY, RETURNING = "ACTIVE", "AWAY", "RETURNING"


@dataclass
class PresenceSample:
    idle_s: Optional[float]     # seconds since the last real input; None = unavailable
    locked: Optional[bool]      # None = unknown


@dataclass
class PresenceSettings:
    away_after_s: int = 900     # brief §2: fifteen minutes of inactivity
    confirm_s: int = 20         # a return needs input again at least this much later
    sample_s: float = 15.0      # watcher interval inside a running task


# ---------------------------------------------------------------- Windows signals

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def _idle_seconds() -> Optional[float]:
    try:
        info = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF   # same 32-bit clock as dwTime
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except (AttributeError, OSError):
        return None


def _session_locked() -> Optional[bool]:
    """WTSSessionInfoEx level 1, SessionFlags: 0 = WTS_SESSIONSTATE_LOCK, 1 = UNLOCK."""
    try:
        wts, k32 = ctypes.windll.wtsapi32, ctypes.windll.kernel32
        sid = ctypes.c_ulong()
        if not k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid)):
            return None
        buf, size = ctypes.c_void_p(), ctypes.c_ulong()
        if not wts.WTSQuerySessionInformationW(None, sid.value, 25, ctypes.byref(buf), ctypes.byref(size)):
            return None
        try:
            # WTSINFOEXW: DWORD Level; union (8-byte aligned: it holds LARGE_INTEGERs) WTSINFOEX_LEVEL1_W
            # { ULONG SessionId; WTS_CONNECTSTATE_CLASS SessionState; LONG SessionFlags; ... }
            # -> SessionId at 8, SessionFlags at 16 (verified on Windows 11: Level=1, SessionId matches)
            if ctypes.c_ulong.from_address(buf.value + 8).value != sid.value:
                return None
            flags = ctypes.c_long.from_address(buf.value + 16).value
        finally:
            wts.WTSFreeMemory(buf)
        return {0: True, 1: False}.get(flags)
    except (AttributeError, OSError):
        return None


def sample() -> PresenceSample:
    return PresenceSample(_idle_seconds(), _session_locked())


# ---------------------------------------------------------------- durable tracker

def _now() -> datetime:
    return datetime.now(timezone.utc)


def load_state(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (KV_KEY,)).fetchone()
    return json.loads(row["value"]) if row else {"state": ACTIVE, "since": None, "offered": False}


def update(conn: sqlite3.Connection, s: PresenceSample, settings: PresenceSettings = PresenceSettings(),
           now: Optional[datetime] = None) -> Optional[str]:
    """Feeds one sample. Returns 'away', 'returned' or None. Atomic across processes."""
    now = now or _now()
    if s.idle_s is None:
        return None  # no reliable signal: never infer presence or absence
    away_now = bool(s.locked) or s.idle_s >= settings.away_after_s
    event = None
    with transaction(conn):
        st = load_state(conn)
        state = st["state"]
        if state == ACTIVE and away_now:
            st = {"state": AWAY, "since": now.isoformat(), "reason": "locked" if s.locked else "idle",
                  "offered": False}
            event = "away"
        elif state == AWAY and not away_now and s.idle_s < settings.away_after_s and not s.locked:
            st = {**st, "state": RETURNING, "returning_at": now.isoformat()}
        elif state == RETURNING:
            t0 = datetime.fromisoformat(st["returning_at"])
            elapsed = (now - t0).total_seconds()
            if s.locked:
                st = {**st, "state": AWAY}
            elif elapsed >= settings.confirm_s:
                if s.idle_s < elapsed:          # input happened after the first sign: really back
                    st = {"state": ACTIVE, "since": now.isoformat(), "offered": False}
                    event = "returned"
                else:                           # a single bump; still away
                    st = {**st, "state": AWAY}
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (KV_KEY, json.dumps({**st, "last_sample": now.isoformat(), "idle_s": s.idle_s,
                                          "locked": s.locked})))
        if event:
            log_event(conn, "human_" + event, "jarvis", {"idle_s": round(s.idle_s), "locked": s.locked,
                                                          "reason": st.get("reason")})
    return event


# ---------------------------------------------------------------- reactions

def _projects(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT project_id FROM project_state ORDER BY project_id")]


def handle_return(conn: sqlite3.Connection, notifier: Optional[TelegramNotifier] = None,
                  reason: str = "human returned") -> list[dict]:
    """Stops Jarvis-owned work at the next safe point and releases ownership. Never resumes anything."""
    from .advance import halt_project
    from .limit_wait import cancel_waits
    actions = []
    halted = halt_project(conn, None, reason, notifier)   # C6: no task range continues after a return
    if halted:
        actions.append({"project": "*", "from": "task ranges", "to": "HALTED", "note": f"{halted}"})
    for project in _projects(conn):
        owner = ProjectState.load(conn, project).ownership
        if owner == O.JARVIS_RUNNING:
            set_ownership(conn, project, O.RETURN_REQUESTED, reason)
            actions.append({"project": project, "from": owner.value, "to": O.RETURN_REQUESTED.value,
                            "note": "current Claude turn finishes; no new turn starts; handback follows"})
        elif owner in (O.PAUSED_RATE_LIMIT, O.JARVIS_AUTHORIZED):
            cancelled = cancel_waits(conn, project, reason) if owner == O.PAUSED_RATE_LIMIT else []
            set_ownership(conn, project, O.HUMAN_ACTIVE, reason)
            actions.append({"project": project, "from": owner.value, "to": O.HUMAN_ACTIVE.value,
                            "note": f"limit wait cancelled: {cancelled}" if cancelled else "not started"})
    if actions:
        with transaction(conn):
            log_event(conn, "human_return_handled", "jarvis", {"reason": reason, "actions": actions})
        if notifier:
            notifier.send(conn, f"return:{_now().isoformat()[:19]}", "Jarvis · kontrol sende", [
                *[f"{a['project']}: {a['from']} -> {a['to']} ({a['note']})" for a in actions],
                "Jarvis yeni bir Claude adımı başlatmayacak ve kendiliğinden devam etmeyecek.",
                "Yeniden devretmek için: python jarvis.py takeover <task_run_id> (ayrı onay gerekir)."])
    return actions


def resumable(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Latest run per project that a fresh delegation could continue: Jarvis's own development work, not a
    verification of the owner's commits, and not a task the owner has finished since (core/progress.py)."""
    from .continuation import CONTINUABLE
    rows = conn.execute("SELECT * FROM task_runs t WHERE created_at = (SELECT MAX(created_at) FROM task_runs "
                        "WHERE project = t.project AND kind != 'verify') ORDER BY project").fetchall()
    return [r for r in rows if r["status"] in CONTINUABLE and r["kind"] != "verify" and not _done(conn, r)
            and ProjectState.load(conn, r["project"]).ownership in (O.HUMAN_ACTIVE, O.HANDOFF_READY)]


def _done(conn: sqlite3.Connection, run: sqlite3.Row) -> bool:
    from .config import load_project_config
    from .progress import done_tasks
    from .planning import roadmap_ids
    try:
        cfg = load_project_config(run["project"])
    except (FileNotFoundError, ValueError):
        return False
    return run["task_id"] in done_tasks(conn, cfg, roadmap_ids(cfg))


def offer_on_away(conn: sqlite3.Connection, notifier: Optional[TelegramNotifier]) -> bool:
    """One handoff OFFER per away period (idle, not lock), only if something can be continued."""
    st = load_state(conn)
    if st.get("state") != AWAY or st.get("offered") or st.get("reason") != "idle":
        return False
    rows = resumable(conn)
    with transaction(conn):
        st["offered"] = True
        conn.execute("UPDATE kv SET value = ? WHERE key = ?", (json.dumps(st), KV_KEY))
    lines = [f"• {r['project']}: {r['task_id']} — Jarvis'in yarım kalan işi ({STATUS_TR.get(r['status'], r['status'])}"
             f"). Devam etmemi istersen “{r['project']} devam et” yazman yeterli." for r in rows]
    try:                    # the owner's own work, where it really stands (core/watch.py, core/progress.py)
        from .watch import away_offer_lines
        lines += away_offer_lines(conn, skip={r["project"] for r in rows})
    except Exception:  # noqa: BLE001 - the offer is a courtesy; it never breaks presence handling
        pass
    if not lines or not notifier:
        return False
    notifier.send(conn, f"offer:{st['since']}", "Jarvis · devralma teklifi (onay değildir)", [
        "Bilgisayar 15 dakikadır boşta. İstersen kaldığın yerden devam edebilirim:", *lines,
        "Bu mesaj hiçbir şeyi başlatmaz: sen yazmadan ve onaylamadan hiçbir şey başlamaz."])
    with transaction(conn):
        log_event(conn, "handoff_offer", "jarvis", {"task_runs": [r["task_run_id"] for r in rows],
                                                    "lines": len(lines)})
    return True


STATUS_TR = {"PAUSED_LIMIT": "kullanım limiti bekliyor", "INTERRUPTED": "yarıda kesildi", "BLOCKED": "durdu",
             "FAILED": "hata verdi", "RETURNED": "sana geri verildi"}


def observe(conn: sqlite3.Connection, s: PresenceSample, notifier: Optional[TelegramNotifier] = None,
            settings: PresenceSettings = PresenceSettings(), now: Optional[datetime] = None) -> Optional[str]:
    """The keyboard is recorded, but a return to the computer no longer takes work back from Jarvis (owner
    requirement 2026-10-23: they hand a project over and keep using the computer for other work). Work is handed
    back per project when the owner works in THAT project again (core/watch.project_return) or asks (/geri)."""
    ev = update(conn, s, settings, now)
    if ev == "away":
        offer_on_away(conn, notifier)
    return ev


class PresenceWatcher:
    """Samples presence on its own thread and DB connection while a task runs, so a return during a
    long Claude turn is noticed; the task loop reacts at its next safe point."""

    def __init__(self, db_file: Path, sampler: Callable[[], PresenceSample], settings: PresenceSettings,
                 notifier: Optional[TelegramNotifier] = None):
        self.db_file, self.sampler, self.settings, self.notifier = db_file, sampler, settings, notifier
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="jarvis-presence", daemon=True)

    def _loop(self) -> None:
        conn = connect(self.db_file)
        try:
            while not self._stop.is_set():
                try:
                    observe(conn, self.sampler(), self.notifier, self.settings)
                except Exception:  # noqa: BLE001 - a sampling failure must never break the task
                    pass
                self._stop.wait(self.settings.sample_s)
        finally:
            conn.close()

    def __enter__(self) -> "PresenceWatcher":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def db_file_of(conn: sqlite3.Connection) -> Path:
    return Path(next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"))


# ---------------------------------------------------------------- explicit return / take over again

def request_return(conn: sqlite3.Connection, project: str, actor: str,
                   notifier: Optional[TelegramNotifier] = None) -> list[dict]:
    """The owner asks for control back explicitly: same effect as a detected return, one project."""
    from .advance import halt_project
    from .limit_wait import cancel_waits
    owner = ProjectState.load(conn, project).ownership
    reason = f"return requested by {actor}"
    halt_project(conn, project, reason, notifier)
    if owner == O.JARVIS_RUNNING:
        set_ownership(conn, project, O.RETURN_REQUESTED, reason)
        action = {"project": project, "from": owner.value, "to": O.RETURN_REQUESTED.value,
                  "note": "current Claude turn finishes; no new turn starts; handback follows"}
    elif owner in (O.PAUSED_RATE_LIMIT, O.JARVIS_AUTHORIZED):
        cancelled = cancel_waits(conn, project, reason) if owner == O.PAUSED_RATE_LIMIT else []
        set_ownership(conn, project, O.HUMAN_ACTIVE, reason)
        action = {"project": project, "from": owner.value, "to": O.HUMAN_ACTIVE.value,
                  "note": f"limit wait cancelled: {cancelled}" if cancelled else "not started"}
    else:
        return []
    with transaction(conn):
        log_event(conn, "return_requested", project, {"actor": actor, **action})
    if notifier:
        notifier.send(conn, f"return:{project}:{_now().isoformat()[:19]}", "Jarvis · kontrol sende",
                      [f"{project}: {action['from']} -> {action['to']} ({action['note']})",
                       "Jarvis kendiliğinden devam etmeyecek."])
    return [action]


def takeover(conn: sqlite3.Connection, task_run_id: str, writer, reviewer,
             notifier: Optional[TelegramNotifier] = None, ttl_s: int = 3600, packages_dir: Optional[Path] = None,
             keep_wait: bool = False, plain_lines: Optional[list[str]] = None, title: Optional[str] = None):
    """'Jarvis take over again' (brief §2): a FRESH explicit delegation. It builds a continuation
    package of the task and offers it for approval (C2); nothing runs until that approval is given.
    Issuing it is the owner's acknowledgement of a pending handback (HANDOFF_READY -> HUMAN_ACTIVE)."""
    from .continuation import ContinuationError, build_package, propose_continuation
    row = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (task_run_id,)).fetchone()
    if row is None:
        raise ContinuationError(f"unknown task run {task_run_id}")
    latest = conn.execute("SELECT task_run_id FROM task_runs WHERE project = ? ORDER BY created_at DESC, rowid DESC "
                          "LIMIT 1", (row["project"],)).fetchone()
    if latest["task_run_id"] != task_run_id:
        raise ContinuationError(f"a newer task run exists for {row['project']}: {latest['task_run_id']}")
    kw = {"packages_dir": packages_dir} if packages_dir else {}
    pkg = build_package(conn, task_run_id, **kw)   # refuses unsafe or unfinished-able sources first
    if ProjectState.load(conn, row["project"]).ownership == O.HANDOFF_READY:
        set_ownership(conn, row["project"], O.HUMAN_ACTIVE, f"owner takeover command for {task_run_id}")
    with transaction(conn):
        log_event(conn, "takeover_requested", row["project"], {"task_run_id": task_run_id,
                                                                "package_id": pkg.package_id})
    return propose_continuation(conn, pkg.package_id, writer, reviewer, notifier=notifier, ttl_s=ttl_s,
                                keep_wait=keep_wait, plain_lines=plain_lines,
                                **({"title": title} if title else {}))
