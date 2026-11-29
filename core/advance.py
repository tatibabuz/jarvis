"""Phase C6: authorized multi-task advancement and cross-project scheduling (G2).

Task range ("plan"): the owner authorizes an explicit, ordered list of task contracts for ONE project
with a single high-risk approval `authorize_task_range`. The approval binds every contract (its
baseline left to Jarvis, see below), the allowed Writer/Reviewer profiles in preference order, the
workspace and starting commit, and whether Jarvis may commit accepted tasks itself. Nothing outside
the list is authorized; a task needing a human decision (blocked_pending_human) halts the range.

Advancement (brief §6: IMPLEMENT .. REVIEW -> COMMIT -> VERIFY_COMMIT -> WAIT_OR_NEXT_TASK):
  task k runs from the verified commit of task k-1 (the range's start commit for k = 0) and must
  reach ACCEPTED; it is then committed and verified (core/commit_flow.py) — by Jarvis if the range
  allows commits, otherwise the range waits for the owner's own `commit_task` approval. Only after a
  VERIFIED commit does task k+1 start. Any other outcome halts the range (C3 waits continue first).
  The human taking control back (handback-ack, `return`, a detected return) halts it; it never
  resumes by itself, a new range needs a new approval.

Scheduling (G2): `schedule()` runs inside `tick`. Non-Claude steps (commit, verify, completion) run
for every active range; at most ONE Claude task is started per pass, choosing the range that waited
longest whose project is free (no lock, no live run, Jarvis still owns it) and for which an allowed
Writer and Reviewer profile is available per the structured signals Claude Code reported
(profile_status). Quota is never estimated: a limited profile is skipped until its reported reset,
and the next allowed profile is used instead (a new task always starts a fresh session).
"""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import approvals
from . import commit_flow as cf
from .audit import log_event
from .claude_cli import ClaudeProfile, profile_availability
from .db import transaction
from .evidence import git_ro
from .ownership import OwnershipState as O
from .state import ProjectState, set_ownership
from .task_contract import TaskContract, store_contract
from .telegram import TelegramNotifier

PLAN_OPERATION = "authorize_task_range"
PLAN_STATUS = "PLAN_READY"
PLACEHOLDER_BASE = "0" * 40            # contracts in a range get their real baseline when they start
MAX_TASKS = 20


class PlanError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def plan_row(conn: sqlite3.Connection, plan_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM task_plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if row is None:
        raise PlanError(f"unknown task range {plan_id}")
    return row


def _contracts(data: dict) -> list[TaskContract]:
    return [TaskContract.model_validate({**c, "baseline_commit": PLACEHOLDER_BASE}) for c in data["tasks"]]


def propose(conn: sqlite3.Connection, spec: dict, notifier: Optional[TelegramNotifier] = None,
            projects_dir: Optional[Path] = None, ttl_s: int = 3600) -> tuple[str, str, str]:
    """spec: {project, workspace, tasks: [contract...], writers: [...], reviewers: [...], commit: bool}."""
    from .task_flow import registered_workspace_problems
    project, ws = spec["project"], Path(spec["workspace"]).resolve()
    tasks = spec.get("tasks") or []
    if not 1 <= len(tasks) <= MAX_TASKS:
        raise PlanError(f"a task range lists 1..{MAX_TASKS} tasks")
    contracts = _contracts(spec)
    if any(c.project_id != project for c in contracts):
        raise PlanError("every task contract must belong to the range's project")
    if len({c.task_id for c in contracts}) != len(contracts):
        raise PlanError("duplicate task ids in the range")
    writers, reviewers = list(spec.get("writers") or []), list(spec.get("reviewers") or [])
    if not writers or not reviewers:
        raise PlanError("name at least one Writer and one Reviewer profile")
    _, problems = registered_workspace_problems(conn, project, ws, projects_dir)
    if problems:
        raise PlanError("registered project gate: " + "; ".join(problems))
    owner = ProjectState.load(conn, project).ownership
    if owner != O.HUMAN_ACTIVE:
        raise PlanError(f"project ownership is {owner.value}; the owner must hold it to delegate a range")
    if conn.execute("SELECT 1 FROM task_plans WHERE project = ? AND status IN ('PENDING','ACTIVE','WAITING_COMMIT')",
                    (project,)).fetchone():
        raise PlanError("the project already has an open task range")
    start = git_ro(ws, "rev-parse", "HEAD").strip()
    if git_ro(ws, "status", "--porcelain", "--untracked-files=no").strip():
        raise PlanError("the workspace has uncommitted tracked changes")
    data = {"project": project, "workspace": str(ws), "start_commit": start, "writers": writers,
            "reviewers": reviewers, "commit": bool(spec.get("commit")),
            "tasks": [c.model_dump(exclude={"baseline_commit"}) for c in contracts],
            "task_shas": [c.sha256() for c in contracts]}
    sha = hashlib.sha256(_canonical(data).encode()).hexdigest()
    plan_id = uuid.uuid4().hex[:12]
    aid, nonce = approvals.create(
        conn, project, PLAN_OPERATION, f"plan:{plan_id}:{sha}",
        reason_tr=f"{project}: {len(contracts)} görevlik aralığı sırayla Jarvis'e devret",
        consequences_tr=("Jarvis yalnız listedeki görevleri sırayla yapar; her görev Reviewer PASS ve doğrulanmış commit "
                         + ("(Jarvis yapar) " if data["commit"] else "(ayrı commit onayınla) ") +
                         "olmadan bir sonrakine geçmez. Push/deploy yok; döndüğünde ya da bir görev takılınca durur."),
        risk="high", ttl_s=ttl_s)
    now = _now()
    with transaction(conn):
        conn.execute("INSERT INTO task_plans(plan_id, project, status, approval_id, plan_sha256, data, next_index, "
                     "chain_head, created_at, updated_at) VALUES (?, ?, 'PENDING', ?, ?, ?, 0, ?, ?, ?)",
                     (plan_id, project, aid, sha, _canonical(data), start, now, now))
        log_event(conn, "plan_proposed", project, {"plan_id": plan_id, "plan_sha256": sha, "tasks": [c.task_id for c in contracts],
                                                   "commit": data["commit"], "approval_id": aid})
    set_ownership(conn, project, O.HANDOFF_OFFERED, f"task range {plan_id} offered")
    if notifier:
        notifier.send_approval(conn, aid, nonce, "Jarvis · görev aralığı (YÜKSEK RİSK)", [
            *[f"{i + 1}. {c.task_id} — {c.title}" for i, c in enumerate(contracts)],
            f"Writer: {' > '.join(writers)} · Reviewer: {' > '.join(reviewers)}",
            f"Commit: {'Jarvis doğrulayarak yapar' if data['commit'] else 'her görev için ayrı onay'}",
            f"Başlangıç: {start[:12]} · Aralık: {plan_id}", "Onay tek kullanımlıktır."])
    return plan_id, aid, nonce


def apply_approved(conn: sqlite3.Connection, notifier: Optional[TelegramNotifier] = None) -> list[str]:
    out = []
    for a in conn.execute("SELECT * FROM approvals WHERE status = 'APPROVED' AND operation = ?",
                          (PLAN_OPERATION,)).fetchall():
        plan_id = a["scope"].split(":")[1]
        try:
            p = plan_row(conn, plan_id)
            if p["status"] != "PENDING" or a["scope"] != f"plan:{plan_id}:{p['plan_sha256']}":
                raise PlanError("no matching pending task range")
            approvals.consume(conn, a["approval_id"], PLAN_OPERATION, a["scope"])
            _set(conn, plan_id, status="ACTIVE", detail="approved")
            with transaction(conn):
                log_event(conn, "plan_activated", p["project"], {"plan_id": plan_id, "approval_id": a["approval_id"]})
            out.append(f"aralık {plan_id}: etkin")
        except (PlanError, approvals.ApprovalError) as e:
            with transaction(conn):
                conn.execute("UPDATE approvals SET status = 'FAILED' WHERE approval_id = ? AND status = 'APPROVED'",
                             (a["approval_id"],))
            out.append(f"aralık {plan_id}: {e}")
    # a rejected or expired range approval returns the project to the owner
    for p in conn.execute("SELECT p.* FROM task_plans p JOIN approvals a ON a.approval_id = p.approval_id "
                          "WHERE p.status = 'PENDING' AND a.status IN ('REJECTED', 'EXPIRED')").fetchall():
        _set(conn, p["plan_id"], status="REJECTED", detail="approval rejected or expired")
        if ProjectState.load(conn, p["project"]).ownership == O.HANDOFF_OFFERED:
            set_ownership(conn, p["project"], O.HUMAN_ACTIVE, f"task range {p['plan_id']} not approved")
    return out


def _set(conn: sqlite3.Connection, plan_id: str, **fields) -> None:
    fields["updated_at"] = _now()
    with transaction(conn):
        conn.execute(f"UPDATE task_plans SET {', '.join(f'{k} = ?' for k in fields)} WHERE plan_id = ?",
                     (*fields.values(), plan_id))


def halt(conn: sqlite3.Connection, plan_id: str, reason: str, notifier: Optional[TelegramNotifier] = None) -> None:
    p = plan_row(conn, plan_id)
    if p["status"] not in ("PENDING", "ACTIVE", "WAITING_COMMIT"):
        return
    _set(conn, plan_id, status="HALTED", detail=reason)
    with transaction(conn):
        log_event(conn, "plan_halted", p["project"], {"plan_id": plan_id, "reason": reason, "next_index": p["next_index"]})
    if notifier:
        notifier.send(conn, f"plan-halt:{plan_id}", "Jarvis · görev aralığı durdu", [
            f"Proje: {p['project']} · Aralık: {plan_id}", f"Görev {p['next_index'] + 1}: {reason}",
            "Jarvis kendiliğinden devam etmez; kalan görevler için yeni bir aralık onayı gerekir."])


def halt_project(conn: sqlite3.Connection, project: Optional[str], reason: str,
                 notifier: Optional[TelegramNotifier] = None) -> list[str]:
    q = "SELECT plan_id FROM task_plans WHERE status IN ('PENDING','ACTIVE','WAITING_COMMIT')"
    ids = [r[0] for r in conn.execute(q + (" AND project = ?" if project else ""), (project,) if project else ())]
    for pid in ids:
        halt(conn, pid, reason, notifier)
    return ids


# ---------------------------------------------------------------- stepping

def current_run(conn: sqlite3.Connection, plan_id: str, index: int) -> Optional[sqlite3.Row]:
    """Latest run of the range's task `index` (its C3 retries carry the same plan fields)."""
    return conn.execute("SELECT * FROM task_runs WHERE plan_id = ? AND plan_index = ? ORDER BY created_at DESC, "
                        "rowid DESC LIMIT 1", (plan_id, index)).fetchone()


def pick_profile(conn: sqlite3.Connection, names: list[str], profiles: dict[str, ClaudeProfile]) -> tuple[Optional[str], str]:
    """First allowed profile that is configured and not under a reported usage limit."""
    waits = []
    for n in names:
        if n not in profiles:
            waits.append(f"{n}: not configured")
            continue
        a = profile_availability(conn, n)
        if a.available:
            return n, ""
        waits.append(f"{n}: limited ({a.limit_type}) until {a.resets_at}")
    return None, "; ".join(waits)


@dataclass
class Startable:
    plan_id: str
    project: str
    index: int
    writer: str
    reviewer: str


def _check_owner_for_next(conn: sqlite3.Connection, p: sqlite3.Row) -> Optional[str]:
    owner = ProjectState.load(conn, p["project"]).ownership
    first = p["next_index"] == 0 and current_run(conn, p["plan_id"], 0) is None
    if first and owner == O.HANDOFF_OFFERED:
        return None
    if not first and owner == O.HANDOFF_READY:
        return None
    return f"ownership is {owner.value}: the owner holds the project"


def step(conn: sqlite3.Connection, plan_id: str, profiles: dict[str, ClaudeProfile],
         notifier: Optional[TelegramNotifier] = None, projects_dir: Optional[Path] = None,
         session_dirs: Optional[list] = None) -> Optional[Startable]:
    """Non-Claude progress for one range. Returns the next task if it may start now, else None."""
    p = plan_row(conn, plan_id)
    if p["status"] not in ("ACTIVE", "WAITING_COMMIT"):
        return None
    data = json.loads(p["data"])
    i = p["next_index"]
    if i >= len(data["tasks"]):
        _set(conn, plan_id, status="COMPLETED", detail="all tasks committed")
        with transaction(conn):
            log_event(conn, "plan_completed", p["project"], {"plan_id": plan_id, "chain_head": p["chain_head"]})
        if notifier:
            notifier.send(conn, f"plan-done:{plan_id}", "Jarvis · görev aralığı tamamlandı", [
                f"Proje: {p['project']} · {len(data['tasks'])} görev, son doğrulanmış commit {p['chain_head'][:12]}",
                "Push/deploy yapılmadı. Kontrol sende (handback-ack)."])
        return None
    run = current_run(conn, plan_id, i)
    if run is None:
        problem = _check_owner_for_next(conn, p)
        if problem:
            halt(conn, plan_id, problem, notifier)
            return None
        writer, why_w = pick_profile(conn, data["writers"], profiles)
        reviewer, why_r = pick_profile(conn, data["reviewers"], profiles)
        if writer is None or reviewer is None:
            note = f"waiting for a profile: {why_w or why_r}"
            if p["detail"] != note:
                _set(conn, plan_id, detail=note)
                with transaction(conn):
                    log_event(conn, "plan_waiting_profile", p["project"], {"plan_id": plan_id, "reason": note})
            return None
        return Startable(plan_id, p["project"], i, writer, reviewer)
    st = run["status"]
    if st in ("RUNNING", "RETRY_READY", PLAN_STATUS) or (st == "PAUSED_LIMIT" and run["resume_at"]):
        return None                                           # in progress or a C3 wait owns it
    if st == "ACCEPTED":
        if not data["commit"]:
            if p["status"] != "WAITING_COMMIT":
                _set(conn, plan_id, status="WAITING_COMMIT", detail=f"task {run['task_id']} accepted; waiting for "
                     f"the owner's commit approval (jarvis.py commit-propose {run['task_run_id']})")
            return None
        if ProjectState.load(conn, p["project"]).ownership != O.HANDOFF_READY:
            halt(conn, plan_id, "the owner took control back before the commit", notifier)
            return None
        try:
            cf.execute(conn, run["task_run_id"], plan_id=plan_id, notifier=notifier, projects_dir=projects_dir,
                       session_dirs=session_dirs)
        except Exception as e:  # noqa: BLE001 - any commit refusal stops the range, never retried blindly
            halt(conn, plan_id, f"commit refused: {e}", notifier)
        return None
    if st == "COMMITTED":
        _set(conn, plan_id, status="ACTIVE", next_index=i + 1, chain_head=run["commit_sha"],
             detail=f"task {run['task_id']} committed {run['commit_sha'][:12]}")
        return step(conn, plan_id, profiles, notifier, projects_dir, session_dirs)
    halt(conn, plan_id, f"task {run['task_id']} ended {st}: {run['detail'] or ''}"[:300], notifier)
    return None


def start(conn: sqlite3.Connection, s: Startable, profiles: dict[str, ClaudeProfile], settings,
          notifier: Optional[TelegramNotifier] = None, executor=None):
    """Materializes task `index` on the verified chain head and runs it (authorized by the range): in its own
    `jarvis.py task-run` process when `executor` is given (the `serve` loop), else in this process."""
    from .task_flow import run, start_detached
    p = plan_row(conn, s.plan_id)
    data = json.loads(p["data"])
    ws = Path(data["workspace"])
    head = git_ro(ws, "rev-parse", "HEAD").strip()
    if head != p["chain_head"] or git_ro(ws, "status", "--porcelain", "--untracked-files=no").strip():
        halt(conn, s.plan_id, f"workspace is not at the verified chain head {p['chain_head'][:12]}", notifier)
        return None
    contract = TaskContract.model_validate({**data["tasks"][s.index], "baseline_commit": head})
    if contract.model_copy(update={"baseline_commit": PLACEHOLDER_BASE}).sha256() != data["task_shas"][s.index]:
        halt(conn, s.plan_id, "task contract does not match the approved range", notifier)
        return None
    if contract.is_blocked:
        halt(conn, s.plan_id, f"task {contract.task_id} needs a human decision: {contract.blocked_pending_human}",
             notifier)
        return None
    sha = store_contract(conn, contract)
    tid = uuid.uuid4().hex[:16]
    now = _now()
    with transaction(conn):
        conn.execute("INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, stage, "
                     "writer_profile, reviewer_profile, kind, plan_id, plan_index, created_at, updated_at) VALUES "
                     "(?, ?, ?, ?, ?, ?, 'PROPOSED', ?, ?, 'plan', ?, ?, ?, ?)",
                     (tid, s.project, contract.task_id, sha, str(ws), PLAN_STATUS, s.writer, s.reviewer, s.plan_id,
                      s.index, now, now))
        log_event(conn, "plan_task_started", s.project, {"plan_id": s.plan_id, "index": s.index, "task_run_id": tid,
                                                         "writer": s.writer, "reviewer": s.reviewer, "baseline": head})
    _set(conn, s.plan_id, last_step_at=now, detail=f"task {contract.task_id} running ({tid})")
    if executor is not None:
        start_detached(conn, tid, executor)
        return None
    return run(conn, tid, profiles[s.writer], profiles[s.reviewer], settings, notifier)


def authorize_plan_run(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Inside task_flow.run(): a range task starts only while the range is ACTIVE at this index and
    Jarvis may take the project (first task: offered; later tasks: handed back after a verified commit)."""
    from .task_flow import TaskFlowError
    p = plan_row(conn, row["plan_id"])
    if p["status"] != "ACTIVE" or p["next_index"] != row["plan_index"]:
        raise TaskFlowError(f"task range {p['plan_id']} is {p['status']} at task {p['next_index']}")
    owner = ProjectState.load(conn, row["project"]).ownership
    if owner not in (O.HANDOFF_OFFERED, O.HANDOFF_READY):
        raise TaskFlowError(f"project ownership is {owner.value}; the range cannot take it")


def schedule(conn: sqlite3.Connection, profiles: dict[str, ClaudeProfile], settings,
             notifier: Optional[TelegramNotifier] = None, executor=None) -> list[dict]:
    """One pass over every active range of every project (G2). At most one Claude task starts."""
    from .continuation import live_runs_in
    from .task_flow import start_detached
    results, startable = [], []
    if executor is not None:   # a runner that died before taking its range task is replaced (bounded)
        for r in conn.execute("SELECT task_run_id FROM task_runs WHERE status = ?", (PLAN_STATUS,)).fetchall():
            start_detached(conn, r["task_run_id"], executor)
    plans = conn.execute("SELECT * FROM task_plans WHERE status IN ('ACTIVE', 'WAITING_COMMIT') "
                         "ORDER BY COALESCE(last_step_at, created_at)").fetchall()
    for p in plans:
        s = step(conn, p["plan_id"], profiles, notifier, settings.projects_dir, settings.session_dirs)
        if s is not None:
            startable.append(s)
    for s in startable:
        ws = Path(json.loads(plan_row(conn, s.plan_id)["data"])["workspace"])
        if live_runs_in(conn, ws) or conn.execute("SELECT 1 FROM workspace_locks WHERE workspace = ?",
                                                  (os.path.normcase(str(ws.resolve())),)).fetchone():
            continue                                              # that project is busy; try the next one
        out = start(conn, s, profiles, settings, notifier, executor=executor)
        results.append({"plan_id": s.plan_id, "project": s.project, "index": s.index,
                        "status": out.status if out else ("SPAWNED" if executor else None), "writer": s.writer})
        break
    return results
