"""Phase C6: verified commit workflow (brief §4.8–9, §6: COMMIT -> VERIFY_COMMIT).

A commit is never part of the implementation turn and is never made by Claude. Jarvis itself commits
an ACCEPTED task, only with its own authorization:
  - an explicit owner approval `commit_task` (scope binds task run, contract, PASS review and the
    exact reviewed file contents), or
  - an ACTIVE owner-approved task range whose `commit` flag is true (core/advance.py).

Before committing, everything is re-verified against what the Reviewer accepted:
  HEAD is still the approved baseline (no other commits), the changed-file set and every file's
  content hash equal the PASS review's, nothing protected or out of scope changed, no instruction
  file changed, no interactive Claude session is active, and the workspace lock is free.
Exactly those files are staged (`git add --all -- <files>`; never `-A` on the tree), committed with a
traceable message (Jarvis-Task-Run / Jarvis-Review trailers), and then verified:
  parent == baseline, the commit touches exactly the reviewed files, each committed blob id equals the
  blob id git computes for the reviewed content (`git hash-object --path`, so line-ending filters
  such as core.autocrlf are applied exactly as in the commit), protected files are unchanged.
A commit that cannot be verified is reported (COMMIT_UNVERIFIED) and never undone automatically.
Duplicates are impossible: a task run records one commit_sha; a crash between `git commit` and the
record is reconciled by finding the commit through its trailer instead of committing again.
Repository hooks run as configured by the owner (never skipped). Nothing is ever pushed.
"""
from __future__ import annotations
import hashlib
import json
import subprocess
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import approvals
from . import workspace_lock as wl
from .audit import log_event
from .db import transaction
from .evidence import WorkspaceBaseline, collect, file_sha256, git_ro
from .ownership import OwnershipState as O
from .procs import NO_WINDOW
from .reviewer import instruction_files_changed
from .state import ProjectState
from .task_contract import TaskContract, load_contract
from .telegram import TelegramNotifier

COMMIT_OPERATION = "commit_task"


class CommitError(RuntimeError):
    pass


@dataclass
class CommitPlan:
    task_run_id: str
    contract: TaskContract
    workspace: Path
    review_id: str
    files: list[str]
    file_states: dict[str, Optional[str]]
    blobs: dict[str, Optional[str]]        # git blob id of the reviewed content (None = deleted)
    message: str
    scope: str
    parent: str = ""                       # the commit the run started on (the baseline, or the owner's last)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row(conn: sqlite3.Connection, task_run_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (task_run_id,)).fetchone()
    if row is None:
        raise CommitError(f"unknown task run {task_run_id}")
    return row


def _cps(conn: sqlite3.Connection, task_run_id: str) -> list[tuple[str, dict]]:
    return [(r["stage"], json.loads(r["data"])) for r in conn.execute(
        "SELECT stage, data FROM task_checkpoints WHERE task_run_id = ? ORDER BY id", (task_run_id,))]


def message(contract: TaskContract, task_run_id: str, review_id: str) -> str:
    return (f"{contract.task_id}: {contract.title}\n\n"
            f"Jarvis-Task-Run: {task_run_id}\nJarvis-Review: {review_id} (PASS)\n"
            f"Jarvis-Contract: {contract.sha256()[:16]}")


def _digest(states: dict) -> str:
    return hashlib.sha256(json.dumps(states, sort_keys=True).encode()).hexdigest()[:16]


def prepare(conn: sqlite3.Connection, task_run_id: str, projects_dir: Optional[Path] = None) -> CommitPlan:
    """Every precondition, checked against the live workspace. Raises CommitError."""
    from .task_flow import registered_workspace_problems
    row = _row(conn, task_run_id)
    if row["commit_sha"]:
        raise CommitError(f"already committed as {row['commit_sha'][:12]}")
    if row["kind"] == "verify":
        raise CommitError("a verification run reviews commits that already exist: there is nothing to commit; its "
                          "result is recorded through the task acceptance approval")
    if row["status"] != "ACCEPTED" or row["last_decision"] != "PASS":
        raise CommitError(f"task run is {row['status']} ({row['last_decision']}); only an ACCEPTED (PASS) task "
                          "can be committed")
    contract = load_contract(conn, row["contract_sha256"])
    ws = Path(row["workspace"])
    _, problems = registered_workspace_problems(conn, contract.project_id, ws, projects_dir)
    if problems:
        raise CommitError("registered project gate: " + "; ".join(problems))
    cps = _cps(conn, task_run_id)
    base = next((d for s, d in cps if s == "BASELINE"), None)
    review = next((d for s, d in reversed(cps) if s == "REVIEW"), None)
    if base is None or review is None or review.get("decision") != "PASS" or \
            review.get("review_id") != row["last_review_id"] or "file_states" not in review:
        raise CommitError("no PASS review with recorded file states for this task run")
    start = WorkspaceBaseline.from_dict(base)
    ev = collect(ws, contract, start, run_tests=False)
    problems = []
    # A handoff of the owner's task starts from the task's first commit: the owner's own commits of the task are
    # under the run (start.head) and stay theirs; only what is still uncommitted on top of them is committed here.
    on_top = start.head != contract.baseline_commit
    if ev.head != start.head or (not on_top and ev.commits_since_baseline):
        problems.append("HEAD is not the approved baseline")
    if ev.protected_changed:
        problems.append(f"protected files changed: {ev.protected_changed}")
    if ev.out_of_scope:
        problems.append(f"files outside the allowed paths changed: {ev.out_of_scope}")
    if instruction_files_changed(contract, ev):
        problems.append("instruction files changed")
    if sorted(ev.changed_files) != sorted(review["changed_files"]):
        problems.append(f"changed files differ from the reviewed set ({sorted(ev.changed_files)} vs "
                        f"{sorted(review['changed_files'])})")
    else:
        drift = [f for f in ev.changed_files if file_sha256(ws / f) != review["file_states"].get(f)]
        if drift:
            problems.append(f"content changed since the review: {drift}")
    files = sorted(ev.changed_files)
    if on_top:
        pending = {l for l in git_ro(ws, "diff", "--name-only", start.head, "--").splitlines() if l}
        files = [f for f in files if f in pending or f in ev.untracked_files]
    if not files:
        problems.append("nothing to commit")
    if problems:
        raise CommitError("; ".join(problems))
    states = review["file_states"]
    return CommitPlan(task_run_id, contract, ws, review["review_id"], files, states, blob_ids(ws, files),
                      message(contract, task_run_id, review["review_id"]),
                      f"{task_run_id}:{contract.sha256()}:{review['review_id']}:{_digest(states)}", start.head)


def propose(conn: sqlite3.Connection, task_run_id: str, notifier: Optional[TelegramNotifier] = None,
            projects_dir: Optional[Path] = None, ttl_s: int = 3600) -> tuple[str, str]:
    plan = prepare(conn, task_run_id, projects_dir)
    aid, nonce = approvals.create(
        conn, plan.contract.project_id, COMMIT_OPERATION, plan.scope,
        reason_tr=f"{plan.contract.key} görevini (Reviewer PASS) yerel olarak commit et",
        consequences_tr=(f"Yalnızca incelenen {len(plan.files)} dosya commit edilir; içerikleri incelemeyle birebir aynı "
                         "olmalı. Push, deploy veya sonraki görev yok."), risk="elevated", ttl_s=ttl_s)
    if notifier:
        notifier.send_approval(conn, aid, nonce, "Jarvis · commit onayı", [
            f"Görev: {plan.contract.key} — {plan.contract.title}", f"Dosyalar: {', '.join(plan.files)}",
            f"İnceleme: {plan.review_id[:12]} (PASS) · Baz: {plan.contract.baseline_commit[:12]}",
            "Commit sonrası Jarvis commit'i doğrular. Onay tek kullanımlıktır."])
    return aid, nonce


def _git(ws: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300, creationflags=NO_WINDOW)


def find_existing(ws: Path, baseline: str, task_run_id: str) -> Optional[str]:
    """A commit for this task run already made (e.g. Jarvis crashed before recording it)."""
    out = git_ro(ws, "log", "--format=%H", f"--grep=Jarvis-Task-Run: {task_run_id}", f"{baseline}..HEAD", check=False)
    shas = [s for s in out.split() if s]
    return shas[0] if shas else None


def blob_ids(ws: Path, files: list[str]) -> dict[str, Optional[str]]:
    """Blob ids git will store for the working-tree files (with the repository's own filters)."""
    return {f: git_ro(ws, "hash-object", f"--path={f}", "--", f).strip() if (ws / f).is_file() else None
            for f in files}


def start_head(conn: sqlite3.Connection, task_run_id: str, contract: TaskContract) -> str:
    """The commit the run started on (BASELINE checkpoint): its commit's parent."""
    base = next((d for s, d in _cps(conn, task_run_id) if s == "BASELINE"), None)
    return (base or {}).get("head") or contract.baseline_commit


def verify(ws: Path, sha: str, contract: TaskContract, files: list[str], blobs: dict,
           parent: Optional[str] = None) -> list[str]:
    problems = []
    parent = parent or contract.baseline_commit
    parents = git_ro(ws, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if parents != [parent]:
        problems.append(f"parent is {parents}, expected the baseline {parent[:12]}")
    touched = sorted(l for l in git_ro(ws, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines() if l)
    if touched != sorted(files):
        problems.append(f"commit touches {touched}, reviewed {sorted(files)}")
    for f in files:
        committed = git_ro(ws, "rev-parse", "--verify", "-q", f"{sha}:{f}", check=False).strip() or None
        if committed != blobs.get(f, "missing"):
            problems.append(f"committed content of {f} differs from the reviewed content")
    if any(contract.path_protected(f) for f in touched):
        problems.append("a protected file is in the commit")
    if f"Jarvis-Task-Run: " not in git_ro(ws, "log", "-1", "--format=%B", sha):
        problems.append("commit message lacks the Jarvis trailer")
    return problems


def execute(conn: sqlite3.Connection, task_run_id: str, *, approval_id: Optional[str] = None,
            plan_id: Optional[str] = None, notifier: Optional[TelegramNotifier] = None,
            projects_dir: Optional[Path] = None, session_dirs: Optional[list] = None) -> str:
    """COMMIT + VERIFY_COMMIT. Authorized by exactly one of: a commit approval, or an ACTIVE task range
    (verified by the caller, core/advance.py). Returns the verified commit sha; raises CommitError."""
    from .task_flow import checkpoint, _update
    if (approval_id is None) == (plan_id is None):
        raise CommitError("a commit needs exactly one authorization: an approval or an active task range")
    row = _row(conn, task_run_id)
    contract = load_contract(conn, row["contract_sha256"])
    ws = Path(row["workspace"])
    if row["commit_sha"]:
        return row["commit_sha"]
    existing = find_existing(ws, contract.baseline_commit, task_run_id)
    if existing:  # crash after `git commit`: reconcile, never commit twice
        review = next((d for s, d in reversed(_cps(conn, task_run_id)) if s == "REVIEW"), {})
        files, states = review.get("changed_files", []), review.get("file_states", {})
        # the reviewed content is provable only while the working tree still holds it
        same = all(file_sha256(ws / f) == states.get(f) for f in files)
        return _record(conn, row, contract, ws, existing, files, blob_ids(ws, files) if same else {}, notifier,
                       reconciled=True)
    plan = prepare(conn, task_run_id, projects_dir)
    owner = ProjectState.load(conn, contract.project_id).ownership
    if owner not in (O.HANDOFF_READY, O.HUMAN_ACTIVE):
        raise CommitError(f"project ownership is {owner.value}")
    if plan_id is not None and owner != O.HANDOFF_READY:
        raise CommitError("the owner took control back; a task range cannot commit now")
    jarvis_sessions = {r[0] for r in conn.execute("SELECT session_id FROM claude_runs")}
    if wl.interactive_sessions(ws, session_dirs or [], jarvis_sessions, 900):
        raise CommitError("an interactive Claude session is active in the workspace")
    if approval_id is not None:
        approvals.consume(conn, approval_id, COMMIT_OPERATION, plan.scope)
    holder = f"jarvis-commit:{task_run_id}"
    wl.acquire(conn, ws, holder, contract.key, lease_s=600)
    try:
        checkpoint(conn, task_run_id, "COMMIT", {"files": plan.files, "approval_id": approval_id, "plan_id": plan_id,
                                                 "message": plan.message})
        add = _git(ws, "add", "--all", "--", *plan.files)
        if add.returncode != 0:
            raise CommitError(f"git add failed: {add.stderr.strip()[:300]}")
        staged = sorted(l for l in git_ro(ws, "diff", "--cached", "--name-only").splitlines() if l)
        if staged != plan.files:
            _git(ws, "reset", "-q", "--", *plan.files)          # unstage only; the working tree is untouched
            raise CommitError(f"staged set {staged} differs from the reviewed files (other staged changes?)")
        c = _git(ws, "commit", "-q", "-m", plan.message)
        if c.returncode != 0:
            _git(ws, "reset", "-q", "--", *plan.files)
            _update(conn, task_run_id, status="ACCEPTED", detail=f"commit failed: {(c.stderr or c.stdout).strip()[:300]}")
            with transaction(conn):
                log_event(conn, "commit_failed", contract.project_id, {"task_run_id": task_run_id,
                                                                       "error": (c.stderr or c.stdout).strip()[:300]})
            raise CommitError(f"git commit failed (hook or config): {(c.stderr or c.stdout).strip()[:300]}")
        sha = git_ro(ws, "rev-parse", "HEAD").strip()
        return _record(conn, row, contract, ws, sha, plan.files, plan.blobs, notifier)
    finally:
        wl.release(conn, ws, holder)


def _record(conn: sqlite3.Connection, row: sqlite3.Row, contract: TaskContract, ws: Path, sha: str, files: list[str],
            blobs: dict, notifier: Optional[TelegramNotifier], reconciled: bool = False) -> str:
    from .task_flow import checkpoint, _update
    problems = verify(ws, sha, contract, files, blobs, start_head(conn, row["task_run_id"], contract))
    status = "COMMITTED" if not problems else "COMMIT_UNVERIFIED"
    checkpoint(conn, row["task_run_id"], "VERIFY_COMMIT", {"commit": sha, "verified": not problems,
                                                           "problems": problems, "reconciled": reconciled})
    _update(conn, row["task_run_id"], status=status, commit_sha=sha,
            detail="commit verified" if not problems else "; ".join(problems))
    if not problems:
        st = ProjectState.load(conn, contract.project_id)
        st.last_verified_commit = sha
        st.save(conn)
    with transaction(conn):
        log_event(conn, "commit_verified" if not problems else "commit_unverified", contract.project_id, {
            "task_run_id": row["task_run_id"], "commit": sha, "files": files, "problems": problems,
            "reconciled": reconciled})
    if notifier:
        notifier.send(conn, f"commit:{row['task_run_id']}", "Jarvis · commit " + ("doğrulandı" if not problems
                                                                                 else "DOĞRULANAMADI"), [
            f"Proje: {contract.project_id} · Görev: {contract.key}", f"Commit: {sha[:12]} (yerel; push yok)",
            f"Dosyalar: {', '.join(files)}", *([f"Sorun: {p}" for p in problems] or ["Doğrulama: tamam"])])
    if problems:
        raise CommitError("commit made but not verified: " + "; ".join(problems))
    return sha


def apply_approved(conn: sqlite3.Connection, notifier: Optional[TelegramNotifier] = None,
                   projects_dir: Optional[Path] = None, session_dirs: Optional[list] = None) -> list[str]:
    """Commits whose approval was answered (Telegram/CLI) are executed once, re-verified at that moment."""
    out = []
    for a in conn.execute("SELECT * FROM approvals WHERE status = 'APPROVED' AND operation = ?",
                          (COMMIT_OPERATION,)).fetchall():
        tid = a["scope"].split(":", 1)[0]
        try:
            sha = execute(conn, tid, approval_id=a["approval_id"], notifier=notifier, projects_dir=projects_dir,
                          session_dirs=session_dirs)
            out.append(f"commit {tid}: {sha[:12]} doğrulandı")
        except (CommitError, approvals.ApprovalError, wl.LockHeld) as e:
            with transaction(conn):
                conn.execute("UPDATE approvals SET status = 'FAILED' WHERE approval_id = ? AND status = 'APPROVED'",
                             (a["approval_id"],))
                log_event(conn, "commit_refused", a["project"], {"task_run_id": tid, "error": str(e)})
            out.append(f"commit {tid}: yapılmadı ({e})")
            if notifier:
                notifier.send(conn, f"commit-refused:{a['approval_id']}", "Jarvis · commit yapılmadı",
                              [f"Proje: {a['project']}", f"Görev çalıştırması: {tid}", f"Neden: {e}"])
    return out
