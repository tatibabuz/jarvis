"""Phase C2: durable continuation packages and multi-profile task handoff.

A continuation package is the complete, verifiable state of an unfinished task. It lets the
owner continue the task under an explicitly selected Claude profile (for example after a usage
limit on the first account) WITHOUT moving any conversation between accounts.

Package contents (versioned, sha256 over canonical JSON, append-only in SQLite plus files):
- the task contract (and its hash) and the ORIGINAL baseline: HEAD, protected-file hashes and
  pre-existing untracked files;
- the git facts and the full diff against that baseline, re-collected by Jarvis, plus a sha256
  of every changed file. The continuation refuses to start unless the workspace still matches;
- a fresh Jarvis run of the required tests;
- the checkpoint history, every Reviewer verdict, and the remaining work. Remaining work comes
  from Jarvis/Reviewer facts; the Writer's own notes are kept separately as untrusted;
- the source Claude sessions, marked `transferable: false`. They are recorded for the audit
  trail only. A continuation always starts a FRESH session under the selected profile; a session
  ID never crosses accounts (the adapter also rejects any cross-profile resume).

Handoff rules:
- the source task must be terminal and continuable (PAUSED_LIMIT, INTERRUPTED, BLOCKED, FAILED),
  with no safety problem: protected files unchanged, HEAD at the baseline, no commits, no
  instruction-file change;
- the profiles are chosen explicitly. Both must be authenticated, pinned to their account, and
  not under a usage limit that Claude Code reported. Quota is never guessed;
- a new single-use approval (operation `continue_task`, scope bound to the package hash);
- no simultaneous writers: no live Claude run, no workspace lock, no recent interactive session.
"""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import approvals
from . import injection as inj
from .audit import log_event
from .claude_cli import ClaudeProfile, profile_availability
from .config import STATE_DIR
from .db import transaction
from . import activity
from .evidence import WorkspaceBaseline, collect, file_sha256, git_ro, protected_hashes
from .ownership import OwnershipState as O, can_transition
from .redact import redact
from .reviewer import instruction_files_changed
from .state import ProjectState, set_ownership
from .task_contract import TaskContract, load_contract
from .telegram import DETAILS, TelegramNotifier

PACKAGE_VERSION = 1
CONTINUE_OPERATION = "continue_task"
CONTINUABLE = {"PAUSED_LIMIT", "INTERRUPTED", "BLOCKED", "FAILED", "RETURNED"}
PACKAGES_DIR = STATE_DIR / "continuations"


class ContinuationError(RuntimeError):
    pass


@dataclass
class Package:
    package_id: str
    sha256: str
    data: dict[str, Any]

    @property
    def contract(self) -> TaskContract:
        return TaskContract.model_validate(self.data["contract"])

    @property
    def baseline(self) -> WorkspaceBaseline:
        return WorkspaceBaseline(**self.data["baseline"])

    @property
    def workspace(self) -> Path:
        return Path(self.data["workspace"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _raw_checkpoints(conn: sqlite3.Connection, task_run_id: str) -> list[dict[str, Any]]:
    return [{"stage": r["stage"], "ts": r["ts"], "data": json.loads(r["data"])} for r in conn.execute(
        "SELECT stage, ts, data FROM task_checkpoints WHERE task_run_id = ? ORDER BY id", (task_run_id,))]


def live_runs_in(conn: sqlite3.Connection, workspace: Path) -> list[str]:
    key = os.path.normcase(str(Path(workspace).resolve()))
    return [r["run_id"] for r in conn.execute("SELECT run_id, cwd FROM claude_runs WHERE status IN "
                                               "('STARTING', 'RUNNING')")
            if os.path.normcase(str(Path(r["cwd"]).resolve())) == key]


def _file_states(ws: Path, files: list[str]) -> dict[str, Optional[str]]:
    return {rel: file_sha256(ws / rel) for rel in files}


# ---------------------------------------------------------------- build

def build_package(conn: sqlite3.Connection, source_task_run_id: str, *, packages_dir: Path = PACKAGES_DIR,
                  test_timeout_s: int = 900) -> Package:
    row = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (source_task_run_id,)).fetchone()
    if row is None:
        raise ContinuationError(f"unknown task run {source_task_run_id}")
    if row["status"] not in CONTINUABLE:
        raise ContinuationError(f"task run is {row['status']}; only {sorted(CONTINUABLE)} can be continued")
    if row["kind"] == "verify":
        raise ContinuationError("a verification run is never continued by a Writer; ask for a new check instead")
    ws = Path(row["workspace"])
    if live_runs_in(conn, ws):
        raise ContinuationError("a Claude run is still active in this workspace; run `jarvis.py recover` first")
    contract = load_contract(conn, row["contract_sha256"])
    cps = _raw_checkpoints(conn, source_task_run_id)
    base_cp = next((c for c in reversed(cps) if c["stage"] == "BASELINE"), None)
    if base_cp is None:
        raise ContinuationError("the task never reached its baseline (nothing was changed); propose it again instead")
    base = WorkspaceBaseline.from_dict(base_cp["data"])

    with activity.during(conn, contract.project_id, "kaldığı yerden devam etmeden önce yapılanı kontrol ediyorum: "
                                                  "testleri çalıştırıyorum"):
        ev = collect(ws, contract, base, run_tests=True, test_timeout_s=test_timeout_s, quick=True)
    problems = []
    if ev.protected_changed:
        problems.append(f"protected files changed: {ev.protected_changed}")
    if ev.commits_since_baseline or ev.head != contract.baseline_commit:
        problems.append("HEAD is not at the approved baseline")
    if instruction_files_changed(contract, ev):
        problems.append(f"instruction files changed: {instruction_files_changed(contract, ev)}")
    if problems:
        raise ContinuationError("safety: " + "; ".join(problems) + " — the owner must resolve this first")

    reports = [c["data"].get("report") for c in cps if c["stage"] == "WRITER_DONE" and c["data"].get("report")]
    review_ids = [c["data"]["review_id"] for c in cps if c["stage"] == "REVIEW" and c["data"].get("review_id")]
    verdicts = []
    for rid in review_ids:
        v = conn.execute("SELECT * FROM review_verdicts WHERE review_id = ?", (rid,)).fetchone()
        if v:
            payload = json.loads(v["verdict_json"])
            verdicts.append({"review_id": rid, "profile": v["profile"], "decision": v["decision"],
                             "raw_decision": v["raw_decision"], "next_instruction": payload.get("next_instruction"),
                             "policy_notes": payload.get("policy_notes"),
                             "acceptance_checks": ((payload.get("verdict") or {}).get("acceptance_checks") or []),
                             "injection_final": (payload.get("injection") or {}).get("final")})
    last = verdicts[-1] if verdicts else None
    if last and last["acceptance_checks"]:
        open_criteria = [c["criterion"] for c in last["acceptance_checks"] if c.get("status") != "met"]
    else:
        open_criteria = list(contract.acceptance_criteria)  # nothing verified yet
    sessions = [{"role": r["role"], "profile": r["profile"], "session_id": r["session_id"], "transferable": False}
                for r in conn.execute("SELECT role, profile, session_id, started_at FROM claude_runs WHERE cwd = ? "
                                      "AND role = 'writer' ORDER BY started_at", (str(ws),))
                if r["started_at"] >= (row["runner_started_at"] or "")]

    untrusted = {"writer_reports": reports}
    pkg = _save(conn, packages_dir, source_task_run_id, row["project"], contract, ws, base, ev, untrusted, {
        "source": {"task_run_id": source_task_run_id, "status": row["status"], "stage": row["stage"],
                   "kind": row["kind"], "attempt": row["attempt"], "writer_profile": row["writer_profile"],
                   "reviewer_profile": row["reviewer_profile"], "detail": row["detail"]},
        "checkpoints": [{"stage": c["stage"], "ts": c["ts"]} for c in cps],
        "verdicts": verdicts,
        "remaining_work": {"open_criteria": open_criteria,
                           "last_correction": last["next_instruction"] if last and last["decision"] == "REVISE"
                           else None},
        "source_sessions": sessions})
    from .task_flow import checkpoint
    checkpoint(conn, source_task_run_id, "PACKAGED", {"package_id": pkg.package_id, "sha256": pkg.sha256})
    return pkg


def _save(conn: sqlite3.Connection, packages_dir: Path, source_id: str, project: str, contract: TaskContract,
          ws: Path, base: WorkspaceBaseline, ev, untrusted: dict, extra: dict[str, Any]) -> Package:
    """Writes and records a package (files + append-only row); `extra` holds the source-specific parts."""
    scan = inj.scan_json("writer_report", untrusted).extend(inj.scan_diff(ev.diff, contract.path_injection_fixture))
    package_id = uuid.uuid4().hex[:16]
    out_dir = packages_dir / package_id
    out_dir.mkdir(parents=True)
    (out_dir / "diff.patch").write_text(ev.diff, encoding="utf-8")
    for i, t in enumerate(ev.tests):
        (out_dir / f"test_{i}.txt").write_text(t.output_tail, encoding="utf-8")

    data = {
        "package_version": PACKAGE_VERSION, "package_id": package_id, "created_at": _now(),
        "project": project, "task_key": contract.key,
        "contract": contract.model_dump(), "contract_sha256": contract.sha256(),
        "workspace": str(ws), "baseline": base.to_dict(),
        "git": {"head": ev.head, "branch": ev.branch, "changed_files": ev.changed_files,
                "untracked_files": ev.untracked_files, "out_of_scope": ev.out_of_scope,
                "protected_changed": ev.protected_changed, "commits_since_baseline": ev.commits_since_baseline},
        "workspace_files": _file_states(ws, ev.changed_files),
        "diff_file": str(out_dir / "diff.patch"), "diff_sha256": hashlib.sha256(ev.diff.encode("utf-8")).hexdigest(),
        "diff_truncated": ev.diff_truncated,
        "tests": {"run_by": "jarvis", "passed": ev.tests_passed,
                  "results": [{"command": t.command, "exit_code": t.exit_code, "timed_out": t.timed_out,
                               "passed": t.passed, "duration_s": t.duration_s,
                               "output_file": str(out_dir / f"test_{i}.txt")} for i, t in enumerate(ev.tests)]},
        "untrusted": untrusted,
        "injection": scan.summary(),
        "rules": ["A continuation starts a fresh Claude session under the selected profile.",
                  "Source sessions are never resumed across profiles or accounts.",
                  "The workspace must still match workspace_files before the continuation starts.",
                  "Remaining work is defined by the contract and Jarvis/Reviewer evidence, not by the Writer's notes."],
        **extra,
    }
    sha = hashlib.sha256(_canonical(data).encode("utf-8")).hexdigest()
    (out_dir / "package.json").write_text(redact(json.dumps({**data, "sha256": sha}, indent=2, ensure_ascii=False)),
                                          encoding="utf-8")
    with transaction(conn):
        conn.execute("INSERT INTO continuation_packages(package_id, sha256, source_task_run_id, project, "
                     "package_version, data, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (package_id, sha, source_id, project, PACKAGE_VERSION, _canonical(data), data["created_at"]))
        log_event(conn, "continuation_package_built", project, {
            "package_id": package_id, "sha256": sha, "source_task_run_id": source_id,
            "changed_files": ev.changed_files, "tests_passed": ev.tests_passed,
            "injection_suspected": scan.suspected})
    return Package(package_id, sha, data)


def manual_baseline(ws: Path, contract: TaskContract, obs) -> WorkspaceBaseline:
    """The baseline of manual work: HEAD (commits the owner made stay the owner's history), protected files as they
    are (manual_problems() refuses if the manual work changed them), and only the untracked files that existed
    before the observed sessions as pre-existing. Every other uncommitted change is the manual work."""
    return WorkspaceBaseline(head=obs.head, protected=protected_hashes(ws, contract),
                             untracked={rel: file_sha256(ws / rel) for rel in obs.preexisting})


def foreign_commits(conn: sqlite3.Connection, contract: TaskContract, ws: Path) -> list[str]:
    """Commits after the task's start that the owner made for ANOTHER roadmap task (core/watch.py binds them):
    the work moved on, so this task's plan no longer describes it. The owner's commits of this task, and commits
    bound to no task, are part of the work."""
    shas = git_ro(ws, "rev-list", f"{contract.baseline_commit}..HEAD", check=False).split()
    if not shas:
        return []
    bound = {r["sha"]: r["task_id"] for r in conn.execute(
        f"SELECT sha, task_id FROM owner_commits WHERE project = ? AND state = 'LIVE' AND sha IN "
        f"({','.join('?' * len(shas))})", (contract.project_id, *shas))}
    return [f"{sha[:7]} ({bound[sha]})" for sha in shas if bound.get(sha) and bound[sha] != contract.task_id]


def manual_problems(contract: TaskContract, obs, ev, foreign: Optional[list[str]] = None) -> list[str]:
    """Why the manual changes cannot be handed over as this task (the owner decides; nothing is changed).
    `foreign`: commits of another task after the task's start (foreign_commits)."""
    problems = obs.safety() + [text for _, text in obs.wait_reasons()]
    if foreign:
        problems.append(f"after this task's start the owner committed another task's work ({', '.join(foreign)}): "
                        "Jarvis does not continue this task's plan on top of it")
    touched = [f for f in obs.work if contract.path_protected(f)]
    if touched:
        problems.append(f"protected files changed by the manual work: {touched}")
    if instruction_files_changed(contract, ev):
        problems.append(f"instruction files changed: {instruction_files_changed(contract, ev)}")
    if ev.out_of_scope:
        problems.append(f"changes outside {contract.key}'s scope ({', '.join(contract.allowed_paths)}): "
                        f"{ev.out_of_scope[:10]} — Jarvis cannot tell that they belong to this task")
    return problems


def build_manual_package(conn: sqlite3.Connection, contract: TaskContract, obs, *,
                         packages_dir: Path = PACKAGES_DIR, test_timeout_s: int = 900,
                         allow_empty: bool = False) -> Package:
    """A continuation package whose source is the owner's MANUAL Claude Code work (core/manual_work.py) instead of
    a Jarvis task run. Same rules as build_package: Jarvis re-collects the facts and runs the tests itself, the
    manual sessions are recorded as non-transferable, nothing in the workspace is changed. Nothing about progress
    is taken from the sessions: every acceptance criterion stays open until the Reviewer has checked it."""
    ws = Path(obs.repo)
    if live_runs_in(conn, ws):
        raise ContinuationError("a Jarvis Claude run is active in this workspace")
    base = manual_baseline(ws, contract, obs)
    with activity.during(conn, contract.project_id, "devralmadan önce senin işini kontrol ediyorum: testleri "
                                                  "çalıştırıyorum"):
        ev = collect(ws, contract, base, run_tests=True, test_timeout_s=test_timeout_s, quick=True)
    problems = manual_problems(contract, obs, ev, foreign_commits(conn, contract, ws))
    if problems:
        raise ContinuationError("; ".join(problems))
    if not ev.changed_files and not allow_empty:
        raise ContinuationError("there are no uncommitted manual changes to hand over")
    from .task_contract import store_contract
    store_contract(conn, contract)                   # the continuation run loads it by hash
    sessions = [{"role": "manual", "profile": s.profile, "session_id": s.session_id, "transferable": False,
                 "state": s.state, "last_turn": s.last_turn, "last_at": s.last_at, "edited_files": s.edited}
                for s in obs.sessions]
    return _save(conn, packages_dir, f"manual:{obs.project}", obs.project, contract, ws, base, ev,
                 {"writer_reports": []}, {
                     "source": {"task_run_id": None, "status": "MANUAL", "stage": None, "kind": "manual",
                                "attempt": 0,
                                "writer_profile": ", ".join(sorted({s.profile for s in obs.sessions})) or "unknown",
                                "reviewer_profile": None,
                                "detail": "owner's manual Claude Code work, observed read-only"},
                     "checkpoints": [], "verdicts": [],
                     "remaining_work": {"open_criteria": list(contract.acceptance_criteria), "last_correction": None},
                     "source_sessions": sessions,
                     "manual": {"origin": obs.origin, "unknown_origin": obs.unknown_origin,
                                "preexisting_untracked": obs.preexisting,
                                "commits_since_last_accepted": obs.commits_since_accepted,
                                "jarvis_commits": obs.jarvis_commits}})


def load_package(conn: sqlite3.Connection, package_id: str) -> Package:
    row = conn.execute("SELECT * FROM continuation_packages WHERE package_id = ?", (package_id,)).fetchone()
    if row is None:
        raise ContinuationError(f"unknown continuation package {package_id}")
    data = json.loads(row["data"])
    sha = hashlib.sha256(_canonical(data).encode("utf-8")).hexdigest()
    if sha != row["sha256"]:
        raise ContinuationError(f"continuation package {package_id} does not match its hash")
    diff = Path(data["diff_file"])
    if not diff.is_file() or hashlib.sha256(diff.read_text(encoding="utf-8").encode("utf-8")).hexdigest() \
            != data["diff_sha256"]:
        raise ContinuationError(f"continuation package {package_id}: diff file missing or altered")
    return Package(package_id, sha, data)


def verify_workspace(pkg: Package) -> list[str]:
    """Empty list = the workspace is exactly as packaged (same HEAD, same changed-file contents,
    nothing else changed, protected files unchanged)."""
    ws, contract = pkg.workspace, pkg.contract
    if not ws.is_dir():
        return ["workspace missing"]
    ev = collect(ws, contract, pkg.baseline, run_tests=False)
    problems = []
    if ev.head != pkg.data["git"]["head"]:
        problems.append("HEAD differs from the package")
    if ev.protected_changed:
        problems.append(f"protected files changed: {ev.protected_changed}")
    if sorted(ev.changed_files) != sorted(pkg.data["workspace_files"]):
        problems.append(f"changed-file set differs: now {ev.changed_files}")
    else:
        drift = [rel for rel, h in _file_states(ws, ev.changed_files).items() if h != pkg.data["workspace_files"][rel]]
        if drift:
            problems.append(f"files modified since the package was built: {drift}")
    return problems


def package_evidence(ws: Path, contract: TaskContract, start: WorkspaceBaseline, pkg: Package):
    """The evidence of the workspace with the package's own test results, when the package was built from exactly
    this work with the same test commands and nothing changed since (the tests write only ignored outputs): the
    same tests are not run twice in a row. None = run them."""
    from .evidence import MAX_TEST_OUTPUT_CHARS, TestResult, test_commands
    results = (pkg.data.get("tests") or {}).get("results") or []
    if not results or [r["command"] for r in results] != test_commands(contract, quick=True) \
            or verify_workspace(pkg):
        return None

    def tail(path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")[-MAX_TEST_OUTPUT_CHARS:]
        except OSError:
            return ""
    ev = collect(ws, contract, start, run_tests=False)
    ev.tests = [TestResult(r["command"], r["exit_code"], r["timed_out"], r["duration_s"], tail(r["output_file"]))
                for r in results]
    ev.tests_run = ev.tests_reused = True
    ev.tests_quick = bool(contract.quick_test_commands)
    return ev


def writer_brief(pkg: Package) -> str:
    """CONTINUATION block for the first Writer turn of the new session. Facts come from Jarvis and
    the Reviewer; the previous Writer's own notes are included only inside an untrusted envelope."""
    d = pkg.data
    facts = {"source_task_run": d["source"]["task_run_id"], "source_status": d["source"]["status"],
             "previous_writer_profile": d["source"]["writer_profile"],
             "changed_files_so_far": d["git"]["changed_files"], "jarvis_tests_passed": d["tests"]["passed"],
             "open_acceptance_criteria": d["remaining_work"]["open_criteria"],
             "last_reviewer_correction": d["remaining_work"]["last_correction"],
             "previous_verdicts": [v["decision"] for v in d["verdicts"]]}
    notes = [r.get("remaining_work") for r in d["untrusted"]["writer_reports"] if isinstance(r, dict)]
    if d["source"]["kind"] == "manual":
        facts["source"] = ("the owner's own manual Claude Code session(s); how far they got is NOT known — "
                           "judge it from the code, nothing is assumed done")
        facts["uncommitted_files_of_unknown_origin"] = d["manual"]["unknown_origin"]
    return ("This is a CONTINUATION of an unfinished task in a NEW session. The previous conversation is not "
            "available and must not be assumed. The workspace already contains the previous changes; inspect them "
            "with Read/Grep/git diff, keep what is correct, and finish only the open work. Jarvis facts:\n"
            f"{json.dumps(facts, indent=2, ensure_ascii=False)}\n"
            + inj.envelope("previous_writer_notes", json.dumps(notes, ensure_ascii=False)) + "\n")


# ---------------------------------------------------------------- propose

def propose_continuation(conn: sqlite3.Connection, package_id: str, writer: ClaudeProfile, reviewer: ClaudeProfile,
                         *, notifier: Optional[TelegramNotifier] = None, ttl_s: int = 3600, keep_wait: bool = False,
                         plain_lines: Optional[list[str]] = None, title: str = "Jarvis · devam onayı (profil geçişi)"):
    """`keep_wait`: a profile switch offered while the task waits on a usage limit (PAUSED_RATE_LIMIT). The
    ownership and the C3 wait stay as they are until the owner approves and the continuation starts; declined
    or expired, the task still resumes by itself when its own profile is available again.
    `plain_lines`: the offer as told to the owner; the package record follows it as technical details."""
    from .task_flow import Proposal, _update
    pkg = load_package(conn, package_id)
    if pkg.data["injection"]["suspected"]:
        raise ContinuationError("the package contains suspected instruction injection (F-B1); the owner must "
                                "inspect it — continuation refused")
    for p in (writer, reviewer):
        a = profile_availability(conn, p.name)
        if not a.available:
            raise ContinuationError(f"profile {p.name} is under a usage limit reported by Claude Code "
                                    f"({a.limit_type}) until {a.resets_at}; choose another profile or wait")
    used = conn.execute("SELECT task_run_id, status FROM task_runs WHERE continuation_package_id = ? AND status NOT IN "
                        "('REJECTED')", (package_id,)).fetchone()
    if used:
        raise ContinuationError(f"package already used by task run {used['task_run_id']} ({used['status']}); "
                                "build a new package from that run instead")
    problems = verify_workspace(pkg)
    if problems:
        raise ContinuationError("workspace no longer matches the package: " + "; ".join(problems))
    project = pkg.data["project"]
    owner = ProjectState.load(conn, project).ownership
    keep_wait = keep_wait and owner == O.PAUSED_RATE_LIMIT
    if not keep_wait and not can_transition(owner, O.HANDOFF_OFFERED):
        raise ContinuationError(f"project ownership is {owner.value}; a continuation cannot be offered from it")

    contract = pkg.contract
    task_run_id = uuid.uuid4().hex[:16]
    now = _now()
    with transaction(conn):
        conn.execute(
            "INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, stage, "
            "writer_profile, reviewer_profile, kind, continuation_package_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'AWAITING_APPROVAL', 'PROPOSED', ?, ?, 'continuation', ?, ?, ?)",
            (task_run_id, project, contract.task_id, pkg.data["contract_sha256"], pkg.data["workspace"],
             writer.name, reviewer.name, package_id, now, now))
        log_event(conn, "continuation_proposed", project, {
            "task_run_id": task_run_id, "package_id": package_id, "package_sha256": pkg.sha256,
            "from_writer": pkg.data["source"]["writer_profile"], "to_writer": writer.name, "reviewer": reviewer.name})
    approval_id, nonce = approvals.create(
        conn, project, CONTINUE_OPERATION, f"{task_run_id}:{pkg.data['contract_sha256']}:{pkg.sha256}",
        reason_tr=f"{contract.key} görevine {writer.name} profiliyle devam et (paket {package_id})",
        consequences_tr=(f"Yeni bir Claude oturumu {writer.name} profilinde başlar; önceki oturum aktarılmaz. "
                         f"Writer yalnızca {', '.join(contract.allowed_paths)} içinde çalışır; Reviewer "
                         f"({reviewer.name}) salt okunur. Commit/push yok."),
        risk="elevated", ttl_s=ttl_s)
    _update(conn, task_run_id, approval_id=approval_id)
    if not keep_wait:
        set_ownership(conn, project, O.HANDOFF_OFFERED, f"continuation {task_run_id} offered (package {package_id})")
    if notifier:
        d = pkg.data
        record = [
            f"Proje: {project} · Görev: {contract.key} — {contract.title}",
            f"Önceki çalıştırma: {d['source']['task_run_id']} ({d['source']['status']}, "
            f"writer {d['source']['writer_profile']})",
            f"Yeni Writer: {writer.name} · Reviewer: {reviewer.name} (yeni oturum, oturum aktarımı yok)",
            f"Değişen dosyalar: {', '.join(d['git']['changed_files']) or '-'}",
            f"Jarvis testleri: {'geçti' if d['tests']['passed'] else 'geçmedi'}",
            f"Açık kriterler: {len(d['remaining_work']['open_criteria'])}",
            f"Paket: {package_id} ({pkg.sha256[:12]}) · Süre: {ttl_s // 60} dk", "Onay tek kullanımlıktır."]
        notifier.send_approval(conn, approval_id, nonce, title,
                               [*plain_lines, "", DETAILS, *record] if plain_lines else record)
    return Proposal(task_run_id, "AWAITING_APPROVAL", approval_id, nonce)
