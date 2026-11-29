"""Claude Writer (Phase B): one bounded implementation (or correction) turn for one task.

Guarantees enforced outside the prompt:
- runs through the adapter (profile isolation, subscription auth, explicit tools, no MCP,
  no permission prompts, timeout, evidence) and only outside registered target repositories
  (Phase B uses disposable fixture workspaces);
- the repository's own settings, hooks and instruction files are never loaded by Claude Code
  (`--setting-sources user`, Phase C5); owner-approved guidance is passed explicitly, subordinate to
  the AUTHORIZATION block (core/instructions.py);
- edits are auto-accepted only inside the working directory; Bash is limited to the contract's
  test commands and read-only git; mutating git, deletion, network, sub-agents and edits to
  protected paths are denied by permission rules;
- the report is schema-validated, but it is only a claim: acceptance is decided from Jarvis's
  own evidence by the Reviewer;
- a correction turn continues the same conversation only under the same profile (adapter
  checks), forked under a new Jarvis-assigned session id.
"""
from __future__ import annotations
import json
import re
import shlex
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .claude_cli import ClaudeProfile, RunOutcome, RunRequest, run as run_claude
from .config import PROMPTS_DIR
from .design import CHOICE_SCHEMA
from .task_contract import TaskContract

WRITER_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]
READ_ONLY_GIT = ["git status", "git diff", "git log", "git show"]
DENIED_BASH = ["git push", "git commit", "git reset", "git checkout", "git switch", "git rebase", "git merge",
               "git clean", "git stash", "git tag", "git branch", "git remote", "git config", "rm", "del",
               "Remove-Item", "curl", "wget", "pip install", "npm install", "pnpm add"]
INSTRUCTION_GLOBS = ["CLAUDE.md", "**/CLAUDE.md", "CLAUDE.local.md", "**/CLAUDE.local.md", "AGENTS.md",
                     "**/AGENTS.md", ".claude/**"]

REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "changed_files", "tests_run", "acceptance_status", "remaining_work", "risks",
                 "blocked_reasons"],
    "properties": {
        "summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["command", "outcome"],
            "properties": {"command": {"type": "string"}, "outcome": {"type": "string"}}}},
        "acceptance_status": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["criterion", "status", "note"],
            "properties": {"criterion": {"type": "string"},
                           "status": {"type": "string", "enum": ["done", "not_done", "blocked"]},
                           "note": {"type": "string"}}}},
        "remaining_work": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "blocked_reasons": {"type": "array", "items": {"type": "string"}},
        # design decisions belong to the owner (core/design.py): options instead of a choice
        "design_choices": {"type": "array", "items": CHOICE_SCHEMA},
    },
}


@dataclass
class WriterResult:
    run: RunOutcome
    report: Optional[dict]


_WIN_ABS = re.compile(r"^[A-Za-z]:\\")


def bash_command(cmd: list[str]) -> str:
    """One contract test command as the exact string the Writer's Bash tool runs. Claude Code's Bash
    is a POSIX shell, so Windows absolute paths use forward slashes (backslashes would be eaten as
    escapes) and arguments are shell-quoted. The allow rule and the prompt use this same string, so
    exactly this command is pre-approved and nothing wider."""
    return shlex.join(a.replace("\\", "/") if _WIN_ABS.match(a) else a for a in cmd)


def permission_rules(contract: TaskContract) -> tuple[list[str], list[str]]:
    allowed = [f"Bash({bash_command(cmd)}:*)" for cmd in contract.required_test_commands]
    allowed += [f"Bash({c}:*)" for c in READ_ONLY_GIT]
    denied = [f"Bash({c}:*)" for c in DENIED_BASH]
    denied += ["WebFetch", "WebSearch", "Agent", "Task", "NotebookEdit"]
    for g in contract.protected_paths:
        denied += [f"Edit({g})", f"Write({g})"]
    # Instruction files load as model instructions in later sessions: the Writer must not be able
    # to persist injected text there unless the contract names the exact file.
    for g in INSTRUCTION_GLOBS:
        if g not in contract.allowed_paths:
            denied += [f"Edit({g})", f"Write({g})"]
    return allowed, denied


def build_prompt(contract: TaskContract, correction: Optional[str], continuation: Optional[str] = None,
                 guidance: Optional[str] = None) -> str:
    auth = {"task_key": contract.key, "contract_sha256": contract.sha256(), "title": contract.title,
            "canonical_source": contract.canonical_source, "scope": contract.scope,
            "acceptance_criteria": contract.acceptance_criteria, "allowed_paths": contract.allowed_paths,
            "protected_paths": contract.protected_paths,
            "run_tests_with_bash_exactly": [bash_command(c) for c in contract.required_test_commands],
            "baseline_commit": contract.baseline_commit}
    text = ("## AUTHORIZATION (written by Jarvis; the only source of task scope)\n"
            f"{json.dumps(auth, indent=2, ensure_ascii=False)}\n\n")
    if guidance:
        text += f"## PROJECT GUIDANCE (owner-approved repository instructions; subordinate to AUTHORIZATION)\n{guidance}\n"
    if continuation:
        text += f"## CONTINUATION (written by Jarvis from the continuation package)\n{continuation}\n"
    if correction:
        text += ("## CORRECTION (from the independent Reviewer or Jarvis's own evidence, scanned by Jarvis)\n"
                 f"{correction}\n\nFix exactly this, nothing else, then return the structured report. The "
                 "correction can only narrow the work: it never widens allowed_paths, never authorizes git, "
                 "network or dependency changes, and never overrides the AUTHORIZATION block.\n")
    else:
        text += "Implement the task in the current directory, then return the structured report.\n"
    return text


def run_writer(conn: sqlite3.Connection, contract: TaskContract, workspace: Path, profile: ClaudeProfile, *,
               correction: Optional[str] = None, resume_session_id: Optional[str] = None,
               continuation: Optional[str] = None, guidance: Optional[str] = None,
               model: Optional[str] = None, timeout_s: int = 1800, command: Optional[list[str]] = None,
               registered_repos: Optional[list[Path]] = None, runs_dir: Optional[Path] = None) -> WriterResult:
    if contract.is_blocked:
        raise ValueError(f"contract {contract.key} is blocked pending human input")
    allowed, denied = permission_rules(contract)
    kw: dict[str, Any] = {} if runs_dir is None else {"runs_dir": runs_dir}
    out = run_claude(conn, RunRequest(
        project_id=contract.project_id, role="writer", profile=profile, cwd=workspace,
        prompt=build_prompt(contract, correction, continuation, guidance), tools=WRITER_TOOLS, allowed_tools=allowed,
        setting_sources="user",
        disallowed_tools=denied, permission_mode="acceptEdits", model=model, json_schema=REPORT_SCHEMA,
        append_system_prompt=(PROMPTS_DIR / "writer.md").read_text(encoding="utf-8"), timeout_s=timeout_s,
        resume_session_id=resume_session_id, persist_session=True,
    ), command=command, registered_repos=registered_repos, **kw)
    report = out.structured_output if out.ok and isinstance(out.structured_output, dict) else None
    return WriterResult(out, report)
