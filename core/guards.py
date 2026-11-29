"""Enforcement outside the language model.

Rules (hard-coded, not configurable):
- Jarvis storage must not live under OneDrive.
- Phase A operations never write inside a registered target repository.
- Phase B adapter slice: Claude Code subprocesses may only run OUTSIDE registered
  target repositories (disposable fixtures, probes). Enabling the Writer on a registered
  repository (e.g. ShopFlow) requires a separate owner approval and is not enabled in Phase B.
- No-write Claude runs (Reviewer, status review) never start inside a git repository.
"""
from __future__ import annotations
import os
from pathlib import Path
from typing import Iterable

from .config import JARVIS_ROOT, LOGS_DIR, SANDBOX_DIR, STATE_DIR

PHASE = "B"


class GuardViolation(RuntimeError):
    pass


def assert_storage_not_onedrive() -> None:
    for p in (JARVIS_ROOT, STATE_DIR, LOGS_DIR, SANDBOX_DIR):
        if "onedrive" in str(p.resolve()).lower():
            raise GuardViolation(f"Storage path is under OneDrive: {p}")


def _norm(p: Path) -> str:
    return os.path.normcase(str(p.resolve()))


def assert_no_git_ancestor(path: Path) -> None:
    """No-write Claude runs must not start inside any git repository: Claude Code would load that
    repository's status (and possibly instructions) into the session."""
    for p in [Path(path).resolve(), *Path(path).resolve().parents]:
        if (p / ".git").exists():
            raise GuardViolation(f"{path} is inside the git repository {p}")


def assert_outside_registered_repos(cwd: Path, repo_paths: Iterable[Path]) -> None:
    """Refuse a Claude Code working directory equal to or inside any registered target repo."""
    c = _norm(cwd)
    for repo in repo_paths:
        r = _norm(repo)
        if c == r or c.startswith(r.rstrip("\\/") + os.sep):
            raise GuardViolation(f"Claude Code run refused inside registered repository: {repo}")
