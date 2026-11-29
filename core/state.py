"""Durable project state persisted in SQLite (see db.py)."""
from __future__ import annotations
import sqlite3
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from .db import transaction
from .ownership import OwnershipState, can_transition


class WorkflowStage(str, Enum):
    IDLE          = "IDLE"
    INSPECT       = "INSPECT"
    REVIEW        = "REVIEW"
    # Phase B+ (defined, not active in Phase A)
    IMPLEMENT     = "IMPLEMENT"
    VERIFY        = "VERIFY"
    CORRECT       = "CORRECT"
    COMMIT        = "COMMIT"
    VERIFY_COMMIT = "VERIFY_COMMIT"
    WAIT_OR_NEXT  = "WAIT_OR_NEXT"


class ProjectState(BaseModel):
    project_id: str
    repo_path: Optional[str] = None
    ownership: OwnershipState = OwnershipState.HUMAN_ACTIVE
    workflow_stage: WorkflowStage = WorkflowStage.IDLE

    current_task: Optional[str] = None
    authorized_tasks: list[str] = Field(default_factory=list)
    last_accepted_commit: Optional[str] = None
    expected_git_head: Optional[str] = None
    last_verified_commit: Optional[str] = None

    # Claude (read-only discovery in Phase A)
    latest_claude_session_id: Optional[str] = None
    active_claude_session_id: Optional[str] = None
    claude_resume_command: Optional[str] = None

    last_inspect_at: Optional[str] = None
    last_git_head: Optional[str] = None
    last_git_branch: Optional[str] = None
    last_git_clean: Optional[bool] = None
    head_matches_accepted: Optional[bool] = None
    protected_file_hashes: dict[str, Optional[str]] = Field(default_factory=dict)

    last_review_at: Optional[str] = None
    last_review_decision: Optional[str] = None
    last_review_summary_tr: Optional[str] = None
    last_review_id: Optional[int] = None

    pending_approval_id: Optional[str] = None
    rate_limit_resume_at: Optional[str] = None
    pending_handback: Optional[str] = None

    updated_at: str = ""

    @classmethod
    def load(cls, conn: sqlite3.Connection, project_id: str) -> "ProjectState":
        row = conn.execute(
            "SELECT data FROM project_state WHERE project_id = ?", (project_id,)
        ).fetchone()
        if row:
            return cls.model_validate_json(row["data"])
        return cls(project_id=project_id)

    def save(self, conn: sqlite3.Connection) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat()
        with transaction(conn):
            conn.execute(
                "INSERT INTO project_state(project_id, data, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(project_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                (self.project_id, self.model_dump_json(), self.updated_at),
            )

    @staticmethod
    def all_ids(conn: sqlite3.Connection) -> list[str]:
        return [r["project_id"] for r in conn.execute("SELECT project_id FROM project_state ORDER BY project_id")]


class OwnershipError(RuntimeError):
    pass


def set_ownership(conn: sqlite3.Connection, project_id: str, target: OwnershipState, reason: str) -> ProjectState:
    """The only way ownership changes. Illegal transitions (see ownership.ALLOWED_TRANSITIONS) raise."""
    from .audit import log_event
    state = ProjectState.load(conn, project_id)
    if state.ownership == target:
        return state
    if not can_transition(state.ownership, target):
        raise OwnershipError(f"ownership {state.ownership.value} -> {target.value} is not allowed")
    previous = state.ownership
    state.ownership = target
    state.save(conn)
    with transaction(conn):
        log_event(conn, "ownership", project_id, {"from": previous.value, "to": target.value, "reason": reason})
    return state
