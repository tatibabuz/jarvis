"""Path constants and validated project configuration."""
from __future__ import annotations
import json
import os
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field, field_validator

JARVIS_ROOT  = Path(__file__).resolve().parent.parent
STATE_DIR    = JARVIS_ROOT / "state"
LOGS_DIR     = JARVIS_ROOT / "logs"
PROJECTS_DIR = JARVIS_ROOT / "projects"
PROMPTS_DIR  = JARVIS_ROOT / "prompts"
CONFIG_DIR   = JARVIS_ROOT / "config"
RUNS_DIR     = STATE_DIR / "runs"      # per-run Claude Code evidence (Phase B)
# Working directories of no-write Claude runs (Reviewer snapshots, status reviews). Deliberately
# outside every git repository (incl. Jarvis's own) so Claude Code injects no repository context.
SANDBOX_DIR  = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Jarvis" / "sandbox"


class ReviewSettings(BaseModel):
    """Claude status review (Phase A `review` command). Subscription quota only; no API billing."""
    profile: str = "primary"          # name in config/claude_profiles.json
    model: Optional[str] = None       # None = the profile's default model
    timeout_s: int = 600


class ContextSources(BaseModel):
    """Where a project keeps its canonical plan and records. All optional (G5): a project without a
    build plan still gets inspected; missing sources are reported, never invented."""
    build_plan: Optional[str] = None
    task_heading_prefix: str = "## "
    adr_index: Optional[str] = None
    issue_log: Optional[str] = None
    issue_log_tail_chars: int = 12_000
    max_section_chars: int = 16_000


class ProjectConfig(BaseModel):
    """Generic per-project configuration (G5). Nothing here is specific to one project."""
    id: str
    display_name: str
    repo_path: Path
    current_task: Optional[str] = None
    last_accepted_commit: Optional[str] = None
    authorized_tasks: list[str] = Field(default_factory=list)
    pending_human_decisions: list[str] = Field(default_factory=list)
    protected_files: list[str] = Field(default_factory=list)
    context: ContextSources = Field(default_factory=ContextSources)
    review: ReviewSettings = Field(default_factory=ReviewSettings)
    default_writer: Optional[str] = None       # Claude profile names (config/claude_profiles.json)
    default_reviewer: Optional[str] = None
    # argv lists Jarvis runs for a remote (Telegram) task request that names no test command
    default_test_commands: list[list[str]] = Field(default_factory=list)
    # optional subset run after every turn; the full default_test_commands run once before acceptance
    quick_test_commands: list[list[str]] = Field(default_factory=list)
    # architecture-level areas beyond core/design.DEFAULT_ARCHITECTURE_PATHS: changing them needs the task card or
    # a recorded owner decision (owner requirement 2026-10-23: design decisions belong to the owner)
    architecture_paths: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _id_format(cls, v: str) -> str:
        if not v.replace("-", "").isalnum() or v.lower() != v:
            raise ValueError("id must be lowercase letters, digits and dashes")
        return v

    @property
    def context_dir(self) -> Path:
        return PROJECTS_DIR / self.id / "context"


def load_project_config(project_id: str, projects_dir: Path = PROJECTS_DIR) -> ProjectConfig:
    config_file = projects_dir / project_id / "config.json"
    if not config_file.exists():
        raise FileNotFoundError(f"Proje config bulunamadı: {config_file}")
    return ProjectConfig.model_validate(json.loads(config_file.read_text(encoding="utf-8")))


def list_project_ids(projects_dir: Path = PROJECTS_DIR) -> list[str]:
    """Registered (configured) projects. Archived configs of deregistered projects live under
    projects/_deregistered/ and are not listed."""
    return sorted(p.parent.name for p in projects_dir.glob("*/config.json") if not p.parent.name.startswith("_"))
