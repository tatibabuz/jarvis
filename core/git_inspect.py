"""Read-only Git inspection for any registered project repo.

This module NEVER writes to the target repository.
All commands are read-only: log, status, diff --stat, rev-parse.
subprocess is used directly (no gitpython dependency).
"""
from __future__ import annotations
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .procs import NO_WINDOW


@dataclass
class GitStatus:
    head_sha: str
    head_short: str
    head_message: str
    author: str
    branch: str
    is_clean: bool
    untracked: list[str]
    modified: list[str]
    staged: list[str]
    recent_log: list[dict]   # [{sha, short, msg, author, date}]
    diff_stat: str            # --stat of HEAD vs HEAD~1


def _git(repo_path: Path, *args: str, timeout: int = 30) -> str:
    """Run a git read-only command; raise RuntimeError on failure."""
    result = subprocess.run(
        ["git"] + list(args),
        cwd=repo_path,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=NO_WINDOW,
        # No shell=True: prevents injection via path or arguments
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


def inspect_repo(repo_path: Path) -> GitStatus:
    """Capture read-only snapshot of repository state."""
    if not repo_path.exists():
        raise FileNotFoundError(f"Repo path not found: {repo_path}")

    head_sha   = _git(repo_path, "rev-parse", "HEAD")
    head_short = head_sha[:12]
    head_msg   = _git(repo_path, "log", "-1", "--format=%s")
    author     = _git(repo_path, "log", "-1", "--format=%an")
    branch     = _git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")

    status_raw = _git(repo_path, "status", "--porcelain")
    untracked, modified, staged = [], [], []
    for line in status_raw.splitlines():
        xy, fname = line[:2], line[3:]
        if xy == "??":
            untracked.append(fname)
            continue
        if xy[0] in "MDARC":
            staged.append(fname)
        if xy[1] in "MDA":
            modified.append(fname)

    # Recent log (last 8 commits)
    log_fmt = "%H|%s|%an|%ad"
    log_raw  = _git(repo_path, "log", "--format=" + log_fmt, "--date=short", "-8")
    recent_log = []
    for line in log_raw.splitlines():
        parts = line.split("|", 3)
        if len(parts) == 4:
            sha, msg, an, ad = parts
            recent_log.append({"sha": sha, "short": sha[:12], "msg": msg, "author": an, "date": ad})

    # Diff stat vs parent (best-effort; may fail on first commit)
    try:
        diff_stat = _git(repo_path, "diff", "--stat", "HEAD~1", "HEAD")
    except RuntimeError:
        diff_stat = "(no parent commit)"

    return GitStatus(
        head_sha=head_sha,
        head_short=head_short,
        head_message=head_msg,
        author=author,
        branch=branch,
        is_clean=not bool(status_raw),
        untracked=untracked,
        modified=modified,
        staged=staged,
        recent_log=recent_log,
        diff_stat=diff_stat,
    )


def format_for_review(status: GitStatus, last_accepted_commit: str, current_task: str) -> str:
    """Format GitStatus as a clean string for the Claude status review (no secrets)."""
    lines = [
        f"Branch: {status.branch}",
        f"HEAD: {status.head_short}  \"{status.head_message}\"  ({status.author})",
        f"Clean working tree: {status.is_clean}",
        f"Last accepted commit: {last_accepted_commit[:12] if last_accepted_commit else 'unknown'}",
        f"Current task: {current_task}",
        "",
        "Recent commits:",
    ]
    for c in status.recent_log:
        marker = " ← last accepted" if last_accepted_commit and c["sha"].startswith(last_accepted_commit[:7]) else ""
        lines.append(f"  {c['short']} [{c['date']}] {c['msg']}{marker}")

    if not status.is_clean:
        if status.staged:
            lines.append(f"\nStaged changes: {', '.join(status.staged[:5])}")
        if status.modified:
            lines.append(f"Unstaged changes: {', '.join(status.modified[:5])}")
        if status.untracked:
            lines.append(f"Untracked files: {', '.join(status.untracked[:5])}")

    if status.diff_stat:
        lines.append(f"\nDiff stat (HEAD vs HEAD~1):\n{status.diff_stat[:800]}")

    return "\n".join(lines)
