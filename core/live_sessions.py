"""Claude Code's own live-session registry (owner requirement 2026-10-23: Jarvis must see, at any moment, which
Claude Code session is working in which project).

Every interactive Claude Code process writes `<config dir>/sessions/<pid>.json` while it runs: its pid, the
process start time (`procStart`, Windows FILETIME ticks), the session id, the working directory and a
busy/idle status that Claude Code keeps current. It ties a process to a project exactly, which process listings
cannot do without reading command lines (Jarvis never does).

Read-only and structural: only those fields are read. The format is Claude Code's internal one, so everything is
tolerant: an unreadable file, a missing field or an unknown status yields "unknown" and the caller falls back to
the session-file heuristics (core/manual_work.classify). A record counts as alive only if a process with that pid
runs AND was created when the record says (pids are reused by Windows).
"""
from __future__ import annotations
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

FILETIME_EPOCH_S = 11_644_473_600     # seconds between 1601-01-01 and 1970-01-01
START_SLACK_S = 5                     # procStart is taken a moment before/after the OS creation time
STATUSES = ("busy", "idle")
MAX_FILES = 200


@dataclass
class LiveSession:
    profile: str
    pid: int
    session_id: str
    cwd: str
    status: str                      # busy | idle | unknown
    status_at: Optional[float]       # epoch seconds of the last status change, if recorded
    alive: bool
    kind: str = ""                   # interactive | ... (as recorded)
    name: str = ""                   # the session's name in Claude Code ("shopflow-87"), if it has one

    @property
    def busy(self) -> bool:
        return self.alive and self.status == "busy"


def registry_dir(projects_dir: Path) -> Path:
    """`<config dir>/projects` -> `<config dir>/sessions` (both belong to the same profile)."""
    return Path(projects_dir).parent / "sessions"


def proc_start_epoch(value) -> Optional[float]:
    try:
        return int(str(value)) / 10_000_000 - FILETIME_EPOCH_S
    except (TypeError, ValueError):
        return None


def _epoch(ms) -> Optional[float]:
    return ms / 1000 if isinstance(ms, (int, float)) and ms > 0 else None


def process_start(pid: int) -> Optional[float]:
    """Creation time (epoch) of a running process, None if it does not run."""
    from .procs import process_info
    info = process_info(pid)
    return info.created_at.timestamp() if info else None


def read(path: Path, profile: str, started: Callable[[int], Optional[float]] = process_start
         ) -> Optional[LiveSession]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("pid"), int) or not isinstance(d.get("sessionId"), str) \
            or not isinstance(d.get("cwd"), str):
        return None
    pid = d["pid"]
    recorded = proc_start_epoch(d.get("procStart"))
    actual = started(pid)
    alive = actual is not None and (recorded is None or abs(actual - recorded) <= START_SLACK_S)
    status = d.get("status") if d.get("status") in STATUSES else "unknown"
    return LiveSession(profile=profile, pid=pid, session_id=d["sessionId"], cwd=d["cwd"], status=status,
                       status_at=_epoch(d.get("statusUpdatedAt")) or _epoch(d.get("updatedAt")), alive=alive,
                       kind=str(d.get("kind") or ""), name=str(d.get("name") or "")[:60])


def scan(session_dirs: Iterable[tuple[str, Path]], started: Callable[[int], Optional[float]] = process_start
         ) -> list[LiveSession]:
    """Every live-registry record of every profile (`session_dirs`: (profile, <config dir>/projects))."""
    out = []
    for profile, projects in session_dirs:
        folder = registry_dir(projects)
        if not folder.is_dir():
            continue
        for f in sorted(folder.glob("*.json"))[:MAX_FILES]:
            s = read(f, profile, started)
            if s is not None:
                out.append(s)
    return out


def _inside(cwd: str, repo: Path) -> bool:
    a = os.path.normcase(os.path.abspath(cwd))
    r = os.path.normcase(os.path.abspath(str(repo)))
    return a == r or a.startswith(r.rstrip("\\/") + os.sep)


REGISTER_GRACE_S = 60     # a process that has just started may not have registered itself yet


def still_working(candidates: list[tuple[str, str, int]], session_dirs: Iterable[tuple[str, Path]],
                  started: Callable[[int], Optional[float]] = process_start) -> list[tuple[str, str, int]]:
    """Of recently written sessions (profile, session id, age_s), those that may still be working: the live
    registry clears a session that sits idle at its prompt, or whose process is gone (no live record in a profile
    that keeps a registry, after the registration grace). Without a usable record the session stays (cautious)."""
    session_dirs = list(session_dirs)
    records = {(s.profile, s.session_id): s for s in scan(session_dirs, started)}
    supported = {p for p, d in session_dirs if registry_dir(d).is_dir()}
    out = []
    for profile, sid, age in candidates:
        r = records.get((profile, sid))
        if r is not None and r.alive and r.status == "idle":
            continue
        if (r is not None and not r.alive) or (r is None and profile in supported and age > REGISTER_GRACE_S):
            continue
        out.append((profile, sid, age))
    return out


def in_repo(sessions: Iterable[LiveSession], repo: Path, exclude_pids: set[int] = frozenset(),
            exclude_sessions: set[str] = frozenset()) -> list[LiveSession]:
    """Live records whose working directory is the repository or inside it, minus Jarvis's own runs."""
    return [s for s in sessions if _inside(s.cwd, repo) and s.pid not in exclude_pids
            and s.session_id not in exclude_sessions]
