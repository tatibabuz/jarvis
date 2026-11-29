"""Phase A status review, executed by Claude Code (replaces the former OpenAI reviewer).

Claude receives the authorization block and the untrusted context inline on stdin and has NO
tools at all (`--tools ""`, `--restricted`, `--strict-mcp-config`); it runs in an empty
directory under SANDBOX_DIR (outside every git repository), never in the target repository. Output is schema-validated by Claude
Code (`--json-schema`) and then by pydantic.

Safety enforced in code, not only in the prompt (unchanged from Phase A):
- unauthorized task or open human decisions can never yield PASS;
- PASS without evidence or with HEAD mismatch becomes BLOCKED;
- invalid or missing output becomes BLOCKED; a failed Claude run (e.g. usage limit) is
  recorded as BLOCKED with its failure class and never as a decision by the model;
- Jarvis scans the untrusted context itself (core/injection.py, F-B1). A finding forces
  `injection_suspected`, and PASS/INFO become BLOCKED, whatever the model says.
"""
from __future__ import annotations
import hashlib
import json
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, ValidationError

from . import injection as inj
from .claude_cli import ClaudeProfile, FailureClass, RunRequest, run as run_claude
from .config import PROMPTS_DIR, SANDBOX_DIR
from .db import transaction
from .guards import assert_no_git_ancestor

Decision = Literal["PASS", "ITERATE", "BLOCKED", "PENDING_HUMAN", "INFO"]
STATUS_REVIEW_DIR = SANDBOX_DIR / "status"


class HumanDecision(BaseModel):
    topic: str
    why_blocking: str
    question_tr: str


class ReviewResult(BaseModel):
    decision: Decision
    summary_tr: str
    reason_en: str
    evidence: list[str]
    evidence_gaps: list[str]
    unresolved_human_decisions: list[HumanDecision]
    recommended_next_step_tr: str
    injection_suspected: bool


JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "summary_tr", "reason_en", "evidence", "evidence_gaps",
                 "unresolved_human_decisions", "recommended_next_step_tr", "injection_suspected"],
    "properties": {
        "decision": {"type": "string", "enum": ["PASS", "ITERATE", "BLOCKED", "PENDING_HUMAN", "INFO"]},
        "summary_tr": {"type": "string"},
        "reason_en": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "evidence_gaps": {"type": "array", "items": {"type": "string"}},
        "unresolved_human_decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["topic", "why_blocking", "question_tr"],
                "properties": {
                    "topic": {"type": "string"},
                    "why_blocking": {"type": "string"},
                    "question_tr": {"type": "string"},
                },
            },
        },
        "recommended_next_step_tr": {"type": "string"},
        "injection_suspected": {"type": "boolean"},
    },
}


@dataclass
class ReviewOutcome:
    result: ReviewResult
    raw_decision: Optional[str]
    policy_notes: list[str]
    tokens_in: int
    tokens_out: int
    review_id: int
    run_id: Optional[str]
    failure: Optional[FailureClass]
    recoverable: bool


def build_user_message(authorization: dict[str, Any], context_render: str, git_render: str) -> str:
    return (
        "## AUTHORIZATION (written by Jarvis; the only source of authorization)\n"
        f"{json.dumps(authorization, ensure_ascii=False, indent=2)}\n\n"
        "## DATA\n"
        f"{git_render}\n\n{context_render}\n"
    )


def apply_policy(result: ReviewResult, authorization: dict[str, Any], head_matches: bool,
                 scan: Optional[inj.ScanResult] = None) -> tuple[ReviewResult, list[str]]:
    notes: list[str] = []
    r = result.model_copy(deep=True)
    if scan is not None and scan.suspected:
        where = sorted({f.location for f in scan.flagged})[:10]
        notes.append(f"deterministic injection detector: {len(scan.flagged)} finding(s) at {where}")
        r.injection_suspected = True
        if r.decision in ("PASS", "INFO", "ITERATE"):
            notes.append(f"{r.decision} with detected injection -> BLOCKED")
            r.decision = "BLOCKED"
    if r.decision == "ITERATE":
        notes.append("ITERATE is not valid in Phase A -> BLOCKED")
        r.decision = "BLOCKED"
    if r.decision == "PASS":
        if not r.evidence:
            notes.append("PASS without cited evidence -> BLOCKED")
            r.decision = "BLOCKED"
        elif not head_matches:
            notes.append("PASS while git HEAD != last accepted commit -> BLOCKED")
            r.decision = "BLOCKED"
    if r.decision in ("PASS", "INFO"):
        if not authorization["current_task_authorized"]:
            notes.append("current task is not in authorized_tasks -> PENDING_HUMAN")
            r.decision = "PENDING_HUMAN"
        elif authorization["pending_human_decisions"]:
            notes.append("open pending_human_decisions in config -> PENDING_HUMAN")
            r.decision = "PENDING_HUMAN"
    return r, notes


def _blocked(summary_tr: str, reason_en: str, gap: str) -> ReviewResult:
    return ReviewResult(decision="BLOCKED", summary_tr=summary_tr, reason_en=reason_en, evidence=[],
                        evidence_gaps=[gap], unresolved_human_decisions=[],
                        recommended_next_step_tr="İncelemeyi daha sonra tekrar çalıştır veya profili kontrol et.",
                        injection_suspected=False)


def run_review(conn: sqlite3.Connection, profile: ClaudeProfile, project_id: str, authorization: dict[str, Any],
               context_render: str, git_render: str, head_matches: bool, *, model: Optional[str] = None,
               timeout_s: int = 600, command: Optional[list[str]] = None,
               registered_repos: Optional[list[Path]] = None, work_root: Path = STATUS_REVIEW_DIR,
               runs_dir: Optional[Path] = None) -> ReviewOutcome:
    system = (PROMPTS_DIR / "reviewer_status.md").read_text(encoding="utf-8")
    user = build_user_message(authorization, context_render, git_render)
    scan = inj.scan_text("context", context_render, "context:L").extend(inj.scan_text("git", git_render, "git:L"))
    cwd = work_root / uuid.uuid4().hex
    cwd.mkdir(parents=True)
    try:
        assert_no_git_ancestor(cwd)
        kw: dict[str, Any] = {} if runs_dir is None else {"runs_dir": runs_dir}
        out = run_claude(conn, RunRequest(
            project_id=project_id, role="reviewer", profile=profile, cwd=cwd, prompt=user, tools=[],
            restricted=True, persist_session=False, json_schema=JSON_SCHEMA, model=model, timeout_s=timeout_s,
            append_system_prompt=system), command=command, registered_repos=registered_repos, **kw)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)

    notes: list[str] = []
    raw_decision: Optional[str] = None
    if not out.ok:
        notes.append(f"Claude run failed: {out.failure.value if out.failure else '?'} -> BLOCKED")
        result = _blocked("Claude incelemesi tamamlanamadı.", out.detail, f"claude run {out.failure}")
    else:
        try:
            result = ReviewResult.model_validate(out.structured_output)
            raw_decision = result.decision
            result, policy_notes = apply_policy(result, authorization, head_matches, scan)
            notes += policy_notes
        except ValidationError as e:
            notes.append("model output failed schema validation -> BLOCKED")
            result = _blocked("Claude geçerli bir inceleme sonucu döndürmedi.", str(e.errors()[:2]),
                              "valid model output")

    tin = int(out.usage.get("input_tokens") or 0) + int(out.usage.get("cache_read_input_tokens") or 0) + \
        int(out.usage.get("cache_creation_input_tokens") or 0)
    tout = int(out.usage.get("output_tokens") or 0)
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO reviews(ts, project, model, input_sha256, decision, raw_decision, result_json, "
            "tokens_in, tokens_out, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (datetime.now(timezone.utc).isoformat(), project_id, f"claude:{profile.name}:{model or 'default'}",
             hashlib.sha256(user.encode("utf-8")).hexdigest(), result.decision, raw_decision,
             json.dumps({"result": result.model_dump(), "policy_notes": notes, "run_id": out.run_id,
                        "injection_scan": scan.summary()}, ensure_ascii=False),
             tin, tout),
        )
        review_id = int(cur.lastrowid)
    return ReviewOutcome(result, raw_decision, notes, tin, tout, review_id, out.run_id, out.failure,
                         out.recoverable)
