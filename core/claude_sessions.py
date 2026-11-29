"""Read-only discovery of Claude Code sessions for a repository.

Phase A only lists session file names and timestamps under
~/.claude/projects/<encoded-repo-path>/. Session contents are never read
and no Claude process is started or attached.
"""
from __future__ import annotations
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .procs import NO_WINDOW

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass
class SessionInfo:
    session_id: str
    modified_at: str
    size_bytes: int


def encode_project_dir(repo_path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(repo_path.resolve()))


def list_sessions(repo_path: Path, limit: int = 5, root: Path = CLAUDE_PROJECTS) -> list[SessionInfo]:
    folder = root / encode_project_dir(repo_path)
    if not folder.is_dir():
        return []
    files = [f for f in folder.glob("*.jsonl") if _UUID.match(f.stem)]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return [
        SessionInfo(
            session_id=f.stem,
            modified_at=datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).isoformat(),
            size_bytes=f.stat().st_size,
        )
        for f in files[:limit]
    ]


def running_claude_pids() -> list[int]:
    """PIDs of running Claude Code processes. Command lines are not captured (they may contain prompts)."""
    script = (
        "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'claude.exe' -or "
        "($_.Name -eq 'node.exe' -and $_.CommandLine -match '@anthropic-ai[\\\\/]claude-code') } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW,
        ).stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    return [int(x) for x in out.split() if x.strip().isdigit()]


def resume_command(repo_path: Path, session_id: str) -> str:
    return f'Set-Location "{repo_path}"; claude --resume {session_id}'
