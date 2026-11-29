"""Phase C7 / G3: create a NEW software project — only on the owner's explicit request
(`jarvis.py project-create`) and only after a HIGH-risk approval `create_project`. Never automatic:
no scheduler, task range, Telegram command or Claude run can request or perform it.

Request (propose_create): validates everything up front and changes nothing on disk —
  - the project id is new (no config, no active registration) and well-formed;
  - the target directory does NOT exist yet, its parent does, and it is outside Jarvis, outside every
    registered repository and outside any git repository (no nesting, no takeover of existing files);
  - the owner's own git identity is configured (the initial commit is the owner's, not Jarvis's).
The approval binds the id, the exact path and the exact scaffold content.

Apply (after the approval, via tick / telegram-poll / project-apply): re-checks every precondition,
then creates the directory with a neutral scaffold (README.md, .gitignore, docs/PLAN.md marked
BLOCKED_PENDING_HUMAN; no instruction files, no dependencies, no remote), `git init`, one initial
commit, and registers the project through the C5 registry (config from templates/, handoff
contract, instruction review of the — empty — instruction set). The Writer is NOT enabled: that stays
a separate high-risk `enable_writer` approval. Nothing is pushed.

Failure/recovery: the directory did not exist before, so if any step fails Jarvis removes only what
it created in it and nothing else; the approval is marked FAILED and the owner is told. A crash
mid-way is reconciled the same way on the next apply (pending creation whose directory exists but is
not a completed registration is reported, never reused or deleted silently).
"""
from __future__ import annotations
import hashlib
import json
import os
import shutil
import subprocess
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import approvals
from . import instructions as ins
from .audit import log_event
from .config import JARVIS_ROOT, PROJECTS_DIR, ProjectConfig, list_project_ids
from .db import transaction
from .procs import NO_WINDOW
from .telegram import TelegramNotifier

CREATE_OPERATION = "create_project"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def scaffold(project: str, display_name: str) -> dict[str, str]:
    """Neutral starting files. Deliberately no CLAUDE.md/AGENTS.md/.claude: instructions are the owner's."""
    return {
        "README.md": f"# {display_name}\n\nCreated by Jarvis on the owner's explicit, approved request "
                     f"(project id `{project}`).\n",
        ".gitignore": "__pycache__/\n*.pyc\n.venv/\nnode_modules/\n.env\n.env.*\n",
        "docs/PLAN.md": f"# {display_name} — plan\n\nBLOCKED_PENDING_HUMAN: the owner defines the canonical tasks, "
                        "acceptance criteria and architecture. Jarvis does not invent them.\n",
    }


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:16]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120, creationflags=NO_WINDOW)


def owner_identity() -> Optional[tuple[str, str]]:
    name = _git(Path.home(), "config", "--global", "--get", "user.name").stdout.strip()
    email = _git(Path.home(), "config", "--global", "--get", "user.email").stdout.strip()
    return (name, email) if name and email else None


def path_problems(target: Path, projects_dir: Path) -> list[str]:
    from .projects import _inside, registered_repos
    problems = []
    t = Path(target).resolve()
    if t.exists():
        problems.append(f"{t} already exists; a new project needs a new directory (existing files are never taken over)")
    if not t.parent.is_dir():
        problems.append(f"parent directory {t.parent} does not exist")
    if _inside(t, JARVIS_ROOT) or _inside(JARVIS_ROOT, t):
        problems.append("the project cannot live inside Jarvis")
    for pid, repo in registered_repos(projects_dir).items():
        if _inside(t, repo) or _inside(repo, t):
            problems.append(f"overlaps registered project {pid}: {repo}")
    for p in [t.parent, *t.parent.parents]:
        if (p / ".git").exists():
            problems.append(f"inside the git repository {p}")
            break
    return problems


def propose_create(conn: sqlite3.Connection, project: str, target: Path, display_name: str,
                   notifier: Optional[TelegramNotifier] = None, projects_dir: Path = PROJECTS_DIR,
                   ttl_s: int = 3600) -> tuple[str, str]:
    from .projects import ProjectError, registry_row
    ProjectConfig(id=project, display_name=display_name, repo_path=target)       # id format
    target = Path(target).resolve()
    if project in list_project_ids(projects_dir):
        raise ProjectError(f"project {project} already exists in Jarvis")
    row = registry_row(conn, project)
    if row is not None and row["status"] == "REGISTERED":
        raise ProjectError(f"project {project} is already registered")
    problems = path_problems(target, projects_dir)
    if owner_identity() is None:
        problems.append("the owner's git identity (user.name/user.email) is not configured")
    if problems:
        raise ProjectError("; ".join(problems))
    files = scaffold(project, display_name)
    scope = f"create:{project}:{hashlib.sha256(str(target).lower().encode()).hexdigest()[:16]}:{_digest(files)}"
    aid, nonce = approvals.create(
        conn, project, CREATE_OPERATION, scope,
        reason_tr=f"Yeni proje oluştur: {display_name} ({project}) — {target}",
        consequences_tr=("Yeni bir dizin, git deposu ve ilk commit oluşturulur, proje Jarvis'e kaydedilir. Uzak depo, "
                         "push, bağımlılık kurulumu yok; Writer etkinleşmez (ayrı yüksek riskli onay gerekir)."),
        risk="high", ttl_s=ttl_s)
    payload = {"display_name": display_name, "repo_path": str(target), "protected_files": [], "create": True,
               "files": sorted(files)}
    now = _now()
    with transaction(conn):
        conn.execute("INSERT INTO project_registry(project_id, repo_path, status, approval_id, created_at, updated_at, "
                     "note) VALUES (?, ?, 'PENDING', ?, ?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET "
                     "repo_path = excluded.repo_path, status = 'PENDING', approval_id = excluded.approval_id, "
                     "updated_at = excluded.updated_at, note = excluded.note",
                     (project, str(target), aid, now, now, json.dumps(payload, ensure_ascii=False)))
        log_event(conn, "project_create_requested", project, {"path": str(target), "approval_id": aid,
                                                              "files": sorted(files)})
    if notifier:
        notifier.send_approval(conn, aid, nonce, "Jarvis · yeni proje (YÜKSEK RİSK)", [
            f"Dizin: {target} (şu an yok; oluşturulacak)", f"Dosyalar: {', '.join(sorted(files))}",
            f"İlk commit: {owner_identity()[0]} adına (yerel)", "Writer etkinleşmez. Onay tek kullanımlıktır."])
    return aid, nonce


def apply_create(conn: sqlite3.Connection, a: sqlite3.Row, projects_dir: Path) -> str:
    """Called by projects.apply_approved for an APPROVED create_project approval."""
    from .projects import ProjectError, _write_config, registry_row
    project, scope = a["project"], a["scope"]
    row = registry_row(conn, project)
    if row is None or row["status"] != "PENDING" or row["approval_id"] != a["approval_id"]:
        raise ProjectError("no matching pending project creation")
    payload = json.loads(row["note"])
    target = Path(payload["repo_path"])
    files = scaffold(project, payload["display_name"])
    if f"create:{project}:{hashlib.sha256(str(target).lower().encode()).hexdigest()[:16]}:{_digest(files)}" != scope:
        raise ProjectError("the request no longer matches the approval")
    if project in list_project_ids(projects_dir):
        raise ProjectError(f"project {project} already exists in Jarvis")
    problems = path_problems(target, projects_dir)          # re-checked now: the world may have changed
    ident = owner_identity()
    if ident is None:
        problems.append("the owner's git identity is not configured")
    if problems:
        raise ProjectError("; ".join(problems))
    approvals.consume(conn, a["approval_id"], CREATE_OPERATION, scope)
    created_cfg = projects_dir / project
    owned: list[Path] = [] if created_cfg.exists() else [created_cfg]   # remove only what Jarvis creates
    try:
        target.mkdir()                                       # fails if it appeared meanwhile: never take over
        owned.append(target)
        for rel, text in files.items():
            p = target / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        for args in (("init", "-q", "-b", "main"), ("add", "--", *sorted(files)),
                     ("commit", "-q", "-m", f"Initial scaffold for {payload['display_name']}\n\n"
                                            f"Jarvis-Create: {a['approval_id']}")):
            r = _git(target, *args)
            if r.returncode != 0:
                raise ProjectError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
        head = _git(target, "rev-parse", "HEAD").stdout.strip()
        _write_config(project, payload, projects_dir)
        res = ins.record_review(conn, project, target, ins.discover(target), a["approval_id"], a["answered_by"] or "owner")
        with transaction(conn):
            conn.execute("UPDATE project_registry SET status = 'REGISTERED', updated_at = ? WHERE project_id = ?",
                         (_now(), project))
            log_event(conn, "project_created", project, {"path": str(target), "initial_commit": head,
                                                          "approval_id": a["approval_id"], "instructions": res})
        return f"oluşturuldu ve kaydedildi: {target} (ilk commit {head[:12]}; Writer kapalı)"
    except Exception as e:  # noqa: BLE001 - undo only what Jarvis itself just created, then report
        _cleanup(owned)
        with transaction(conn):
            conn.execute("UPDATE project_registry SET status = 'FAILED', updated_at = ?, note = ? WHERE project_id = ?",
                         (_now(), json.dumps({**payload, "error": str(e)[:300]}), project))
            log_event(conn, "project_create_failed", project, {"path": str(target), "error": str(e)[:300]})
        raise ProjectError(f"creation failed and was rolled back: {e}") from e


def interrupted(conn: sqlite3.Connection) -> list[dict]:
    """Creations whose approval was used but which never completed (e.g. Jarvis was killed mid-way).
    Reported to the owner; the directory is neither reused nor deleted automatically."""
    out = []
    for r in conn.execute("SELECT r.*, a.status AS approval FROM project_registry r JOIN approvals a "
                          "ON a.approval_id = r.approval_id WHERE r.status = 'PENDING' AND a.operation = ? "
                          "AND a.status = 'USED'", (CREATE_OPERATION,)):
        out.append({"project": r["project_id"], "path": r["repo_path"], "exists": Path(r["repo_path"]).exists()})
    return out


def _cleanup(owned: list[Path]) -> None:
    def writable(func, path, _exc):            # git object files are read-only on Windows
        os.chmod(path, 0o666)
        func(path)
    for d in owned:
        if d.exists():
            shutil.rmtree(d, onexc=writable)
