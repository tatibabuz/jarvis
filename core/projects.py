"""Phase C5 / G1: project registry — register, list, select, deregister existing repositories, and
the per-project gate that decides whether the Writer may work in a registered repository.

Every state-changing operation is an owner approval (Telegram button or `jarvis.py approve`), bound
to an exact scope, single-use; it is applied by apply_approved() after the approval is answered:
  register_project      elevated  scope register:<id>:<repo sha>:<instruction-files digest>
  approve_instructions  elevated  scope instructions:<id>:<digest>
  deregister_project    elevated  scope deregister:<id>
  enable_writer         high      scope writer:<id>:<digest>
  close_security_gate   high      scope gate:<gate>
  create_project        high      scope create:<id>:<path>:<scaffold>   (Phase C7, core/project_create.py)
Registration never enables the Writer. Deregistration never deletes or touches project files: the
Jarvis config is archived under projects/_deregistered/ and the history stays in the database.

Writer gate for a registered repository (all must hold, re-checked at propose AND run time):
  1. the project was registered through an approved registration (a config file alone is not enough);
  2. the owner enabled the Writer for this project (high-risk approval);
  3. security gate F-B1 is CLOSED by the owner (high-risk approval);
  4. every instruction file in the repository is owner-approved, unchanged, not revoked and clean
     (core/instructions.py).
Until then Claude Code is refused inside registered repositories (core/guards.py), as before.
"""
from __future__ import annotations
import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import approvals
from . import instructions as ins
from .audit import log_event
from .config import JARVIS_ROOT, PROJECTS_DIR, ProjectConfig, list_project_ids, load_project_config
from .db import transaction
from .ownership import OwnershipState as O
from .state import ProjectState
from .telegram import TelegramNotifier

TEMPLATES_DIR = JARVIS_ROOT / "templates"
OPERATIONS = ("create_project", "register_project", "approve_instructions", "deregister_project", "enable_writer",
              "close_security_gate")
SECURITY_GATES = ("F-B1",)
SELECTED_KEY = "selected_project"


class ProjectError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(p: Path) -> str:
    return os.path.normcase(str(Path(p).resolve()))


def _inside(child: Path, parent: Path) -> bool:
    c, r = _norm(child), _norm(parent)
    return c == r or c.startswith(r.rstrip("\\/") + os.sep)


def _repo_sha(repo: Path) -> str:
    return hashlib.sha256(_norm(repo).encode()).hexdigest()[:16]


def registry_row(conn: sqlite3.Connection, project: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM project_registry WHERE project_id = ?", (project,)).fetchone()


def registered_repos(projects_dir: Path = PROJECTS_DIR) -> dict[str, Path]:
    return {pid: load_project_config(pid, projects_dir).repo_path for pid in list_project_ids(projects_dir)}


def owning_project(workspace: Path, projects_dir: Path = PROJECTS_DIR) -> Optional[str]:
    for pid, repo in registered_repos(projects_dir).items():
        if _inside(workspace, repo):
            return pid
    return None


def gate_status(conn: sqlite3.Connection, gate: str) -> str:
    row = conn.execute("SELECT status FROM security_gates WHERE gate = ?", (gate,)).fetchone()
    return row["status"] if row else "OPEN"


# ---------------------------------------------------------------- selection / listing

def select(conn: sqlite3.Connection, project: str, projects_dir: Path = PROJECTS_DIR) -> None:
    if project not in list_project_ids(projects_dir):
        raise ProjectError(f"unknown project {project}")
    with transaction(conn):
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (SELECTED_KEY, project))
        log_event(conn, "project_selected", project, {})


def selected(conn: sqlite3.Connection, projects_dir: Path = PROJECTS_DIR) -> Optional[str]:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (SELECTED_KEY,)).fetchone()
    return row["value"] if row and row["value"] in list_project_ids(projects_dir) else None


def resolve(conn: sqlite3.Connection, project: Optional[str], projects_dir: Path = PROJECTS_DIR) -> str:
    """An explicit project, else the selected one. Never guesses between several projects."""
    pid = project or selected(conn, projects_dir)
    if not pid:
        ids = list_project_ids(projects_dir)
        if len(ids) == 1:
            return ids[0]
        raise ProjectError("no project given and none selected (jarvis.py project-select <id>)")
    if pid not in list_project_ids(projects_dir):
        raise ProjectError(f"unknown project {pid}")
    return pid


@dataclass
class ProjectInfo:
    project_id: str
    display_name: str
    repo_path: str
    registration: str          # REGISTERED | LEGACY (config without approved registration)
    ownership: str
    writer_enabled: bool
    writer_gate: list[str]     # empty = Writer allowed
    selected: bool


def list_projects(conn: sqlite3.Connection, projects_dir: Path = PROJECTS_DIR) -> list[ProjectInfo]:
    sel = selected(conn, projects_dir)
    out = []
    for pid in list_project_ids(projects_dir):
        cfg = load_project_config(pid, projects_dir)
        row = registry_row(conn, pid)
        reg = row["status"] if row and row["status"] == "REGISTERED" else "LEGACY"
        out.append(ProjectInfo(pid, cfg.display_name, str(cfg.repo_path), reg,
                               ProjectState.load(conn, pid).ownership.value,
                               bool(row and row["writer_enabled"]), writer_gate(conn, pid, projects_dir), pid == sel))
    return out


# ---------------------------------------------------------------- writer gate

def writer_gate(conn: sqlite3.Connection, project: str, projects_dir: Path = PROJECTS_DIR,
                check_writer_enabled: bool = True) -> list[str]:
    """Problems that keep the Writer out of this registered project. Empty list = allowed."""
    problems = []
    row = registry_row(conn, project)
    if row is None or row["status"] != "REGISTERED":
        problems.append("not registered through an approved registration (jarvis.py project-register)")
    elif check_writer_enabled and not row["writer_enabled"]:
        problems.append("Writer not enabled by the owner for this project (jarvis.py project-writer-enable)")
    for gate in SECURITY_GATES:
        if gate_status(conn, gate) != "CLOSED":
            problems.append(f"security gate {gate} is not closed by the owner")
    try:
        repo = load_project_config(project, projects_dir).repo_path
    except FileNotFoundError:
        return problems + ["project config missing"]
    if row is not None and _norm(Path(row["repo_path"])) != _norm(repo):
        problems.append("config repo_path differs from the registered repository")
    st = ins.evaluate(conn, project, repo)
    if st.needs_review:
        problems.append(f"instruction files need owner review: {st.needs_review[:5]}")
    return problems


# ---------------------------------------------------------------- proposals

def _instruction_lines(repo: Path, files: dict[str, str]) -> list[str]:
    if not files:
        return ["Talimat dosyası: yok"]
    lines = [f"Talimat dosyaları ({len(files)}): Writer bunları kendisi yüklemez; onaylı ve temiz olanlar "
             "kapsamın altında yönerge olarak verilir."]
    for rel in list(files)[:12]:
        f = ins.scan_file(repo, rel)
        lines.append(f"• {rel} ({ins.kind_of(rel)}) " + (f"BULGU: {', '.join(f[:2])}" if f else "temiz"))
    return lines


def _send(notifier: Optional[TelegramNotifier], conn, approval_id, nonce, title, lines):
    if notifier:
        notifier.send_approval(conn, approval_id, nonce, title, lines)


def propose_register(conn: sqlite3.Connection, project: str, repo: Path, display_name: str,
                     protected_files: Optional[list[str]] = None, notifier: Optional[TelegramNotifier] = None,
                     projects_dir: Path = PROJECTS_DIR, ttl_s: int = 3600):
    ProjectConfig(id=project, display_name=display_name, repo_path=repo)        # validates the id format
    repo = Path(repo).resolve()
    if not (repo / ".git").exists():
        raise ProjectError(f"{repo} is not the root of a git repository")
    if _inside(repo, JARVIS_ROOT) or _inside(JARVIS_ROOT, repo):
        raise ProjectError("Jarvis itself cannot be registered as a target project")
    existing = load_project_config(project, projects_dir) if project in list_project_ids(projects_dir) else None
    if existing is not None and _norm(existing.repo_path) != _norm(repo):
        raise ProjectError(f"project {project} is configured for another repository: {existing.repo_path}")
    row = registry_row(conn, project)
    if row is not None and row["status"] == "REGISTERED":
        raise ProjectError(f"project {project} is already registered")
    for pid, other in registered_repos(projects_dir).items():
        if pid != project and (_inside(repo, other) or _inside(other, repo)):
            raise ProjectError(f"repository overlaps registered project {pid}: {other}")
    files = ins.discover(repo)
    dig = ins.digest(files)
    payload = {"display_name": display_name, "repo_path": str(repo),
               "protected_files": protected_files if protected_files is not None else
               (existing.protected_files if existing else []), "adopt_existing_config": existing is not None,
               "instruction_files": files}
    now = _now()
    approval_id, nonce = approvals.create(
        conn, project, "register_project", f"register:{project}:{_repo_sha(repo)}:{dig}",
        reason_tr=f"{display_name} ({project}) projesini Jarvis'e kaydet: {repo}",
        consequences_tr=("Jarvis projeyi listeler, inceler ve görev önerebilir. Writer etkinleşmez; dosyalara dokunulmaz. "
                         "Listelenen talimat dosyaları bu hash'leriyle gözden geçirilmiş sayılır."),
        risk="elevated", ttl_s=ttl_s)
    with transaction(conn):
        conn.execute("INSERT INTO project_registry(project_id, repo_path, status, approval_id, created_at, updated_at, "
                     "note) VALUES (?, ?, 'PENDING', ?, ?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET "
                     "repo_path = excluded.repo_path, status = 'PENDING', approval_id = excluded.approval_id, "
                     "updated_at = excluded.updated_at, note = excluded.note",
                     (project, str(repo), approval_id, now, now, json.dumps(payload, ensure_ascii=False)))
    _send(notifier, conn, approval_id, nonce, "Jarvis · proje kaydı", [
        f"Proje: {project} — {display_name}", f"Depo: {repo}",
        f"Korumalı dosyalar: {', '.join(payload['protected_files']) or '-'}",
        *(["Mevcut yapılandırma benimsenecek (üzerine yazılmaz)."] if existing else []),
        *_instruction_lines(repo, files), "Kayıt Writer'ı etkinleştirmez. Onay tek kullanımlıktır."])
    return approval_id, nonce


def propose_instructions(conn: sqlite3.Connection, project: str, notifier: Optional[TelegramNotifier] = None,
                         projects_dir: Path = PROJECTS_DIR, ttl_s: int = 3600):
    row = registry_row(conn, project)
    if row is None or row["status"] != "REGISTERED":
        raise ProjectError(f"project {project} is not registered")
    repo = load_project_config(project, projects_dir).repo_path
    files = ins.discover(repo)
    st = ins.evaluate(conn, project, repo)
    approval_id, nonce = approvals.create(
        conn, project, "approve_instructions", f"instructions:{project}:{ins.digest(files)}",
        reason_tr=f"{project}: depo talimat dosyalarını gözden geçirilmiş olarak işaretle",
        consequences_tr=("Temiz dosyalar Writer'a kapsamın altında yönerge olarak verilir; bulgu içerenler verilmez. "
                         "Talimatlar yetkiyi, kapsamı veya izinleri değiştiremez."), risk="elevated", ttl_s=ttl_s)
    _send(notifier, conn, approval_id, nonce, "Jarvis · talimat dosyası incelemesi", [
        f"Proje: {project}", f"İnceleme gereken: {', '.join(st.needs_review) or '-'}",
        *_instruction_lines(repo, files), "Onay tek kullanımlıktır."])
    return approval_id, nonce


def propose_deregister(conn: sqlite3.Connection, project: str, notifier: Optional[TelegramNotifier] = None,
                       projects_dir: Path = PROJECTS_DIR, ttl_s: int = 3600):
    if project not in list_project_ids(projects_dir):
        raise ProjectError(f"unknown project {project}")
    problems = _deregister_blockers(conn, project, projects_dir)
    if problems:
        raise ProjectError("cannot deregister now: " + "; ".join(problems))
    cfg = load_project_config(project, projects_dir)
    approval_id, nonce = approvals.create(
        conn, project, "deregister_project", f"deregister:{project}",
        reason_tr=f"{cfg.display_name} ({project}) projesinin Jarvis kaydını kaldır",
        consequences_tr=(f"Proje dosyaları ({cfg.repo_path}) silinmez ve değiştirilmez. Jarvis yapılandırması arşivlenir; "
                         "geçmiş kayıtlar korunur. Writer izni kalkar."), risk="elevated", ttl_s=ttl_s)
    _send(notifier, conn, approval_id, nonce, "Jarvis · proje kaydını kaldır", [
        f"Proje: {project} — {cfg.display_name}", f"Depo: {cfg.repo_path} (silinmez)", "Onay tek kullanımlıktır."])
    return approval_id, nonce


def propose_enable_writer(conn: sqlite3.Connection, project: str, notifier: Optional[TelegramNotifier] = None,
                          projects_dir: Path = PROJECTS_DIR, ttl_s: int = 3600):
    problems = writer_gate(conn, project, projects_dir, check_writer_enabled=False)
    if problems:
        raise ProjectError("Writer cannot be enabled yet: " + "; ".join(problems))
    repo = load_project_config(project, projects_dir).repo_path
    dig = ins.digest(ins.discover(repo))
    approval_id, nonce = approvals.create(
        conn, project, "enable_writer", f"writer:{project}:{dig}",
        reason_tr=f"{project} deposunda Claude Writer'ı etkinleştir",
        consequences_tr=("Onaylı her görev bu depoda dosya değiştirebilir (yalnız görev sözleşmesinin izin verdiği yollar). "
                         "Her görev yine ayrı onay ister; commit/push yapılmaz."), risk="high", ttl_s=ttl_s)
    _send(notifier, conn, approval_id, nonce, "Jarvis · Writer izni (YÜKSEK RİSK)", [
        f"Proje: {project}", f"Depo: {repo}", "Her görev ayrıca onay ister. Onay tek kullanımlıktır."])
    return approval_id, nonce


def propose_close_gate(conn: sqlite3.Connection, gate: str, evidence: list[str],
                       notifier: Optional[TelegramNotifier] = None, ttl_s: int = 3600):
    if gate not in SECURITY_GATES:
        raise ProjectError(f"unknown security gate {gate}")
    if gate_status(conn, gate) == "CLOSED":
        raise ProjectError(f"{gate} is already closed")
    approval_id, nonce = approvals.create(
        conn, "jarvis", "close_security_gate", f"gate:{gate}",
        reason_tr=f"Güvenlik bulgusu {gate} kapatılsın (belgelenmiş kalan sınırlarla)",
        consequences_tr="Kayıtlı projelerde Writer, proje bazlı ayrı onaylardan sonra etkinleştirilebilir.",
        risk="high", ttl_s=ttl_s)
    _send(notifier, conn, approval_id, nonce, f"Jarvis · {gate} kapatma (YÜKSEK RİSK)",
          [f"Bulgu: {gate}", *evidence[:10], "Onay tek kullanımlıktır."])
    return approval_id, nonce


# ---------------------------------------------------------------- apply

def _deregister_blockers(conn: sqlite3.Connection, project: str, projects_dir: Path) -> list[str]:
    from .continuation import live_runs_in
    problems = []
    owner = ProjectState.load(conn, project).ownership
    if owner not in (O.HUMAN_ACTIVE, O.HANDOFF_READY):
        problems.append(f"ownership is {owner.value}")
    repo = load_project_config(project, projects_dir).repo_path
    if conn.execute("SELECT 1 FROM workspace_locks WHERE workspace = ?", (_norm(repo),)).fetchone():
        problems.append("workspace lock held")
    if live_runs_in(conn, repo):
        problems.append("a Claude run is active in the repository")
    if conn.execute("SELECT 1 FROM task_runs WHERE project = ? AND status IN ('RUNNING', 'RETRY_READY', "
                    "'AWAITING_APPROVAL')", (project,)).fetchone():
        problems.append("a task run is running or awaiting approval")
    return problems


def _write_config(project: str, payload: dict, projects_dir: Path) -> Path:
    d = projects_dir / project
    (d / "context").mkdir(parents=True, exist_ok=True)
    cfg_file = d / "config.json"
    if not cfg_file.exists():
        tpl = json.loads((TEMPLATES_DIR / "project_config.json").read_text(encoding="utf-8"))
        tpl.update({"id": project, "display_name": payload["display_name"], "repo_path": payload["repo_path"],
                    "protected_files": payload["protected_files"]})
        ProjectConfig.model_validate(tpl)
        cfg_file.write_text(json.dumps(tpl, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    contract_doc = d / "context" / "HANDOFF_CONTRACT.md"
    if not contract_doc.exists():
        text = (TEMPLATES_DIR / "HANDOFF_CONTRACT.md").read_text(encoding="utf-8")
        contract_doc.write_text(text.replace("{{PROJECT_ID}}", project)
                                .replace("{{DISPLAY_NAME}}", payload["display_name"])
                                .replace("{{REPO_PATH}}", payload["repo_path"]), encoding="utf-8")
    return cfg_file


def apply_approved(conn: sqlite3.Connection, notifier: Optional[TelegramNotifier] = None,
                   projects_dir: Path = PROJECTS_DIR) -> list[str]:
    """Applies every answered (APPROVED) project/security approval exactly once. Each re-checks its
    preconditions at apply time; a changed world fails the operation instead of applying a stale one."""
    out = []
    rows = conn.execute(f"SELECT * FROM approvals WHERE status = 'APPROVED' AND operation IN "
                        f"({','.join('?' * len(OPERATIONS))}) ORDER BY created_at", OPERATIONS).fetchall()
    for a in rows:
        op, pid, scope = a["operation"], a["project"], a["scope"]
        try:
            msg = _apply(conn, a, projects_dir)
        except (ProjectError, approvals.ApprovalError, FileNotFoundError, ValueError) as e:
            msg = f"başarısız: {e}"
            with transaction(conn):
                conn.execute("UPDATE approvals SET status = 'FAILED' WHERE approval_id = ? AND status = 'APPROVED'",
                             (a["approval_id"],))
                log_event(conn, "project_operation_failed", pid, {"approval_id": a["approval_id"], "operation": op,
                                                                   "error": str(e)})
        out.append(f"{op} {pid}: {msg}")
        if notifier:
            notifier.send(conn, f"applied:{a['approval_id']}", "Jarvis · proje işlemi", [f"Proje: {pid}",
                                                                                         f"{op}: {msg}"])
    return out


def _apply(conn: sqlite3.Connection, a: sqlite3.Row, projects_dir: Path) -> str:
    op, pid, scope, actor = a["operation"], a["project"], a["scope"], a["answered_by"] or "owner"
    if op == "create_project":  # Phase C7 / G3 (core/project_create.py)
        from .project_create import apply_create
        return apply_create(conn, a, projects_dir)
    if op == "register_project":
        row = registry_row(conn, pid)
        if row is None or row["status"] != "PENDING" or row["approval_id"] != a["approval_id"]:
            raise ProjectError("no matching pending registration")
        payload = json.loads(row["note"])
        repo = Path(payload["repo_path"])
        files = ins.discover(repo)
        if f"register:{pid}:{_repo_sha(repo)}:{ins.digest(files)}" != scope:
            raise ProjectError("repository instruction files changed since the request; register again")
        approvals.consume(conn, a["approval_id"], op, scope)
        _write_config(pid, payload, projects_dir)
        res = ins.record_review(conn, pid, repo, files, a["approval_id"], actor)
        with transaction(conn):
            conn.execute("UPDATE project_registry SET status = 'REGISTERED', updated_at = ? WHERE project_id = ?",
                         (_now(), pid))
            log_event(conn, "project_registered", pid, {"repo_path": str(repo), "approval_id": a["approval_id"],
                                                         "instructions": res})
        return f"kaydedildi (talimat: {len(res['approved'])} onaylı, {len(res['flagged'])} bulgulu)"
    if op == "approve_instructions":
        repo = load_project_config(pid, projects_dir).repo_path
        files = ins.discover(repo)
        if f"instructions:{pid}:{ins.digest(files)}" != scope:
            raise ProjectError("instruction files changed since the request; request the review again")
        approvals.consume(conn, a["approval_id"], op, scope)
        res = ins.record_review(conn, pid, repo, files, a["approval_id"], actor)
        return f"talimatlar gözden geçirildi ({len(res['approved'])} onaylı, {len(res['flagged'])} bulgulu)"
    if op == "deregister_project":
        problems = _deregister_blockers(conn, pid, projects_dir)
        if problems:
            raise ProjectError("; ".join(problems))
        approvals.consume(conn, a["approval_id"], op, scope)
        src = projects_dir / pid
        dst = projects_dir / "_deregistered" / f"{pid}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))          # Jarvis's own config only; the repository is never touched
        with transaction(conn):
            now = _now()
            conn.execute("INSERT INTO project_registry(project_id, repo_path, status, approval_id, created_at, "
                         "updated_at) VALUES (?, ?, 'DEREGISTERED', ?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET "
                         "status = 'DEREGISTERED', writer_enabled = 0, updated_at = excluded.updated_at, "
                         "note = ?", (pid, "", a["approval_id"], now, now, f"config archived at {dst}"))
            conn.execute("DELETE FROM instruction_files WHERE project = ?", (pid,))
            conn.execute("DELETE FROM kv WHERE key = ? AND value = ?", (SELECTED_KEY, pid))
            log_event(conn, "project_deregistered", pid, {"archived_config": str(dst), "approval_id": a["approval_id"]})
        return f"kayıt kaldırıldı; yapılandırma arşivi: {dst.name} (proje dosyalarına dokunulmadı)"
    if op == "enable_writer":
        problems = writer_gate(conn, pid, projects_dir, check_writer_enabled=False)
        repo = load_project_config(pid, projects_dir).repo_path
        if f"writer:{pid}:{ins.digest(ins.discover(repo))}" != scope:
            problems.append("instruction files changed since the request")
        if problems:
            raise ProjectError("; ".join(problems))
        approvals.consume(conn, a["approval_id"], op, scope)
        with transaction(conn):
            conn.execute("UPDATE project_registry SET writer_enabled = 1, writer_approval = ?, updated_at = ? "
                         "WHERE project_id = ?", (a["approval_id"], _now(), pid))
            log_event(conn, "writer_enabled", pid, {"approval_id": a["approval_id"]})
        return "Writer etkin"
    if op == "close_security_gate":
        gate = scope.split(":", 1)[1]
        approvals.consume(conn, a["approval_id"], op, scope)
        with transaction(conn):
            conn.execute("INSERT INTO security_gates(gate, status, approval_id, decided_by, decided_at) VALUES "
                         "(?, 'CLOSED', ?, ?, ?) ON CONFLICT(gate) DO UPDATE SET status = 'CLOSED', "
                         "approval_id = excluded.approval_id, decided_by = excluded.decided_by, "
                         "decided_at = excluded.decided_at", (gate, a["approval_id"], actor, _now()))
            log_event(conn, "security_gate_closed", "jarvis", {"gate": gate, "approval_id": a["approval_id"]})
        return f"{gate} kapatıldı"
    raise ProjectError(f"unknown operation {op}")


def disable_writer(conn: sqlite3.Connection, project: str, actor: str) -> None:
    """Withdrawing permission is always allowed without an approval (it only reduces what Jarvis may do)."""
    with transaction(conn):
        conn.execute("UPDATE project_registry SET writer_enabled = 0, updated_at = ? WHERE project_id = ?",
                     (_now(), project))
        log_event(conn, "writer_disabled", project, {"actor": actor})
