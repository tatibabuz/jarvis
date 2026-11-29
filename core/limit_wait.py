"""Phase C3: usage-limit waiting and bounded safe retry.

When a task run ends PAUSED_LIMIT while Jarvis owns the project (ownership PAUSED_RATE_LIMIT),
plan_wait() records WHEN it may continue:
- USAGE_LIMIT: at the reset time Claude Code reported in its structured rate_limit_event
  (profile_status.resets_at) plus a small margin. A limit reported without a reset time is not guessed:
  the task is probed on a growing schedule (1 h, 2 h, 4 h, 8 h, then every 12 h); a still-rejected
  request costs no usage. Nothing about quotas is estimated. A probe that found the profile still
  limited is not a work attempt and does not use up the retry bound; the chain's maximum wait does.
- RATE_LIMITED / PROVIDER_ERROR / NETWORK (transient): a fixed, bounded backoff.
- TIMEOUT (a long turn reached its time limit; the work is kept): continued at once, by itself, under the same
  approval (owner decision 2026-10-25: "işleyen bir çark gibi"), up to `timeout_turns` turns per task chain.
- anything else (auth, identity, policy, ...): no automatic resume.

start_retry() continues the task only if, at that moment:
- the project is still owned by Jarvis in PAUSED_RATE_LIMIT (the owner taking control back with
  handback-ack, or an approved C2 handoff starting, cancels the wait; a switch merely offered does not);
- the paused run is the project's latest task run and has not been retried yet (a unique index on
  task_runs.retry_of makes a second retry impossible, even from two concurrent processes);
- the chain is still within its bounds (max retries, max total wait) and traces back to a
  human-approved, used start/continuation approval;
- the profiles are available per their recorded structured signals.
The retry is a new task run (kind 'retry') built from a fresh continuation package (C2): the workspace
must still match it, the original baseline is kept, and the Writer starts a FRESH session under the
same profile. A task of an owner-approved task range (C6) may continue on another profile of the
range's approved Writer/Reviewer lists when its own is limited (the range authorized them); a single task
keeps its approved profiles here, and a switch is offered to the owner as a `continue_task` approval
(core/remote.py). No commit, push or next task follows; the result is handed back as usual.
"""
from __future__ import annotations
import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .audit import log_event
from .claude_cli import ClaudeProfile, profile_availability
from .db import transaction
from .evidence import file_sha256, git_ro
from .ownership import OwnershipState as O
from .state import ProjectState, set_ownership
from .telegram import DETAILS, TelegramNotifier

RETRY_STATUS = "RETRY_READY"
# A source a retry may continue: paused on a limit, or interrupted by a process/machine restart and scheduled by
# recovery (core/recovery.py) under the same rules.
RESUMABLE = ("PAUSED_LIMIT", "INTERRUPTED")
TRANSIENT = {"RATE_LIMITED", "PROVIDER_ERROR", "NETWORK"}


@dataclass
class WaitPolicy:
    max_retries: int = 3                                   # automatic retries that did work, per task chain
    transient_backoff_s: list[int] = field(default_factory=lambda: [300, 900])   # also caps transient retries
    reset_margin_s: int = 120                              # after Claude's reported reset time
    max_wait_s: int = 8 * 24 * 3600                        # a weekly limit fits; anything longer -> owner
    probe_backoff_s: list[int] = field(default_factory=lambda: [3600, 7200, 14400, 28800, 43200])  # no reset time
    interrupt_delay_s: int = 300          # after a restart: time for the machine (and a returning owner) first
    timeout_turns: int = 6                # long work: automatic continuations after a turn's time limit, per chain
    timeout_resume_s: int = 60
    packages_dir: Optional[Path] = None


@dataclass
class WaitPlan:
    task_run_id: str
    resume_at: Optional[str]          # None = no automatic resume
    basis: str
    retry_index: int                  # retries already made in this chain
    reason: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row(conn: sqlite3.Connection, task_run_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (task_run_id,)).fetchone()


def chain(conn: sqlite3.Connection, task_run_id: str) -> list[sqlite3.Row]:
    """The run and its retry ancestors, newest first."""
    out, row = [], _row(conn, task_run_id)
    while row is not None:
        out.append(row)
        row = _row(conn, row["retry_of"]) if row["retry_of"] else None
    return out


def work_attempts(conn: sqlite3.Connection, runs: list[sqlite3.Row]) -> int:
    """Automatic retries in the chain that did work: a Claude turn completed (Writer turn or review verdict).
    A retry that only found its profile still limited (a probe) is not counted."""
    n = 0
    for r in runs:
        if r["kind"] != "retry":
            continue
        for c in conn.execute("SELECT stage, data FROM task_checkpoints WHERE task_run_id = ? AND stage IN "
                              "('WRITER_DONE', 'REVIEW')", (r["task_run_id"],)):
            d = json.loads(c["data"])
            if (c["stage"] == "WRITER_DONE" and d.get("ok")) or (c["stage"] == "REVIEW" and d.get("raw_decision")):
                n += 1
                break
    return n


def _range_profiles(conn: sqlite3.Connection, root: sqlite3.Row) -> Optional[dict[str, list[str]]]:
    """The Writer/Reviewer profiles an owner-approved task range authorized (None outside a range)."""
    if root["kind"] != "plan" or not root["plan_id"]:
        return None
    p = conn.execute("SELECT data FROM task_plans WHERE plan_id = ?", (root["plan_id"],)).fetchone()
    if p is None:
        return None
    data = json.loads(p["data"])
    return {"writer": list(data.get("writers") or []), "reviewer": list(data.get("reviewers") or [])}


def workspace_fingerprint(ws: Path) -> str:
    """HEAD + full porcelain status + content hash of every changed/untracked file. Any edit made while
    the task waits (by a human or anything else) changes it, and the retry is then refused."""
    head = git_ro(ws, "rev-parse", "HEAD").strip()
    status = git_ro(ws, "status", "--porcelain", "--untracked-files=all")
    paths = sorted({p.strip().strip('"') for line in status.splitlines() for p in line[3:].split(" -> ")})
    h = hashlib.sha256(f"{head}\n{status}".encode("utf-8"))
    for rel in paths:
        h.update(f"\n{rel}:{file_sha256(ws / rel)}".encode("utf-8"))
    return h.hexdigest()


def plan_wait(conn: sqlite3.Connection, task_run_id: str, failure: Optional[str], writer: ClaudeProfile,
              reviewer: ClaudeProfile, policy: WaitPolicy = WaitPolicy(),
              notifier: Optional[TelegramNotifier] = None, now: Optional[datetime] = None) -> WaitPlan:
    """Called when a run ends PAUSED_LIMIT with Jarvis still owning the project. Records the plan."""
    now = now or _now()
    runs = chain(conn, task_run_id)
    row = runs[0]
    done = work_attempts(conn, runs)
    started = datetime.fromisoformat(runs[-1]["created_at"])
    resume, basis, reason, limited = None, "none", "", []
    if failure == "TIMEOUT":
        # long work, not a failure: it goes on by itself; its own bound replaces the retry bound
        n = _timeout_turns(runs)
        if n >= policy.timeout_turns:
            reason = f"long task: {n} automatic continuations after the turn time limit; bound reached"
        else:
            resume = now + timedelta(seconds=policy.timeout_resume_s)
            basis = f"timeout:auto continue {n + 1}/{policy.timeout_turns}"
    elif done >= policy.max_retries:
        reason = f"automatic retry limit reached ({policy.max_retries})"
    elif failure == "USAGE_LIMIT":
        limited = [profile_availability(conn, p.name, now) for p in {writer.name: writer, reviewer.name: reviewer}.values()]
        limited = [a for a in limited if not a.available]
        if not limited or any(a.resets_at is None for a in limited):
            # no reset time reported: never guessed; probe on a growing schedule (a rejected request costs nothing)
            n = sum(1 for r in runs if (r["resume_basis"] or "").startswith("probe"))
            wait = policy.probe_backoff_s[min(n, len(policy.probe_backoff_s) - 1)]
            resume = now + timedelta(seconds=wait)
            basis = f"probe:no reported reset time:{wait}s"
        else:
            reset = max(datetime.fromisoformat(a.resets_at) for a in limited)
            resume = reset + timedelta(seconds=policy.reset_margin_s)
            basis = "rate_limit_event:" + ",".join(f"{a.profile}@{a.resets_at}({a.limit_type})" for a in limited)
    elif failure in TRANSIENT:
        n = sum(1 for r in runs if (r["resume_basis"] or "").startswith("transient"))
        if n >= len(policy.transient_backoff_s):
            reason = f"transient failure retried {n} time(s); limit reached"
        else:
            resume = now + timedelta(seconds=policy.transient_backoff_s[n])
            basis = f"transient:{failure}:backoff{policy.transient_backoff_s[n]}s"
    else:
        reason = f"{failure or 'unknown'} is not retried automatically"
    if resume is not None and (resume - started).total_seconds() > policy.max_wait_s:
        reason, resume, basis = (f"resume time {resume.isoformat()} exceeds the maximum wait "
                                 f"({policy.max_wait_s // 3600} h)"), None, "none"
    plan = WaitPlan(task_run_id, resume.isoformat() if resume else None, basis, done, reason)

    with transaction(conn):
        conn.execute("UPDATE task_runs SET resume_at = ?, resume_basis = ?, pause_fingerprint = ?, updated_at = ? "
                     "WHERE task_run_id = ?", (plan.resume_at, basis if resume else f"none:{reason}",
                                               workspace_fingerprint(Path(row["workspace"])), now.isoformat(),
                                               task_run_id))
        log_event(conn, "limit_wait_scheduled" if resume else "limit_wait_none", row["project"], {
            "task_run_id": task_run_id, "failure": failure, "resume_at": plan.resume_at, "basis": basis,
            "retries_done": done, "max_retries": policy.max_retries, "reason": reason})
    state = ProjectState.load(conn, row["project"])
    state.rate_limit_resume_at = plan.resume_at
    state.save(conn)
    if notifier:
        _tell_wait(conn, notifier, row, task_run_id, failure, plan, limited, basis, done, policy)
    return plan


def _tell_wait(conn: sqlite3.Connection, notifier: TelegramNotifier, row: sqlite3.Row, task_run_id: str,
               failure: Optional[str], plan: WaitPlan, limited: list, basis: str, done: int,
               policy: WaitPolicy) -> None:
    """The pause, told once in the owner's words (owner requirement 2026-10-24). When another account is free
    and the task came from the owner's request, the switch offer (core/remote.offer_switches) is that message."""
    from . import accounts
    try:
        from .claude_cli import load_profiles
        profiles = load_profiles()
    except Exception:  # noqa: BLE001 - no registry: the profiles' own names
        profiles = {}
    head = f"Patron, {row['project']} projesinde {row['task_id']} üzerinde çalışırken "
    tech = ["", DETAILS, f"Görev çalıştırması: {task_run_id} · neden: {failure} · dayanak: {basis}",
            f"Otomatik deneme: {done + 1}/{policy.max_retries}"]
    ids = [r["task_run_id"] for r in chain(conn, task_run_id)]
    requested = conn.execute(f"SELECT 1 FROM remote_requests WHERE task_run_id IN ({','.join('?' * len(ids))}) "
                             "AND status IN ('STARTING', 'RUNNING')", ids).fetchone()
    if not plan.resume_at:
        if failure == "TIMEOUT" and requested:
            return                       # the continue offer, with its buttons, tells it (core/remote)
        notifier.send(conn, f"wait-none:{task_run_id}", "Jarvis · iş durdu, kendiliğinden devam etmeyecek", [
            head + "iş durdu ve kendiliğinden devam edemiyorum.", f"Sebep: {_reason_tr(failure, plan.reason)}.",
            "Yapılan iş güvende ve kayıtlı. Kaldığım yerden devam etmemi istersen “devam et” demen yeterli; "
            "başlamadan önce onayını isterim.", *tech])
        return
    opens = accounts.when(plan.resume_at)
    if failure == "TIMEOUT":
        from .task_flow import FlowSettings
        n = plan.basis.split("auto continue ", 1)[-1] if "auto continue" in plan.basis else ""
        notifier.send(conn, f"wait:{task_run_id}", "Jarvis · uzun iş: kaldığım yerden devam ediyorum", [
            head + f"işin bir turu {FlowSettings.writer_timeout_s // 60} dakikayı doldurdu; iş uzun olduğu için bu "
                   "normal.",
            "Yapılan kısım güvende. Bir dakika içinde kaldığım yerden kendiliğinden devam ediyorum"
            + (f" (ek tur {n})" if n else "") + "; senin bir şey yapman gerekmiyor.", *tech])
        return
    if failure != "USAGE_LIMIT":
        notifier.send(conn, f"wait:{task_run_id}", "Jarvis · geçici bir hata, birazdan yeniden deniyorum", [
            head + f"Claude geçici bir hatayla durdu ({failure}).", "Yapılan iş güvende; hiçbir şey kaybolmadı.",
            f"{opens} civarında kaldığım yerden kendiliğinden yeniden denerim; senin bir şey yapman gerekmiyor.",
            *tech])
        return
    others = [profile_availability(conn, n) for n in profiles if n not in {a.profile for a in limited}]
    if requested and any(a.available for a in others):
        return                       # another account is free: the switch offer, with its buttons, tells it
    full = limited + [a for a in others if not a.available]
    lines = [head + ("; ".join(accounts.limit_line(a, profiles) for a in limited) or "Claude'un kullanım limiti "
                     "doldu") + ".",
             "Yapılan iş güvende; hiçbir şey kaybolmadı.",
             *([f"Diğer hesap da dolu: " + "; ".join(accounts.limit_line(a, profiles) for a in full[len(limited):])
                + "."] if len(full) > len(limited) else []),
             f"Limit açılınca ({opens}) kaldığım yerden kendiliğinden devam ederim; senin bir şey yapman gerekmiyor."]
    notifier.send(conn, f"wait:{task_run_id}", "Jarvis · limit doldu, bekliyorum", [*lines, *tech])


def _reason_tr(failure: Optional[str], reason: str) -> str:
    """Why nothing resumes by itself, in the owner's words."""
    if "retry limit" in reason or "limit reached" in reason:
        return "kendiliğinden yeniden deneme hakkım bitti"
    if "maximum wait" in reason:
        return "Claude'un bildirdiği açılma zamanı çok uzak (8 günden fazla)"
    return {"TIMEOUT": "işin bir turu süre sınırını aştı",
            "WRONG_IDENTITY": "Claude'da beklediğim hesap açık değildi",
            "AUTH_FAILURE": "Claude'a giriş yapılmamıştı"}.get(failure or "", "bu tür bir durmada kendiliğinden "
                                                                          "devam etmiyorum")


# ---------------------------------------------------------------- due / start

@dataclass
class DueWait:
    task_run_id: str
    project: str
    resume_at: str
    basis: str


def scheduled(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM task_runs WHERE status IN ('PAUSED_LIMIT', 'INTERRUPTED') AND resume_at IS NOT NULL "
                        "AND task_run_id NOT IN (SELECT retry_of FROM task_runs WHERE retry_of IS NOT NULL) "
                        "ORDER BY resume_at").fetchall()


def due(conn: sqlite3.Connection, now: Optional[datetime] = None) -> list[DueWait]:
    now = now or _now()
    return [DueWait(r["task_run_id"], r["project"], r["resume_at"], r["resume_basis"]) for r in scheduled(conn)
            if datetime.fromisoformat(r["resume_at"]) <= now]


class RetryRefused(RuntimeError):
    pass


def _cancel(conn: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
    with transaction(conn):
        conn.execute("UPDATE task_runs SET resume_at = NULL, resume_basis = ?, updated_at = ? WHERE task_run_id = ?",
                     (f"cancelled:{reason}", _now().isoformat(), row["task_run_id"]))
        log_event(conn, "limit_wait_cancelled", row["project"], {"task_run_id": row["task_run_id"], "reason": reason})


def _timeout_turns(runs: list[sqlite3.Row]) -> int:
    """Automatic continuations after a turn's time limit so far in this chain."""
    return sum(1 for r in runs if (r["resume_basis"] or "").startswith("timeout"))


def _human_authorized(runs: list[sqlite3.Row], conn: sqlite3.Connection) -> bool:
    root = runs[-1]
    if root["kind"] == "plan":  # Phase C6: authorized by the owner's task range, while it stays ACTIVE
        p = conn.execute("SELECT p.status, a.status AS approval FROM task_plans p JOIN approvals a "
                         "ON a.approval_id = p.approval_id WHERE p.plan_id = ?", (root["plan_id"],)).fetchone()
        return p is not None and p["status"] == "ACTIVE" and p["approval"] == "USED"
    if root["kind"] not in ("task", "continuation", "handoff") or not root["approval_id"]:
        return False
    a = conn.execute("SELECT status FROM approvals WHERE approval_id = ?", (root["approval_id"],)).fetchone()
    return a is not None and a["status"] == "USED"


def _package_source(conn: sqlite3.Connection, runs: list[sqlite3.Row]) -> str:
    """Newest run in the chain that reached its baseline (a retry stopped before it changed nothing)."""
    for r in runs:
        if conn.execute("SELECT 1 FROM task_checkpoints WHERE task_run_id = ? AND stage = 'BASELINE'",
                        (r["task_run_id"],)).fetchone():
            return r["task_run_id"]
    raise RetryRefused("no run in the chain reached its baseline")


def prepare_retry(conn: sqlite3.Connection, task_run_id: str, policy: WaitPolicy = WaitPolicy(),
                  notifier: Optional[TelegramNotifier] = None, now: Optional[datetime] = None) -> str:
    """Re-checks every condition and creates the retry task run (status RETRY_READY). Returns its id.
    Refusals that mean 'Jarvis no longer owns this' cancel the wait; 'not yet' leaves it scheduled."""
    from . import continuation as ct
    now = now or _now()
    runs = chain(conn, task_run_id)
    row = runs[0]
    if row["status"] not in RESUMABLE or not row["resume_at"]:
        raise RetryRefused(f"task run is {row['status']} with no scheduled resume")
    if datetime.fromisoformat(row["resume_at"]) > now:
        raise RetryRefused(f"not due until {row['resume_at']}")
    owner = ProjectState.load(conn, row["project"]).ownership
    if owner != O.PAUSED_RATE_LIMIT:
        _cancel(conn, row, f"ownership is {owner.value}")
        raise RetryRefused(f"project ownership is {owner.value}; Jarvis no longer owns the task — wait cancelled")
    # A profile switch offered to the owner while waiting (continuation proposal, pending or declined) does not
    # supersede the wait; one that was approved and started does.
    latest = conn.execute("SELECT task_run_id FROM task_runs WHERE project = ? AND NOT (kind = 'continuation' AND "
                          "status IN ('AWAITING_APPROVAL', 'REJECTED')) ORDER BY created_at DESC, rowid DESC LIMIT 1",
                          (row["project"],)).fetchone()
    if latest["task_run_id"] != task_run_id:
        _cancel(conn, row, f"superseded by task run {latest['task_run_id']}")
        raise RetryRefused("a newer task run exists for the project — wait cancelled")
    if (row["resume_basis"] or "").startswith("timeout"):
        if _timeout_turns(runs) > policy.timeout_turns:
            _cancel(conn, row, "timeout continuation limit")
            raise RetryRefused("automatic continuation limit reached")
    elif work_attempts(conn, runs) >= policy.max_retries:
        _cancel(conn, row, "retry limit")
        raise RetryRefused("automatic retry limit reached")
    if workspace_fingerprint(Path(row["workspace"])) != row["pause_fingerprint"]:
        _cancel(conn, row, "workspace changed while waiting")
        if notifier:
            notifier.send(conn, f"wait-drift:{task_run_id}", "Jarvis · otomatik devam iptal", [
                f"Görev: {row['project']}:{row['task_id']} ({task_run_id})",
                "Bekleme sırasında çalışma alanı değişti; Jarvis devam etmeyecek.",
                "Seçenekler: handback-ack veya continuation-build + handoff."])
        raise RetryRefused("the workspace changed while the task was waiting — wait cancelled")
    if not _human_authorized(runs, conn):
        _cancel(conn, row, "no human-approved origin")
        raise RetryRefused("the task chain does not trace back to a used human approval")
    names = {"writer": row["writer_profile"], "reviewer": row["reviewer_profile"]}
    allowed = _range_profiles(conn, runs[-1])
    switched = []
    for role in ("writer", "reviewer"):
        a = profile_availability(conn, names[role], now)
        if a.available:
            continue
        # inside an owner-approved range: another approved profile for the same role, never any other one
        alt = next((n for n in (allowed or {}).get(role, []) if n != names[role]
                    and profile_availability(conn, n, now).available), None)
        if alt:
            switched.append(f"{role} {names[role]} -> {alt}")
            names[role] = alt
            continue
        # still limited: wait again, on the new reported reset time (or the next probe) — within the chain's bound
        when = datetime.fromisoformat(a.next_check) + timedelta(seconds=policy.reset_margin_s if a.resets_at else 0)
        if (when - datetime.fromisoformat(runs[-1]["created_at"])).total_seconds() > policy.max_wait_s:
            reason = (f"profile {names[role]} limited until {a.next_check}, beyond the maximum wait "
                      f"({policy.max_wait_s // 3600} h)")
            _cancel(conn, row, f"maximum wait: {reason}")
            with transaction(conn):
                conn.execute("UPDATE task_runs SET resume_basis = ? WHERE task_run_id = ?", (f"none:{reason}",
                                                                                           task_run_id))
            if notifier:
                notifier.send(conn, f"wait-none:{task_run_id}", "Jarvis · otomatik devam yok", [
                    f"Görev: {row['project']}:{row['task_id']} ({task_run_id})", f"Neden: {reason}",
                    "İş korundu ve kayıtlı. Bir profil uygun olduğunda “devam et” demen (ya da /devam "
                    f"{task_run_id}) yeni bir onayla kaldığı yerden sürdürür; kontrolü almak için /devral."])
            raise RetryRefused(f"maximum wait exceeded: {reason}")
        with transaction(conn):
            conn.execute("UPDATE task_runs SET resume_at = ?, updated_at = ? WHERE task_run_id = ?",
                         (when.isoformat(), now.isoformat(), task_run_id))
            log_event(conn, "limit_wait_rescheduled", row["project"],
                      {"task_run_id": task_run_id, "profile": names[role], "resets_at": a.resets_at,
                       "resume_at": when.isoformat()})
        raise RetryRefused(f"profile {names[role]} still limited until {a.next_check}")
    offer = conn.execute("SELECT t.task_run_id, a.approval_id, a.status FROM task_runs t JOIN approvals a ON "
                         "a.approval_id = t.approval_id WHERE t.project = ? AND t.kind = 'continuation' AND "
                         "t.status = 'AWAITING_APPROVAL'", (row["project"],)).fetchall()
    if any(o["status"] == "APPROVED" for o in offer):
        raise RetryRefused("the owner approved a profile switch that is about to start")

    kw = {"packages_dir": policy.packages_dir} if policy.packages_dir else {}
    try:
        pkg = ct.build_package(conn, _package_source(conn, runs), **kw)
    except ct.ContinuationError as e:
        _cancel(conn, row, f"package: {e}")
        raise RetryRefused(f"cannot package the task: {e}") from e
    if pkg.data["injection"]["suspected"]:
        _cancel(conn, row, "injection suspected in package")
        raise RetryRefused("the package contains suspected instruction injection (F-B1); the owner must inspect it")

    retry_id = uuid.uuid4().hex[:16]
    ts = now.isoformat()
    try:
        with transaction(conn):
            conn.execute(
                "INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, stage, "
                "writer_profile, reviewer_profile, kind, continuation_package_id, retry_of, retry_index, "
                "plan_id, plan_index, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'PROPOSED', ?, ?, 'retry', ?, ?, ?, ?, ?, ?, ?)",
                (retry_id, row["project"], row["task_id"], row["contract_sha256"], row["workspace"], RETRY_STATUS,
                 names["writer"], names["reviewer"], pkg.package_id, task_run_id,
                 (row["retry_index"] or 0) + 1, row["plan_id"], row["plan_index"], ts, ts))
            log_event(conn, "limit_retry_prepared", row["project"], {
                "task_run_id": retry_id, "retry_of": task_run_id, "retry_index": (row["retry_index"] or 0) + 1,
                "package_id": pkg.package_id, "package_sha256": pkg.sha256, "basis": row["resume_basis"],
                "profile_switch": switched})
            # a switch still offered to the owner is void now: the task continues automatically
            for o in offer:
                conn.execute("UPDATE approvals SET status = 'CANCELLED' WHERE approval_id = ? AND status = 'PENDING'",
                             (o["approval_id"],))
                conn.execute("UPDATE task_runs SET status = 'REJECTED', detail = ?, updated_at = ? WHERE task_run_id = ? "
                             "AND status = 'AWAITING_APPROVAL'", (f"superseded by automatic retry {retry_id}", ts,
                                                                  o["task_run_id"]))
    except sqlite3.IntegrityError as e:  # unique retry_of: another process got there first
        raise RetryRefused("this paused run was already retried") from e
    if notifier:
        notifier.send(conn, f"retry:{retry_id}", "Jarvis · otomatik devam başladı", [
            f"Görev: {row['project']}:{row['task_id']}", f"Önceki: {task_run_id} · Yeni: {retry_id}",
            f"Deneme: {(row['retry_index'] or 0) + 1} (iş denemesi sınırı {policy.max_retries}) · "
            f"Dayanak: {row['resume_basis']}",
            f"Writer: {names['writer']} · Reviewer: {names['reviewer']} (yeni oturum)"
            + (f" · onaylı aralık içinde profil değişti: {', '.join(switched)}" if switched else ""),
            *(["Bekleyen profil geçişi teklifi geçersiz kılındı (görev otomatik devam ediyor)."] if offer else []),
            "Commit, push veya sonraki görev yapılmaz."])
    return retry_id


def authorize_retry(conn: sqlite3.Connection, retry_row: sqlite3.Row) -> None:
    """Inside task_flow.run(): the retry may start only while Jarvis still owns the paused task."""
    from .task_flow import TaskFlowError
    owner = ProjectState.load(conn, retry_row["project"]).ownership
    if owner != O.PAUSED_RATE_LIMIT:
        raise TaskFlowError(f"project ownership is {owner.value}; an automatic retry needs PAUSED_RATE_LIMIT")
    src = _row(conn, retry_row["retry_of"])
    if src is None or src["status"] not in RESUMABLE:
        raise TaskFlowError("the paused source run is missing or no longer paused")
    if not _human_authorized(chain(conn, retry_row["task_run_id"]), conn):
        raise TaskFlowError("the task chain does not trace back to a used human approval")


def interrupted_resume_refusal(conn: sqlite3.Connection, row: sqlite3.Row, policy: WaitPolicy = WaitPolicy(),
                               now: Optional[datetime] = None) -> Optional[str]:
    """Recovery (core/recovery.py) of a run interrupted by a process or machine restart, after it reached its
    baseline and with no safety problem: may it continue by itself under its ORIGINAL authorization? The C3 rules
    decide, nothing new is authorized: the chain traces to a used owner approval (or a still-ACTIVE approved
    range), the bounds hold, and it is the chain's first interruption (a second one is the owner's to judge — no
    crash loops). None = allowed; otherwise why not (the owner decides, with a new approval)."""
    now = now or _now()
    runs = chain(conn, row["task_run_id"])
    if any((r["resume_basis"] or "").startswith("interrupted") for r in runs[1:]):
        return "the task was already resumed once after an interruption"
    if not _human_authorized(runs, conn):
        return "the task does not trace back to a used owner approval"
    if work_attempts(conn, runs) >= policy.max_retries:
        return f"automatic retry limit reached ({policy.max_retries})"
    resume = now + timedelta(seconds=policy.interrupt_delay_s)
    if (resume - datetime.fromisoformat(runs[-1]["created_at"])).total_seconds() > policy.max_wait_s:
        return f"beyond the maximum wait ({policy.max_wait_s // 3600} h)"
    return None


def schedule_interrupted(conn: sqlite3.Connection, row: sqlite3.Row, policy: WaitPolicy = WaitPolicy(),
                         now: Optional[datetime] = None) -> Optional[str]:
    """Schedule the allowed continuation of an interrupted run (ownership already PAUSED_RATE_LIMIT). Returns
    resume_at, or None if it is not allowed."""
    now = now or _now()
    if interrupted_resume_refusal(conn, row, policy, now):
        return None
    runs = chain(conn, row["task_run_id"])
    resume = now + timedelta(seconds=policy.interrupt_delay_s)
    with transaction(conn):
        conn.execute("UPDATE task_runs SET resume_at = ?, resume_basis = ?, pause_fingerprint = ?, updated_at = ? "
                     "WHERE task_run_id = ?", (resume.isoformat(), "interrupted:restart",
                                               workspace_fingerprint(Path(row["workspace"])), now.isoformat(),
                                               row["task_run_id"]))
        log_event(conn, "limit_wait_scheduled", row["project"], {
            "task_run_id": row["task_run_id"], "failure": "INTERRUPTED", "resume_at": resume.isoformat(),
            "basis": "interrupted:restart", "retries_done": work_attempts(conn, runs)})
    return resume.isoformat()


def run_due(conn: sqlite3.Connection, profiles: dict[str, ClaudeProfile], settings, policy: WaitPolicy = WaitPolicy(),
            notifier: Optional[TelegramNotifier] = None, now: Optional[datetime] = None,
            executor=None) -> list[dict]:
    """One pass: every due wait is re-checked and, if still valid, continued (one task run at a time).
    With `executor` (the `serve` loop) the retry runs in its own `jarvis.py task-run` process; without it,
    in this process."""
    from .task_flow import TaskFlowError, run, start_detached
    results = []
    # a retry prepared by a process that died before starting it: still subject to authorize_retry()
    ready = [(r["retry_of"], r["task_run_id"]) for r in
             conn.execute("SELECT * FROM task_runs WHERE status = ? ORDER BY created_at", (RETRY_STATUS,))]
    for d in due(conn, now):
        try:
            ready.append((d.task_run_id, prepare_retry(conn, d.task_run_id, policy, notifier, now)))
        except RetryRefused as e:
            results.append({"task_run_id": d.task_run_id, "started": None, "detail": str(e)})
    for source, rid in ready:
        r = _row(conn, rid)
        if r["status"] != RETRY_STATUS:
            continue
        if executor is not None:
            results.append({"task_run_id": source, "started": rid, "status": start_detached(conn, rid, executor),
                            "detail": "runner process"})
            continue
        try:
            out = run(conn, rid, profiles[r["writer_profile"]], profiles[r["reviewer_profile"]], settings, notifier,
                      wait_policy=policy)
        except TaskFlowError as e:  # refused before anything ran (e.g. the owner took control back)
            with transaction(conn):
                conn.execute("UPDATE task_runs SET status = 'CANCELLED', detail = ?, updated_at = ? "
                             "WHERE task_run_id = ?", (str(e), _now().isoformat(), rid))
                log_event(conn, "limit_retry_cancelled", r["project"], {"task_run_id": rid, "reason": str(e)})
            results.append({"task_run_id": source, "started": None, "detail": str(e)})
            continue
        results.append({"task_run_id": source, "started": rid, "status": out.status, "detail": out.detail})
    return results



def cancel_waits(conn: sqlite3.Connection, project: str, reason: str) -> list[str]:
    """The human is back (Phase C4): scheduled waits and not-yet-started retries of the project end."""
    ids = []
    for r in scheduled(conn):
        if r["project"] == project:
            _cancel(conn, r, reason)
            ids.append(r["task_run_id"])
    with transaction(conn):
        for r in conn.execute("SELECT task_run_id FROM task_runs WHERE project = ? AND status = ?",
                              (project, RETRY_STATUS)).fetchall():
            conn.execute("UPDATE task_runs SET status = 'CANCELLED', detail = ?, updated_at = ? WHERE task_run_id = ?",
                         (reason, _now().isoformat(), r["task_run_id"]))
            ids.append(r["task_run_id"])
    return ids
