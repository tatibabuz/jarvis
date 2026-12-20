"""Which applications the owner is working with (owner requirement 2026-12-19): usually several at once, some of them
under other windows because they have to keep running.

`serve` looks every few seconds (its own lane, core/lanes.py) and adds up, per application and minute:
  used      seconds in front while the owner was at the PC (keyboard/mouse input in the last minutes)
  working   seconds it did real work wherever its window was: processor time or data moved, its child processes
            included (a build started from an editor belongs to the editor)
  sound     seconds it was audible (music, a video), so a player under other windows counts (core/audio.py)
At the moment of a decision two more facts are read: the microphone or camera is in use (a call), and Claude Code
says one of its sessions is busy (it mostly waits for the network, so processor time would not show it).

work_set() turns this into "in use, and why"; core/power.py acts on it and tells the owner. Time is counted back from
when the owner was last active, so asking from the phone an hour later still means the work they left.

Only application names and seconds are kept, for two hours, in Jarvis's own database. Window titles, pages, files and
keystrokes are never read.
"""
from __future__ import annotations
import json
import logging
import sqlite3
import time
from typing import Any, Callable, Iterable, Optional

log = logging.getLogger("jarvis.usage")
KV_KEY = "app_usage"
SAMPLE_S, SAVE_S = 10, 30
KEEP_MIN = 120                      # minutes of history
RECENT_MIN, USED_S = 30, 60         # in use: at least this long in front within these minutes
WORK_MIN, WORK_S = 4, 60            # working: at least this long at work within these minutes
SOUND_S = 20                        # audible this long within WORK_MIN (a notification sound is not enough)
CORE_SHARE, BYTES_S = 0.15, 500_000  # "at work": this share of one processor core, or this much data per second
PRESENT_S = 300                     # input within this time = the owner is at the PC
ENOUGH_MIN = 5                      # with less observation than this Jarvis asks instead of judging


def load(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (KV_KEY,)).fetchone()
    return json.loads(row["value"]) if row else {"apps": {}, "minutes": []}


def _claude_busy() -> bool:
    """A Claude Code session of any profile is working right now (core/live_sessions.py)."""
    from .claude_cli import load_profiles
    from .claude_sessions import CLAUDE_PROJECTS
    from .live_sessions import scan
    dirs = {("default", CLAUDE_PROJECTS)}
    for name, p in load_profiles().items():
        folder = getattr(p, "effective_config_dir", None)
        if folder:
            dirs.add((name, folder / "projects"))
    return any(s.busy and s.kind != "print" for s in scan(dirs))


class Watcher:
    """The work of the `usage` lane: one sample per call, always idle afterwards."""

    def __init__(self, win: Any = None, clock: Callable[[], float] = time.time,
                 idle: Optional[Callable[[], Optional[float]]] = None):
        from .habits import Proposer
        self.propose = Proposer(clock)
        self.win, self.clock, self.idle = win, clock, idle
        self.data: Optional[dict] = None
        self.last = self.saved = 0.0
        self.stats: dict[int, tuple] = {}

    def __call__(self, conn: sqlite3.Connection, ctx: Any = None, _force: bool = False) -> bool:
        from . import power
        win = self.win or power._windows()
        now = self.clock()
        if self.data is None:
            self.data = load(conn)
        apps = power.applications(power.load_apps(), win, terminals=True)
        procs = win.processes()
        stats = win.activity()
        dt = now - self.last
        if 0 < dt <= 4 * SAMPLE_S:                   # otherwise the PC slept or Jarvis was busy: nothing is guessed
            idle = self.idle() if self.idle else _idle()
            front = power.in_front(apps, win) if idle is not None and idle < PRESENT_S else None
            belongs = self._owners(apps, procs, stats)
            work = self._working(belongs, stats, dt)
            sound = {belongs(p) for p in win.playing()} - {None}
            self._add(int(now // 60), dt, front, work, sound)
            power.follow(conn, front, win, apps)
            self.propose(conn, getattr(ctx, "notifier", None), win, power.load_apps(), front)
        self.last, self.stats = now, stats
        if now - self.saved >= SAVE_S:
            self.saved = now
            conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = "
                         "excluded.value", (KV_KEY, json.dumps(self.data, ensure_ascii=False)))
        return False

    @staticmethod
    def _owners(apps: list[dict], procs: dict[int, str], stats: dict[int, tuple]) -> Callable[[int], Optional[str]]:
        """pid -> the application it belongs to, itself or through its parents. `stats`: power.Windows.activity."""
        from . import power
        owner = {p: a["name"] for a in apps for p in power._pids(a, procs)}

        def belongs(pid: int) -> Optional[str]:
            for _ in range(12):
                if pid in owner:
                    return owner[pid]
                me = stats.get(pid)
                parent = stats.get(me[0]) if me else None
                if parent is None or parent[1] > me[1]:          # the parent is gone and its number was reused
                    return None
                pid = me[0]
            return None
        return belongs

    def _working(self, belongs: Callable[[int], Optional[str]], stats: dict[int, tuple], dt: float) -> set[str]:
        """Applications whose process tree worked since the last sample."""
        cpu: dict[str, float] = {}
        moved: dict[str, float] = {}
        for pid, s in stats.items():
            old = self.stats.get(pid)
            before = old if old and old[1] == s[1] else (0, 0, 0.0, 0)      # a new process: all it did is new
            if not old and s[1] < self.last - 1:
                continue                                                    # first seen, but not new
            name = belongs(pid)
            if name:
                cpu[name] = cpu.get(name, 0) + s[2] - before[2]
                moved[name] = moved.get(name, 0) + s[3] - before[3]
        return {n for n in cpu if cpu[n] / dt >= CORE_SHARE or moved[n] / dt >= BYTES_S}

    def _add(self, minute: int, dt: float, front: Optional[str], work: Iterable[str],
             sound: Iterable[str]) -> None:
        d = self.data
        if minute not in d["minutes"]:
            d["minutes"] = [m for m in d["minutes"] if m > minute - KEEP_MIN] + [minute]
            d["apps"] = {n: kept for n, rows in d["apps"].items()
                         if (kept := {m: v for m, v in rows.items() if int(m) > minute - KEEP_MIN})}
        for i, names in enumerate(([front] if front else [], work, sound)):
            for n in names:
                row = d["apps"].setdefault(n, {}).setdefault(str(minute), [0, 0, 0])
                row += [0] * (3 - len(row))          # rows written before sound was observed
                row[i] = round(row[i] + dt, 1)


def _idle() -> Optional[float]:
    from .presence import _idle_seconds
    return _idle_seconds()


def summary(conn: sqlite3.Connection, apps: list[dict], win: Any, now: Optional[float] = None,
            claude_busy: Optional[Callable[[], bool]] = None) -> dict:
    """Every running application with what is known about its use. `reasons`: front | used | call | audio | working; an
    application without a reason is one the owner is not working with."""
    from . import power
    d = load(conn)
    minute = int((time.time() if now is None else now) // 60)
    used = {n: {int(m): v[0] for m, v in rows.items() if v[0]} for n, rows in d["apps"].items()}
    last = max((m for rows in used.values() for m in rows), default=minute)       # the owner's last active minute
    try:
        claude = (claude_busy or _claude_busy)()
    except Exception as e:  # noqa: BLE001 - one signal less
        log.warning("Claude sessions not readable: %s", e)
        claude = False
    calls, front, procs, out = win.in_call(), power.in_front(apps, win), win.processes(), []
    for a in power.applications(apps, win, terminals=True):
        mine = used.get(a["name"], {})
        recent = sum(s for m, s in mine.items() if m > last - RECENT_MIN)
        late = [v for m, v in d["apps"].get(a["name"], {}).items() if int(m) > minute - WORK_MIN]
        work, sound = (sum(v[i] for v in late if len(v) > i) for i in (1, 2))
        call = bool(calls & {procs[p] for p in power._pids(a, procs)})
        reasons = [r for r, yes in (("front", a["name"] == front), ("used", recent >= USED_S), ("call", call), (
            "audio", sound >= SOUND_S), ("working", work >= WORK_S or (a["name"] == "Claude" and claude))) if yes]
        out.append({"name": a["name"], "reasons": reasons, "minutes_used_recently": round(recent / 60, 1),
                    "last_used_minutes_ago": minute - max(mine) if mine else None})
    out.sort(key=lambda x: (-len(x["reasons"]), -x["minutes_used_recently"], x["name"]))
    return {"observed_minutes": sum(m > minute - KEEP_MIN for m in d["minutes"]), "applications": out}
