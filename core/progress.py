"""Where a project stands (owner requirement 2026-10-23: "Jarvis keeps falling behind").

The owner develops in their own Claude Code sessions and commits every step. Their commit IS the progress: a
roadmap task with an owner commit bound to it (core/watch.py, owner_commits) is done. Jarvis's own committed runs
and formal acceptances count too; verification is extra information ("Jarvis doğruladı"), never a gate. The
owner-approved registry (projects/<id>/config.json: current_task, last_accepted_commit) is the floor; it is never
rewritten.

  state()       the last done task and its commit, the task in progress now (the owner's session's task when it
                is ahead of the commits, else the next roadmap task), whether work is in progress, unbound commits
  task_start()  the commit a task starts from: the newest commit that does not belong to that task. Evidence and
                review of a task cover task_start..working tree (its committed and uncommitted parts together),
                and an unrelated fix committed before the task started stays out of it.

Read-only: git_ro and Jarvis's own records.
"""
from __future__ import annotations
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .evidence import git_ro

MAX_WALK = 300
RECENT = timedelta(hours=12)     # a session that talked this recently still describes the current step


@dataclass
class ProgressState:
    project: str
    ids: list[str]
    last_done: Optional[str] = None
    last_done_commit: Optional[str] = None
    last_done_basis: Optional[str] = None      # registry | jarvis | accepted | owner
    current: Optional[str] = None
    current_basis: Optional[str] = None        # session | next
    current_evidence: Optional[str] = None     # prompt | report | summary (when the session names the task)
    in_progress: bool = False                  # uncommitted work, or a session working on `current`
    session: Optional[str] = None              # profile:session the current task comes from
    done: dict = field(default_factory=dict)   # task -> {"commit", "basis", "verified"}
    unbound: list = field(default_factory=list)   # owner commits bound to no task (yet): {"sha", "subject"}

    @property
    def prefix(self) -> list[str]:
        """The done tasks up to the last done one, in roadmap order (out-of-order commits excluded)."""
        return [t for t in self.ids[:self.ids.index(self.last_done) + 1] if t in self.done] if self.last_done else []

    def verified(self, task: str) -> bool:
        return bool(self.done.get(task, {}).get("verified"))

    def line(self) -> str:
        """One plain Turkish line for status messages."""
        if not self.ids:
            return "Projede yol haritası yok; ilerleme görev bazında izlenmiyor."
        d = self.done.get(self.last_done or "", {})
        who = {"owner": "senin commit'in", "jarvis": "Jarvis'in commit'i", "accepted": "resmî kabul",
               "registry": "proje kaydı"}.get(self.last_done_basis or "", "")
        done = (f"Son biten adım: {self.last_done}" + (f" ({who}" + (f" {self.last_done_commit[:7]}"
                                                                     if self.last_done_commit else "")
                                                       + (", Jarvis doğruladı" if d.get("verified") and
                                                          self.last_done_basis == "owner" else "") + ")"
                                                       if who else "")) if self.last_done else "Biten adım yok"
        now = (f"şu an: {self.current}" + (" (sürüyor)" if self.in_progress else " (sıradaki)")) if self.current \
            else "sıradaki görev: yol haritasında başka görev yok"
        return f"{done} · {now}"


def _roadmap(cfg) -> list[str]:
    from .planning import roadmap_ids
    return roadmap_ids(cfg)


def owner_rows(conn: sqlite3.Connection, project: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM owner_commits WHERE project = ? AND state = 'LIVE' ORDER BY committed_at",
                        (project,)).fetchall()


def done_tasks(conn: sqlite3.Connection, cfg, ids: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}

    def add(task, commit, basis, verified):
        if task not in ids:
            return
        cur = out.setdefault(task, {"commit": None, "basis": basis, "verified": False})
        cur["verified"] = cur["verified"] or verified
        if commit:                                    # sources are read oldest first: the newest commit ends it
            cur["commit"], cur["basis"] = commit, basis
    if cfg.current_task in ids:                       # the approved registry is the floor
        cur = ids.index(cfg.current_task)
        for i, t in enumerate(ids[:cur]):
            add(t, cfg.last_accepted_commit if i == cur - 1 else None, "registry", True)
    for r in conn.execute("SELECT task_id, commit_sha, kind FROM task_runs WHERE project = ? AND status = 'COMMITTED' "
                          "AND commit_sha IS NOT NULL ORDER BY updated_at", (cfg.id,)):
        add(r["task_id"], r["commit_sha"], "accepted" if r["kind"] == "verify" else "jarvis", True)
    for r in conn.execute("SELECT task_id, commit_sha FROM task_acceptances WHERE project = ?", (cfg.id,)):
        add(r["task_id"], r["commit_sha"], "accepted", True)
    for r in owner_rows(conn, cfg.id):
        if r["task_id"]:
            add(r["task_id"], r["sha"], "owner", False)
    return out


def last_in_order(ids: list[str], done: dict) -> Optional[str]:
    """The last done task in roadmap order. Jarvis's own records (the registry, its commits, formal acceptances) are
    authoritative up to the furthest task they name; from there the owner's commits extend it only without a gap:
    a task committed out of order (a later one before an earlier one) does not skip the earlier one."""
    ids_done = [t for t in ids if t in done]
    floor = max((ids.index(t) for t in ids_done if done[t]["basis"] != "owner"), default=-1)
    last = ids[floor] if floor >= 0 else None
    for t in ids[floor + 1:]:
        if t not in done:
            break
        last = t
    return last


def session_task(s, ids: list[str], done) -> tuple[Optional[str], Optional[str]]:
    """(task, evidence kind) the owner's session works on now: core/watch.task_at with the tasks done so far."""
    from .watch import task_at
    return task_at(s, None, {t: i for i, t in enumerate(ids)}, set(done))


def _current_session(s, last_done_at) -> bool:
    """A session names today's step if it is working, talked recently, or was still talking after the last done task
    was committed; an old session that went quiet before that cannot know what comes next."""
    from .watch import _ts
    if s.state == "ACTIVE" or last_done_at is None:
        return True
    last = _ts(s.last_conv_at or s.last_at)
    return last is not None and (last > last_done_at or datetime.now(timezone.utc) - last <= RECENT)


def commit_time(repo: Path, sha: Optional[str]):
    from .watch import _ts
    return _ts(git_ro(repo, "log", "-1", "--format=%cI", sha, check=False).strip()) if sha else None


def state(conn: sqlite3.Connection, cfg, obs=None, session_dirs=None) -> ProgressState:
    """Where the project stands. `obs` (manual_work.Observation) adds the owner's session and uncommitted work;
    `session_dirs` first binds commits made since the last look (core/watch.sync_commits)."""
    from .watch import sync_commits
    sync_commits(conn, cfg, obs.sessions if obs is not None else None, session_dirs)
    ids = _roadmap(cfg)
    p = ProgressState(cfg.id, ids)
    p.unbound = [{"sha": r["sha"], "subject": r["subject"]} for r in owner_rows(conn, cfg.id)
                 if not r["task_id"] and r["basis"] != "none"]
    if not ids:
        p.in_progress = bool(obs is not None and (obs.work or obs.active))
        return p
    done = done_tasks(conn, cfg, ids)
    p.done = done
    p.last_done = last_in_order(ids, done)
    if p.last_done:
        p.last_done_commit, p.last_done_basis = done[p.last_done]["commit"], done[p.last_done]["basis"]
    s = (obs.active or obs.sessions or [None])[0] if obs is not None else None
    stask = None
    work = bool(obs is not None and obs.work)
    if s is not None and _current_session(s, commit_time(Path(cfg.repo_path), p.last_done_commit)):
        stask, p.current_evidence = session_task(s, ids, done)
        last = p.last_done
        if stask is None and work and last and done[last]["basis"] == "owner" and set(s.edited) & set(obs.work):
            # the owner committed part of a task and the session is still at it ("wip" commit, then more
            # uncommitted work in the files it edits): that task is in progress, not done
            again, ev = session_task(s, ids, {k: v for k, v in done.items() if k != last})
            if again == last:
                stask, p.current_evidence = again, ev
                done.pop(last)
                p.last_done = last_in_order(ids, done)
                p.last_done_commit, p.last_done_basis = (done[p.last_done]["commit"], done[p.last_done]["basis"])                     if p.last_done else (None, None)
    nxt_i = ids.index(p.last_done) + 1 if p.last_done else 0
    if stask is not None and ids.index(stask) >= nxt_i:
        p.current, p.current_basis, p.session = stask, "session", s.label
        p.in_progress = work or (s is not None and s.state == "ACTIVE")
    elif nxt_i < len(ids):
        p.current, p.current_basis = ids[nxt_i], "next"
        p.in_progress = work
    return p


def task_start(conn: sqlite3.Connection, cfg, task: str, head: Optional[str] = None) -> Optional[str]:
    """The newest commit (first-parent from HEAD) that does not belong to `task` or a later roadmap task: the
    task's work is everything after it. None when nothing can be said (empty history)."""
    repo = Path(cfg.repo_path)
    ids = _roadmap(cfg)
    later = set(ids[ids.index(task):]) if task in ids else {task}
    bound = {r["sha"]: r["task_id"] for r in owner_rows(conn, cfg.id)}
    for r in conn.execute("SELECT task_id, commit_sha FROM task_runs WHERE project = ? AND status = 'COMMITTED' AND "
                          "commit_sha IS NOT NULL", (cfg.id,)):
        bound.setdefault(r["commit_sha"], r["task_id"])
    walk = git_ro(repo, "rev-list", "--first-parent", f"--max-count={MAX_WALK}", head or "HEAD",
                  check=False).split()
    for sha in walk:
        if bound.get(sha) not in later:
            return sha
    return walk[-1] if walk else None

