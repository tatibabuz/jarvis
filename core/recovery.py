"""Phase C1: interrupted-run recovery and reconciliation.

Runs at startup of every Jarvis command that can act (and explicitly via `jarvis.py recover`).
It is idempotent and never re-runs anything: an interrupted run is recorded, made safe and handed
to a human, never resumed automatically.

What it reconciles:
1. `claude_runs` left STARTING/RUNNING. If the Jarvis process that owned the run is still alive
   (PID + creation time, core/procs.py), the run is active and left alone. Otherwise:
   - a still-running Claude child is killed with its process tree, because nobody would collect
     or review its work and a second writer must never run unsupervised;
   - if the run's `result.json` exists (it finished but the crash came before the DB update), its
     outcome is recorded from that evidence; otherwise the run becomes INTERRUPTED.
   A legacy row without an owner PID whose child is still alive is never killed: it cannot be
   attributed, so it is only reported.
2. `task_runs` left RUNNING whose runner process is gone become INTERRUPTED (terminal; a task run
   is never started twice). Jarvis re-collects workspace facts read-only against the recorded
   baseline (HEAD, commits, changed files, protected-file hashes, scope) and saves the diff.
   Ownership moves to:
   - BLOCKED on a safety problem (protected file changed, HEAD moved);
   - HUMAN_ACTIVE if the run never got past authorization;
   - PAUSED_RATE_LIMIT with a scheduled automatic continuation (owner requirement 2026-10-21: an approved task
     survives a crash or reboot) when the C3 rules allow it under the ORIGINAL authorization
     (limit_wait.schedule_interrupted): Jarvis still owned it, it traces to a used owner approval, it is the
     chain's first interruption, the bounds hold. It continues 5 minutes later as a C3 retry: a fresh session
     from a verified continuation package (the workspace must still match), never the old prompt re-sent;
     a returning owner, handback or any workspace edit cancels it;
   - WAITING_APPROVAL otherwise (continuation only with a new approval).
   The workspace lock held by the dead run is released (audited). A RECONCILED checkpoint, an
   audit event and an owner notification record everything needed for an approved continuation
   (Phase C2).
3. Orphaned Reviewer snapshots and status-review directories in SANDBOX_DIR are unlocked and
   removed, after a minimum age and only when no active run uses them.
4. Approvals past their expiry are marked EXPIRED.
"""
from __future__ import annotations
import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import sandbox
from . import workspace_lock as wl
from .audit import log_event
from .claude_cli import kill_tree
from .config import SANDBOX_DIR, STATE_DIR
from .db import transaction
from .evidence import WorkspaceBaseline, collect, git_ro
from .ownership import OwnershipState as O, can_transition
from .procs import child_alive, owner_alive
from .redact import redact
from .state import ProjectState, set_ownership
from .task_contract import load_contract
from .telegram import TelegramNotifier

RECOVERY_DIR = STATE_DIR / "recovery"
REVIEWS_DIR = STATE_DIR / "reviews"
CLAUDE_IMAGES = ("claude", "node")
SANDBOX_MIN_AGE_S = 900
ADVICE_TR = {
    "BLOCKED": "Güvenlik: çalışma alanı onaylı bazdan farklı veya korumalı dosya değişmiş; sen incelemelisin.",
    "HUMAN_ACTIVE": "Hiçbir değişiklik yapılmamıştı; istersen görevi yeniden öner.",
    "WAITING_APPROVAL": "Değişiklikler korunuyor. Devam ancak yeni bir onayla; otomatik devam yok.",
    "PAUSED_RATE_LIMIT": "Değişiklikler korunuyor. Görev ilk onayının kapsamında, doğrulanmış durumdan ve yeni bir "
                         "oturumda kendiliğinden devam edecek; yeni bir yetki verilmedi. Durdurmak için /devral.",
}


@dataclass
class RecoveryReport:
    claude_runs: list[dict[str, Any]] = field(default_factory=list)
    task_runs: list[dict[str, Any]] = field(default_factory=list)
    active: list[str] = field(default_factory=list)
    sandbox_cleaned: list[str] = field(default_factory=list)
    approvals_expired: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.claude_runs or self.task_runs or self.sandbox_cleaned or self.approvals_expired)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- claude runs

def _reconcile_claude_runs(conn: sqlite3.Connection, rep: RecoveryReport, killer: Callable[[int], None],
                           child_images: tuple[str, ...]) -> None:
    for r in conn.execute("SELECT * FROM claude_runs WHERE status IN ('STARTING', 'RUNNING')").fetchall():
        if r["owner_pid"] is not None and owner_alive(r["owner_pid"], r["started_at"]):
            rep.active.append(f"claude run {r['run_id']} ({r['role']}, owner pid {r['owner_pid']} alive)")
            continue
        child = child_alive(r["pid"], r["started_at"], child_images)
        if r["owner_pid"] is None and child:
            rep.active.append(f"claude run {r['run_id']}: owner unknown, child pid {child.pid} alive; not touched")
            continue
        if child:
            killer(child.pid)
        status, failure, recoverable = "INTERRUPTED", "INTERRUPTED", 1
        detail = "orchestrator stopped during the run" + ("; orphaned Claude process tree killed" if child else "")
        result_file = Path(r["evidence_dir"]) / "result.json"
        if result_file.is_file():
            try:
                res = json.loads(result_file.read_text(encoding="utf-8"))
                status = "SUCCEEDED" if res.get("ok") else "FAILED"
                failure, recoverable = res.get("failure"), int(bool(res.get("recoverable")))
                detail = f"recorded from evidence after the orchestrator stopped; {res.get('detail', '')}"
            except (OSError, ValueError):
                detail += "; result.json unreadable"
        with transaction(conn):
            cur = conn.execute(
                "UPDATE claude_runs SET status = ?, failure_class = ?, recoverable = ?, detail = ?, finished_at = ? "
                "WHERE run_id = ? AND status IN ('STARTING', 'RUNNING')",
                (status, failure, recoverable, redact(detail), _now(), r["run_id"]))
            if cur.rowcount:
                entry = {"run_id": r["run_id"], "role": r["role"], "profile": r["profile"], "cwd": r["cwd"],
                         "session_id": r["session_id"], "status": status, "killed_child_pid": child.pid if child else None,
                         "detail": detail}
                log_event(conn, "claude_run_reconciled", r["project"], entry)
                rep.claude_runs.append(entry)


# ---------------------------------------------------------------- task runs

def _checkpoints(conn: sqlite3.Connection, task_run_id: str) -> list[dict[str, Any]]:
    return [{"stage": r["stage"], "ts": r["ts"], "data": json.loads(r["data"])} for r in conn.execute(
        "SELECT stage, ts, data FROM task_checkpoints WHERE task_run_id = ? ORDER BY id", (task_run_id,))]


def _runner_alive(conn: sqlite3.Connection, r: sqlite3.Row) -> bool:
    if r["runner_pid"] is not None:
        return owner_alive(r["runner_pid"], r["runner_started_at"])
    lock = wl.current(conn, Path(r["workspace"]))  # legacy row: the lock records the runner's PID
    return bool(lock and lock.holder == f"jarvis:{r['task_run_id']}" and owner_alive(lock.pid, lock.acquired_at))


def _workspace_facts(r: sqlite3.Row, contract, cps: list[dict], out_dir: Path) -> dict[str, Any]:
    ws = Path(r["workspace"])
    base_cp = next((c for c in reversed(cps) if c["stage"] == "BASELINE"), None)
    facts: dict[str, Any] = {"workspace": str(ws), "baseline_commit": contract.baseline_commit,
                             "writer_started": base_cp is not None}
    if not ws.is_dir():
        facts["workspace_missing"] = True
        return facts
    head = git_ro(ws, "rev-parse", "HEAD").strip()
    facts["head"] = head
    facts["head_matches_baseline"] = head == contract.baseline_commit
    if base_cp:
        ev = collect(ws, contract, WorkspaceBaseline.from_dict(base_cp["data"]), run_tests=False)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "diff.patch").write_text(ev.diff, encoding="utf-8")
        facts.update({"changed_files": ev.changed_files, "out_of_scope": ev.out_of_scope,
                      "protected_changed": ev.protected_changed, "commits_since_baseline": ev.commits_since_baseline,
                      "diff_file": str(out_dir / "diff.patch"), "diff_truncated": ev.diff_truncated})
    else:  # never reached the baseline checkpoint: the workspace must still be the approved baseline
        dirty = git_ro(ws, "status", "--porcelain", "--untracked-files=no").strip()
        facts.update({"changed_files": [], "tracked_changes": bool(dirty), "protected_changed": [],
                      "commits_since_baseline": [c for c in git_ro(ws, "rev-list", f"{contract.baseline_commit}..HEAD")
                                                 .split() if c]})
    return facts


def _move_ownership(conn: sqlite3.Connection, project: str, target: O, reason: str) -> tuple[str, str]:
    current = ProjectState.load(conn, project).ownership
    if current == O.RETURN_REQUESTED:  # the human asked for control back (C4): hand it back, never continue
        set_ownership(conn, project, O.HANDOFF_READY, reason)
        return current.value, O.HANDOFF_READY.value
    if current not in (O.JARVIS_AUTHORIZED, O.JARVIS_RUNNING):
        return current.value, current.value  # a human already took over; leave it
    if not can_transition(current, target):
        target = O.HUMAN_ACTIVE if can_transition(current, O.HUMAN_ACTIVE) else O.BLOCKED
    set_ownership(conn, project, target, reason)
    return current.value, target.value


def _reconcile_task_runs(conn: sqlite3.Connection, rep: RecoveryReport, recovery_dir: Path,
                         notifier: Optional[TelegramNotifier]) -> None:
    from .task_flow import checkpoint  # local import: task_flow imports the reviewer stack
    for r in conn.execute("SELECT * FROM task_runs WHERE status = 'RUNNING'").fetchall():
        tid = r["task_run_id"]
        if _runner_alive(conn, r):
            rep.active.append(f"task run {tid} (runner alive)")
            continue
        if r["kind"] == "verify":
            # a verification changes nothing and never owns the project: it is closed, its isolated snapshot removed
            from .verification import remove_snapshot
            cps = _checkpoints(conn, tid)
            snap = next((c["data"].get("snapshot") for c in cps if c["stage"] == "BASELINE"), None)
            advice = "Verification interrupted by a restart; nothing was changed. Ask for the check again."
            with transaction(conn):
                cur = conn.execute("UPDATE task_runs SET status = 'INTERRUPTED', detail = ?, updated_at = ? "
                                   "WHERE task_run_id = ? AND status = 'RUNNING'", (advice, _now(), tid))
            if not cur.rowcount:
                continue
            if snap:
                remove_snapshot(Path(snap))
            summary = {"task_run_id": tid, "task_key": f"{r['project']}:{r['task_id']}", "kind": "verify",
                       "recommendation": advice, "rerun": "never automatic"}
            checkpoint(conn, tid, "RECONCILED", summary)
            with transaction(conn):
                log_event(conn, "task_reconciled", r["project"], summary)
            rep.task_runs.append(summary)
            continue
        contract = load_contract(conn, r["contract_sha256"])
        cps = _checkpoints(conn, tid)
        facts = _workspace_facts(r, contract, cps, recovery_dir / tid)
        safety = bool(facts.get("protected_changed") or facts.get("commits_since_baseline")
                      or facts.get("head_matches_baseline") is False or facts.get("tracked_changes"))
        if facts.get("workspace_missing") or safety:
            target, advice = O.BLOCKED, ("SAFETY: the workspace no longer matches the approved baseline or a protected "
                                         "file changed. The owner must inspect it; nothing will continue automatically.")
        elif not facts["writer_started"]:
            target, advice = O.HUMAN_ACTIVE, ("Interrupted before any change. Nothing was modified; propose the task "
                                              "again if it is still wanted.")
        else:
            target, advice = O.WAITING_APPROVAL, (
                "Interrupted after work started. The changes are preserved in the workspace (diff saved). Continue only "
                "through a new, approved continuation, or inspect/discard them yourself.")
            from .limit_wait import interrupted_resume_refusal
            why = "Jarvis did not own the task any more" if ProjectState.load(conn, r["project"]).ownership != \
                O.JARVIS_RUNNING else interrupted_resume_refusal(conn, r)
            if why:
                advice += f" Not continued automatically: {why}."
            else:
                target = O.PAUSED_RATE_LIMIT
                advice = ("Interrupted after work started; the changes are preserved (diff saved). It continues by "
                          "itself under its original authorization from a verified continuation package, unless the "
                          "owner returns or takes control back.")
        claude = [c for c in rep.claude_runs if os.path.normcase(c["cwd"]) == os.path.normcase(r["workspace"])]
        summary = {"task_run_id": tid, "task_key": f"{r['project']}:{r['task_id']}",
                   "last_stage": cps[-1]["stage"] if cps else r["stage"], "attempt": r["attempt"],
                   "writer_profile": r["writer_profile"], "reviewer_profile": r["reviewer_profile"],
                   "last_writer_session": r["last_writer_session"], "last_review_id": r["last_review_id"],
                   "last_decision": r["last_decision"], "interrupted_claude_runs": [c["run_id"] for c in claude],
                   "facts": facts, "recommendation": advice, "rerun": "never automatic"}
        with transaction(conn):
            cur = conn.execute("UPDATE task_runs SET status = 'INTERRUPTED', detail = ?, updated_at = ? "
                               "WHERE task_run_id = ? AND status = 'RUNNING'", (redact(advice), _now(), tid))
        if not cur.rowcount:
            continue  # reconciled concurrently
        lock = wl.current(conn, Path(r["workspace"]))
        if lock and lock.holder == f"jarvis:{tid}" and not owner_alive(lock.pid, lock.acquired_at):
            wl.force_release(conn, Path(r["workspace"]), "jarvis:recovery", f"holder of task run {tid} is gone")
            summary["lock_released"] = True
        summary["ownership"] = _move_ownership(conn, r["project"], target, f"task run {tid} interrupted; reconciled")
        if summary["ownership"][1] == O.PAUSED_RATE_LIMIT.value:
            from .limit_wait import schedule_interrupted
            summary["resume_at"] = schedule_interrupted(conn, conn.execute(
                "SELECT * FROM task_runs WHERE task_run_id = ?", (tid,)).fetchone())
            summary["rerun"] = "automatic continuation (C3 retry)" if summary["resume_at"] else "never automatic"
            if summary["resume_at"] is None:   # refused between the check and now: the owner takes it back
                summary["ownership"] = (summary["ownership"][0], set_ownership(
                    conn, r["project"], O.HUMAN_ACTIVE, f"task run {tid} interrupted").ownership.value)
        checkpoint(conn, tid, "RECONCILED", summary)
        with transaction(conn):
            log_event(conn, "task_reconciled", r["project"], summary)
        rep.task_runs.append(summary)
        if notifier:
            notifier.send(conn, f"reconciled:{tid}", "Jarvis · kesintiye uğrayan görev", [
                f"Proje: {r['project']} · Görev: {r['task_id']} · Çalıştırma: {tid}",
                f"Son adım: {summary['last_stage']} · deneme: {r['attempt']}",
                f"Değişen dosyalar: {', '.join(facts.get('changed_files') or []) or '-'}",
                f"Sahiplik: {summary['ownership'][1]}",
                *([f"Otomatik devam: {summary['resume_at'][:16].replace('T', ' ')} UTC"] if summary.get("resume_at")
                  else []),
                ADVICE_TR.get(summary["ownership"][1], advice)])


# ---------------------------------------------------------------- sandbox and approvals

def _clean_sandbox(conn: sqlite3.Connection, rep: RecoveryReport, sandbox_root: Path, reviews_dir: Path,
                   min_age_s: int) -> None:
    active = {os.path.normcase(str(Path(r["cwd"]))) for r in
              conn.execute("SELECT cwd FROM claude_runs WHERE status IN ('STARTING', 'RUNNING')")}
    now = time.time()
    for d in sorted((sandbox_root / "reviews").glob("*")) if (sandbox_root / "reviews").is_dir() else []:
        inp = d / "input"
        if os.path.normcase(str(inp)) in active or now - d.stat().st_mtime < min_age_s:
            continue
        if inp.exists():
            sandbox.unlock(inp)
            shutil.rmtree(inp / "repo", ignore_errors=True)
            target = reviews_dir / d.name
            if target.is_dir() and not (target / "input").exists():
                shutil.move(str(inp), str(target / "input"))
        sandbox.remove_tree(d)
        rep.sandbox_cleaned.append(str(d))
    for d in sorted((sandbox_root / "status").glob("*")) if (sandbox_root / "status").is_dir() else []:
        if os.path.normcase(str(d)) in active or now - d.stat().st_mtime < min_age_s:
            continue
        shutil.rmtree(d, ignore_errors=True)
        rep.sandbox_cleaned.append(str(d))
    if rep.sandbox_cleaned:
        with transaction(conn):
            log_event(conn, "sandbox_cleaned", "jarvis", {"paths": rep.sandbox_cleaned})


def _expire_approvals(conn: sqlite3.Connection, rep: RecoveryReport) -> None:
    now = datetime.now(timezone.utc)
    with transaction(conn):
        for r in conn.execute("SELECT approval_id, project, expires_at FROM approvals "
                              "WHERE status IN ('PENDING', 'APPROVED')").fetchall():
            if datetime.fromisoformat(r["expires_at"]) <= now:
                conn.execute("UPDATE approvals SET status = 'EXPIRED' WHERE approval_id = ? "
                             "AND status IN ('PENDING', 'APPROVED')", (r["approval_id"],))
                log_event(conn, "approval_expired", r["project"], {"approval_id": r["approval_id"]})
                rep.approvals_expired += 1


# ---------------------------------------------------------------- entry point

def reconcile(conn: sqlite3.Connection, *, notifier: Optional[TelegramNotifier] = None,
              sandbox_root: Path = SANDBOX_DIR, reviews_dir: Path = REVIEWS_DIR, recovery_dir: Path = RECOVERY_DIR,
              killer: Callable[[int], None] = kill_tree, child_images: tuple[str, ...] = CLAUDE_IMAGES,
              sandbox_min_age_s: int = SANDBOX_MIN_AGE_S) -> RecoveryReport:
    rep = RecoveryReport()
    _reconcile_claude_runs(conn, rep, killer, child_images)
    _reconcile_task_runs(conn, rep, recovery_dir, notifier)
    _clean_sandbox(conn, rep, sandbox_root, reviews_dir, sandbox_min_age_s)
    _expire_approvals(conn, rep)
    if rep.changed:
        with transaction(conn):
            log_event(conn, "recovery_run", "jarvis", {
                "claude_runs": len(rep.claude_runs), "task_runs": len(rep.task_runs),
                "sandbox_cleaned": len(rep.sandbox_cleaned), "approvals_expired": rep.approvals_expired,
                "active": rep.active})
    return rep
