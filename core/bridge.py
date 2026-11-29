"""Phase A operations: inspect and status review. No writes to target repositories.
The status review runs Claude Code with no tools in an empty directory (core/status_review.py)."""
from __future__ import annotations
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .audit import log_event
from .claude_sessions import CLAUDE_PROJECTS, list_sessions, resume_command, running_claude_pids
from .config import ProjectConfig
from .context import build_context, file_sha256, wrap_untrusted
from .db import transaction
from .claude_cli import ClaudeProfile
from .git_inspect import GitStatus, format_for_review, inspect_repo
from .status_review import ReviewOutcome, run_review
from .state import ProjectState, WorkflowStage
from .telegram import TelegramNotifier


@dataclass
class InspectReport:
    git: GitStatus
    head_matches_accepted: bool
    clean_except_protected: bool
    sessions: list
    running_claude_pids: list[int]
    protected: dict[str, dict[str, Any]]   # path -> {sha256, changed_since_last, tracked}
    context_missing: list[str]
    context_sources: list[str]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def inspect(conn: sqlite3.Connection, cfg: ProjectConfig, notifier: Optional[TelegramNotifier] = None,
            sessions_root: Path = CLAUDE_PROJECTS, detect_processes: bool = True) -> InspectReport:
    from .planning import effective_config
    cfg = effective_config(conn, cfg)            # the registry as Jarvis's accepted progress advances it
    git = inspect_repo(cfg.repo_path)
    head_ok = bool(cfg.last_accepted_commit) and git.head_sha == cfg.last_accepted_commit
    sessions = list_sessions(cfg.repo_path, root=sessions_root)
    pids = running_claude_pids() if detect_processes else []

    state = ProjectState.load(conn, cfg.id)
    protected: dict[str, dict[str, Any]] = {}
    for rel in cfg.protected_files:
        sha = file_sha256(cfg.repo_path / rel)
        prev = state.protected_file_hashes.get(rel)
        protected[rel] = {
            "sha256": sha,
            "changed_since_last_inspect": prev is not None and prev != sha,
            "tracked_by_git": rel not in git.untracked and sha is not None,
        }

    bundle = build_context(cfg)

    state.repo_path = str(cfg.repo_path)
    state.current_task = cfg.current_task
    state.authorized_tasks = list(cfg.authorized_tasks)
    state.last_accepted_commit = cfg.last_accepted_commit
    state.expected_git_head = cfg.last_accepted_commit
    state.last_git_head = git.head_sha
    state.last_git_branch = git.branch
    state.last_git_clean = git.is_clean
    state.head_matches_accepted = head_ok
    if head_ok:
        state.last_verified_commit = git.head_sha
    state.protected_file_hashes = {k: v["sha256"] for k, v in protected.items()}
    state.latest_claude_session_id = sessions[0].session_id if sessions else None
    state.claude_resume_command = resume_command(cfg.repo_path, sessions[0].session_id) if sessions else None
    state.workflow_stage = WorkflowStage.INSPECT
    state.last_inspect_at = _now()
    state.save(conn)

    with transaction(conn):
        log_event(conn, "inspect", cfg.id, {
            "head": git.head_sha, "branch": git.branch, "clean": git.is_clean,
            "head_matches_accepted": head_ok, "untracked": git.untracked[:20], "modified": git.modified[:20],
            "claude_sessions": [s.session_id for s in sessions], "running_claude_pids": pids,
            "protected": protected, "context_missing": bundle.missing,
        })

    dirty = set(git.untracked) | set(git.modified) | set(git.staged)
    report = InspectReport(git, head_ok, not (dirty - set(cfg.protected_files)), sessions, pids, protected,
                           bundle.missing, [src for src, _ in bundle.blocks])

    if notifier:
        lines = [
            f"Proje: {cfg.display_name}",
            f"Dal: {git.branch} · HEAD: {git.head_short}",
            f"Son kabul edilen commit ile eşleşiyor: {'evet' if head_ok else 'HAYIR'}",
            f"Çalışma ağacı temiz (korumalı dosyalar hariç): {'evet' if report.clean_except_protected else 'hayır'}",
            f"Sıradaki görev: {cfg.current_task} · yetkili: {'evet' if cfg.current_task in cfg.authorized_tasks else 'hayır'}",
            f"Son Claude oturumu: {sessions[0].session_id if sessions else 'bulunamadı'}",
            f"Makinede çalışan Claude süreci: {len(pids)}",
        ]
        for rel, p in protected.items():
            if p["changed_since_last_inspect"]:
                lines.append(f"Uyarı: korumalı dosya {rel} son incelemeden beri değişmiş.")
        if bundle.missing:
            lines.append(f"Eksik bağlam: {', '.join(bundle.missing)}")
        notifier.send(conn, f"inspect:{cfg.id}:{git.head_sha}:{cfg.current_task}:{state.last_inspect_at[:13]}",
                      "Jarvis · durum incelemesi", lines)
    return report


def authorization_block(cfg: ProjectConfig, conn: Optional[sqlite3.Connection] = None) -> dict[str, Any]:
    """With `conn`, decisions the owner has answered (core/planning.py owner_decisions) are no longer pending."""
    from .planning import decision_state, effective_config
    if conn is not None:
        cfg = effective_config(conn, cfg)
    pending, answered = decision_state(conn, cfg) if conn is not None else (cfg.pending_human_decisions, [])
    return {
        "phase": "A (read-only; no implementation, no commits)",
        "project": cfg.display_name,
        "last_accepted_commit": cfg.last_accepted_commit,
        "current_task": cfg.current_task,
        "authorized_tasks": cfg.authorized_tasks,
        "current_task_authorized": cfg.current_task in cfg.authorized_tasks,
        "pending_human_decisions": pending,
        "owner_decisions": answered,
    }


def review(conn: sqlite3.Connection, cfg: ProjectConfig, profile: ClaudeProfile,
           notifier: Optional[TelegramNotifier] = None, sessions_root: Path = CLAUDE_PROJECTS,
           detect_processes: bool = True, command: Optional[list[str]] = None,
           runs_dir: Optional[Path] = None, work_root: Optional[Path] = None) -> ReviewOutcome:
    from .planning import effective_config
    cfg = effective_config(conn, cfg)
    rep = inspect(conn, cfg, notifier=None, sessions_root=sessions_root, detect_processes=detect_processes)
    git_render = wrap_untrusted("git", format_for_review(rep.git, cfg.last_accepted_commit, cfg.current_task))
    bundle = build_context(cfg)
    auth = authorization_block(cfg, conn)

    kw: dict[str, Any] = {k: v for k, v in (("runs_dir", runs_dir), ("work_root", work_root)) if v is not None}
    outcome = run_review(conn, profile, cfg.id, auth, bundle.render(), git_render, rep.head_matches_accepted,
                         model=cfg.review.model, timeout_s=cfg.review.timeout_s, command=command, **kw)

    state = ProjectState.load(conn, cfg.id)
    state.workflow_stage = WorkflowStage.REVIEW
    state.last_review_at = _now()
    state.last_review_decision = outcome.result.decision
    state.last_review_summary_tr = outcome.result.summary_tr
    state.last_review_id = outcome.review_id
    state.save(conn)

    with transaction(conn):
        log_event(conn, "review", cfg.id, {
            "review_id": outcome.review_id, "decision": outcome.result.decision,
            "raw_decision": outcome.raw_decision, "policy_notes": outcome.policy_notes,
            "injection_suspected": outcome.result.injection_suspected,
            "tokens_in": outcome.tokens_in, "tokens_out": outcome.tokens_out, "profile": profile.name,
            "run_id": outcome.run_id, "failure": outcome.failure.value if outcome.failure else None,
        })

    if notifier:
        r = outcome.result
        lines = [f"Proje: {cfg.display_name} · Görev: {cfg.current_task}",
                 f"Karar: {r.decision}", r.summary_tr]
        for d in r.unresolved_human_decisions[:4]:
            lines.append(f"Karar bekleyen: {d.question_tr}")
        if r.injection_suspected:
            lines.append("Uyarı: bağlam içinde talimat enjeksiyonu şüphesi işaretlendi.")
        lines.append(f"Sonraki adım: {r.recommended_next_step_tr}")
        if outcome.failure:
            lines.append(f"Claude çalışması başarısız: {outcome.failure.value}"
                         + (" (geçici; iş korunuyor)" if outcome.recoverable else ""))
        lines.append(f"Profil: {profile.name} · Token: {outcome.tokens_in}+{outcome.tokens_out} (abonelik)")
        notifier.send(conn, f"review:{cfg.id}:{outcome.review_id}", "Jarvis · Claude incelemesi", lines)
    return outcome
