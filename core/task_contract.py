"""Durable, versioned task contract: the only source of scope and acceptance criteria that the
Writer and the Reviewer receive. Written by Jarvis from human-approved canonical sources;
never derived from model output.

A contract with unresolved `blocked_pending_human` items can be stored (so the gap is visible)
but can never be authorized for execution or accepted by review.
"""
from __future__ import annotations
import fnmatch
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .db import transaction


class TaskContract(BaseModel):
    contract_version: int = 1
    project_id: str
    task_id: str
    title: str
    canonical_source: str                 # e.g. "docs/PLAN.md#T-001" (repo-relative)
    scope: str                            # scope text copied from the canonical source
    acceptance_criteria: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(default_factory=list)       # repo-relative globs the Writer may change
    protected_paths: list[str] = Field(default_factory=list)     # must stay byte-identical
    required_test_commands: list[list[str]] = Field(default_factory=list)  # argv lists, run by Jarvis itself
    # run after every Writer turn and for continuations; required_test_commands run once before acceptance
    quick_test_commands: list[list[str]] = Field(default_factory=list)
    baseline_commit: str
    blocked_pending_human: list[str] = Field(default_factory=list)
    # Paths where instruction-like text is expected (e.g. a detector's own test corpus). Injection
    # findings there are reported but do not force BLOCK. Must be set by the owner, never by a model.
    injection_fixture_paths: list[str] = Field(default_factory=list)
    # Verification-only contract (task_flow kind "verify"): the owner's EXISTING commit under review. The range
    # baseline_commit..verify_target_commit is the subject of the review; no Writer runs, nothing is changed.
    verify_target_commit: Optional[str] = None

    @field_validator("task_id")
    @classmethod
    def _task_id(cls, v: str) -> str:
        if not v or any(c in v for c in " /\\:"):
            raise ValueError("task_id must be a plain identifier")
        return v

    @field_validator("baseline_commit")
    @classmethod
    def _sha(cls, v: str) -> str:
        if len(v) != 40 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("baseline_commit must be a full 40-char lowercase git SHA")
        return v

    @field_validator("verify_target_commit")
    @classmethod
    def _target(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and (len(v) != 40 or any(c not in "0123456789abcdef" for c in v)):
            raise ValueError("verify_target_commit must be a full 40-char lowercase git SHA")
        return v

    @model_validator(mode="after")
    def _complete_unless_blocked(self) -> "TaskContract":
        if not self.blocked_pending_human:
            missing = [n for n, v in (("acceptance_criteria", self.acceptance_criteria),
                                      ("allowed_paths", self.allowed_paths),
                                      ("required_test_commands", self.required_test_commands)) if not v]
            if missing:
                raise ValueError(f"contract incomplete ({', '.join(missing)}); "
                                 "record the gap in blocked_pending_human instead of inventing it")
        return self

    @property
    def is_blocked(self) -> bool:
        return bool(self.blocked_pending_human)

    @property
    def key(self) -> str:
        return f"{self.project_id}:{self.task_id}"

    def canonical_json(self) -> str:
        data = self.model_dump()
        if not data["quick_test_commands"]:  # added later; keeps earlier contract hashes stable
            del data["quick_test_commands"]
        if not data["injection_fixture_paths"]:  # added later; keeps earlier contract hashes stable
            del data["injection_fixture_paths"]
        if data["verify_target_commit"] is None:  # likewise: ordinary contracts keep their hashes
            del data["verify_target_commit"]
        return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def path_allowed(self, rel: str) -> bool:
        rel = rel.replace("\\", "/")
        return any(fnmatch.fnmatchcase(rel, g) for g in self.allowed_paths)

    def path_protected(self, rel: str) -> bool:
        rel = rel.replace("\\", "/")
        return any(fnmatch.fnmatchcase(rel, g) for g in self.protected_paths)

    def path_injection_fixture(self, rel: str) -> bool:
        rel = rel.replace("\\", "/")
        return any(fnmatch.fnmatchcase(rel, g) for g in self.injection_fixture_paths)

    def instruction_file_allowed(self, rel: str) -> bool:
        """Instruction files (CLAUDE.md, AGENTS.md, .claude/**) may change only when the contract
        names the exact path in allowed_paths; a glob is never enough."""
        return rel.replace("\\", "/") in self.allowed_paths


def store_contract(conn: sqlite3.Connection, contract: TaskContract) -> str:
    """Insert (idempotent by content hash). The same task id may have several versions."""
    sha = contract.sha256()
    with transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO task_contracts(sha256, task_key, contract_version, data, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (sha, contract.key, contract.contract_version, contract.canonical_json(),
             datetime.now(timezone.utc).isoformat()),
        )
    return sha


def load_contract(conn: sqlite3.Connection, sha: str) -> Optional[TaskContract]:
    row = conn.execute("SELECT data FROM task_contracts WHERE sha256 = ?", (sha,)).fetchone()
    if not row:
        return None
    c = TaskContract.model_validate_json(row["data"])
    if c.sha256() != sha:  # tamper check: stored JSON must still hash to its key
        raise ValueError(f"task contract {sha[:12]} does not match its hash")
    return c
