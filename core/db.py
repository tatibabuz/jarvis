"""SQLite storage for Jarvis orchestration state.

Lives in D:/Projeler/jarvis/state/jarvis.db (never OneDrive, never a target repo).
WAL mode + explicit transactions. The audit_log table is append-only:
UPDATE and DELETE are rejected by triggers.
"""
from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import STATE_DIR

DB_FILE = STATE_DIR / "jarvis.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_state (
    project_id  TEXT PRIMARY KEY,
    data        TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    type     TEXT NOT NULL,
    project  TEXT NOT NULL,
    details  TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

CREATE TABLE IF NOT EXISTS reviews (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,
    project        TEXT NOT NULL,
    model          TEXT NOT NULL,
    input_sha256   TEXT NOT NULL,
    decision       TEXT NOT NULL,
    raw_decision   TEXT,
    result_json    TEXT NOT NULL,
    tokens_in      INTEGER NOT NULL,
    tokens_out     INTEGER NOT NULL,
    cost_usd       REAL
);

-- (The former OpenAI `spend` table is no longer created; existing databases keep it as history.)

CREATE TABLE IF NOT EXISTS notifications (
    dedupe_key  TEXT PRIMARY KEY,
    ts          TEXT NOT NULL,
    channel     TEXT NOT NULL,
    delivered   INTEGER NOT NULL
);

-- Phase B: one row per `claude -p` subprocess. A row left in STARTING/RUNNING
-- after a Jarvis crash is an interrupted run and must be reconciled, never re-run blindly.
CREATE TABLE IF NOT EXISTS claude_runs (
    run_id         TEXT PRIMARY KEY,
    project        TEXT NOT NULL,
    role           TEXT NOT NULL,
    profile        TEXT NOT NULL,
    cwd            TEXT NOT NULL,
    session_id     TEXT NOT NULL,
    prompt_sha256  TEXT NOT NULL,
    evidence_dir   TEXT NOT NULL,
    status         TEXT NOT NULL,
    pid            INTEGER,
    exit_code      INTEGER,
    failure_class  TEXT,
    recoverable    INTEGER,
    detail         TEXT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT
);

-- Versioned task contracts, keyed by the sha256 of their canonical JSON (tamper-evident).
CREATE TABLE IF NOT EXISTS task_contracts (
    sha256            TEXT PRIMARY KEY,
    task_key          TEXT NOT NULL,
    contract_version  INTEGER NOT NULL,
    data              TEXT NOT NULL,
    created_at        TEXT NOT NULL
);

-- Claude Reviewer verdicts (after the deterministic policy). Append-only by convention.
CREATE TABLE IF NOT EXISTS review_verdicts (
    review_id        TEXT PRIMARY KEY,
    ts               TEXT NOT NULL,
    project          TEXT NOT NULL,
    task_key         TEXT NOT NULL,
    contract_sha256  TEXT NOT NULL,
    run_id           TEXT,
    profile          TEXT NOT NULL,
    decision         TEXT NOT NULL,
    raw_decision     TEXT,
    verdict_json     TEXT NOT NULL,
    snapshot_sha256  TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS review_verdicts_no_update BEFORE UPDATE ON review_verdicts
BEGIN SELECT RAISE(ABORT, 'review_verdicts is append-only'); END;
CREATE TRIGGER IF NOT EXISTS review_verdicts_no_delete BEFORE DELETE ON review_verdicts
BEGIN SELECT RAISE(ABORT, 'review_verdicts is append-only'); END;

-- One active writer per workspace (core/workspace_lock.py).
CREATE TABLE IF NOT EXISTS workspace_locks (
    workspace         TEXT PRIMARY KEY,
    holder            TEXT NOT NULL,
    task_key          TEXT NOT NULL,
    pid               INTEGER NOT NULL,
    host              TEXT NOT NULL,
    acquired_at       TEXT NOT NULL,
    lease_expires_at  TEXT NOT NULL
);

-- Single-use human approvals (core/approvals.py). Only the nonce hash is stored.
CREATE TABLE IF NOT EXISTS approvals (
    approval_id       TEXT PRIMARY KEY,
    nonce_sha256      TEXT NOT NULL,
    project           TEXT NOT NULL,
    operation         TEXT NOT NULL,
    scope             TEXT NOT NULL,
    reason_tr         TEXT NOT NULL,
    consequences_tr   TEXT NOT NULL,
    risk              TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    expires_at        TEXT NOT NULL,
    status            TEXT NOT NULL,
    answered_by       TEXT,
    answered_channel  TEXT,
    answered_at       TEXT,
    used_at           TEXT
);

-- One row per authorized single-task execution (core/task_flow.py).
CREATE TABLE IF NOT EXISTS task_runs (
    task_run_id        TEXT PRIMARY KEY,
    project            TEXT NOT NULL,
    task_id            TEXT NOT NULL,
    contract_sha256    TEXT NOT NULL,
    workspace          TEXT NOT NULL,
    status             TEXT NOT NULL,
    stage              TEXT NOT NULL,
    attempt            INTEGER NOT NULL DEFAULT 0,
    writer_profile     TEXT NOT NULL,
    reviewer_profile   TEXT NOT NULL,
    approval_id        TEXT,
    last_writer_run    TEXT,
    last_writer_session TEXT,
    last_review_id     TEXT,
    last_decision      TEXT,
    next_instruction   TEXT,
    detail             TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

-- Recovery checkpoints: append-only record of every completed step of a task run.
CREATE TABLE IF NOT EXISTS task_checkpoints (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_run_id  TEXT NOT NULL,
    ts           TEXT NOT NULL,
    stage        TEXT NOT NULL,
    data         TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS task_checkpoints_no_update BEFORE UPDATE ON task_checkpoints
BEGIN SELECT RAISE(ABORT, 'task_checkpoints is append-only'); END;
CREATE TRIGGER IF NOT EXISTS task_checkpoints_no_delete BEFORE DELETE ON task_checkpoints
BEGIN SELECT RAISE(ABORT, 'task_checkpoints is append-only'); END;

-- Continuation packages (Phase C2): versioned, hashed, append-only handoff state of a task.
CREATE TABLE IF NOT EXISTS continuation_packages (
    package_id          TEXT PRIMARY KEY,
    sha256              TEXT NOT NULL,
    source_task_run_id  TEXT NOT NULL,
    project             TEXT NOT NULL,
    package_version     INTEGER NOT NULL,
    data                TEXT NOT NULL,
    created_at          TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS continuation_packages_no_update BEFORE UPDATE ON continuation_packages
BEGIN SELECT RAISE(ABORT, 'continuation_packages is append-only'); END;
CREATE TRIGGER IF NOT EXISTS continuation_packages_no_delete BEFORE DELETE ON continuation_packages
BEGIN SELECT RAISE(ABORT, 'continuation_packages is append-only'); END;

-- Last structured usage-limit signal per Claude profile (Phase C2). Only what Claude Code
-- reported (rate_limit_event); never an estimate.
CREATE TABLE IF NOT EXISTS profile_status (
    profile        TEXT PRIMARY KEY,
    state          TEXT NOT NULL,          -- OK | LIMITED
    resets_at      TEXT,
    limit_type     TEXT,
    source_run_id  TEXT,
    updated_at     TEXT NOT NULL
);

-- Small key/value store (e.g. Telegram update offset).
-- Project registry (Phase C5 / G1). Config lives in projects/<id>/config.json; this is the lifecycle
-- and authorization record. Deregistration never deletes project files.
CREATE TABLE IF NOT EXISTS project_registry (
    project_id      TEXT PRIMARY KEY,
    repo_path       TEXT NOT NULL,
    status          TEXT NOT NULL,          -- PENDING | REGISTERED | DEREGISTERED
    approval_id     TEXT,
    writer_enabled  INTEGER NOT NULL DEFAULT 0,
    writer_approval TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    note            TEXT
);

-- Owner-reviewed repository instruction files (Phase C5, F-B1 / F-C2-A gate).
CREATE TABLE IF NOT EXISTS instruction_files (
    project          TEXT NOT NULL,
    path             TEXT NOT NULL,
    kind             TEXT NOT NULL,         -- guidance | config
    sha256           TEXT NOT NULL,
    status           TEXT NOT NULL,         -- APPROVED | FLAGGED | REVOKED
    findings         TEXT NOT NULL,
    approval_id      TEXT,
    detector_version TEXT,
    decided_by       TEXT,
    decided_at       TEXT NOT NULL,
    note             TEXT,
    PRIMARY KEY (project, path)
);

-- Owner decisions on system-wide security gates, e.g. closing finding F-B1 (Phase C5).
CREATE TABLE IF NOT EXISTS security_gates (
    gate         TEXT PRIMARY KEY,
    status       TEXT NOT NULL,             -- OPEN | CLOSED
    approval_id  TEXT,
    decided_by   TEXT,
    decided_at   TEXT NOT NULL,
    note         TEXT
);

-- Owner-authorized task ranges (Phase C6): an explicit, ordered list of task contracts that Jarvis
-- may advance through, one verified commit at a time. Nothing outside the list is authorized.
CREATE TABLE IF NOT EXISTS task_plans (
    plan_id       TEXT PRIMARY KEY,
    project       TEXT NOT NULL,
    status        TEXT NOT NULL,            -- PENDING | ACTIVE | WAITING_COMMIT | COMPLETED | HALTED | REJECTED
    approval_id   TEXT,
    plan_sha256   TEXT NOT NULL,
    data          TEXT NOT NULL,
    next_index    INTEGER NOT NULL DEFAULT 0,
    chain_head    TEXT,                     -- verified commit the next task starts from
    last_step_at  TEXT,
    detail        TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- Remote task requests from the owner's Telegram chat (core/remote.py). The text is a description of
-- the work, never an authorization: execution still needs the task run's own single-use approval.
CREATE TABLE IF NOT EXISTS remote_requests (
    request_id   TEXT PRIMARY KEY,
    project      TEXT,
    kind         TEXT NOT NULL,             -- new | continuation | next (continue the project's canonical plan)
    status       TEXT NOT NULL,             -- NEW | NEEDS_INFO | NEEDS_DECISION | HELD | PROPOSED | STARTING |
                                            -- RUNNING | FINISHED | ANSWERED | REJECTED | APPROVAL_EXPIRED (open:
                                            -- the approval is dead, the request kept) | EXPIRED | CANCELLED |
                                            -- REFUSED | FAILED
    sender       TEXT NOT NULL,
    text         TEXT NOT NULL,
    fields       TEXT NOT NULL,
    missing      TEXT NOT NULL DEFAULT '[]',
    task_run_id  TEXT,
    runner_pid   INTEGER,
    spawned_at   TEXT,
    detail       TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- Phase D telephone calls (core/phone.py). Provider-independent record of every call, inbound or
-- outbound; the owner's number is stored masked, the PIN never.
CREATE TABLE IF NOT EXISTS phone_calls (
    call_id           TEXT PRIMARY KEY,
    direction         TEXT NOT NULL,        -- inbound | outbound
    purpose           TEXT NOT NULL,        -- status | approval | decision
    approval_id       TEXT,
    task_run_id       TEXT,
    number_masked     TEXT NOT NULL,
    provider          TEXT NOT NULL,
    provider_call_id  TEXT,
    attempt           INTEGER NOT NULL DEFAULT 1,
    status            TEXT NOT NULL,        -- QUEUED | RINGING | IN_PROGRESS | COMPLETED | NO_ANSWER | BUSY | FAILED |
                                            -- AUTH_FAILED | REJECTED_CALLER | CANCELLED | TIMEOUT
    authenticated     INTEGER NOT NULL DEFAULT 0,
    pin_failures      INTEGER NOT NULL DEFAULT 0,
    state             TEXT NOT NULL DEFAULT '{}',
    outcome           TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    ended_at          TEXT
);

-- Owner answers to a project's pending human decisions, given through the owner-only Telegram chat while
-- Jarvis plans the next canonical task (core/planning.py). One answer per (project, task, decision); a
-- changed decision text in the registry is a new decision. An answer authorizes nothing by itself.
CREATE TABLE IF NOT EXISTS owner_decisions (
    project       TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    decision_key  TEXT NOT NULL,            -- sha256 of the registry's decision text (16 hex)
    question      TEXT NOT NULL,
    answer        TEXT NOT NULL,
    basis         TEXT,                     -- the documented option chosen, if any
    actor         TEXT NOT NULL,
    request_id    TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (project, task_id, decision_key)
);

-- Formal acceptance of a roadmap task whose work was committed outside Jarvis (core/verification.py): recorded only
-- after a verification run's Reviewer PASS on exactly that commit AND the owner's `accept_task` approval. One row
-- per (project, task); the project's progress (core/planning.accepted_progress) follows it. No code is committed.
CREATE TABLE IF NOT EXISTS task_acceptances (
    project       TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    commit_sha    TEXT NOT NULL,            -- the verified commit (the end of the reviewed range)
    base_commit   TEXT NOT NULL,            -- the previous accepted commit (the start of the reviewed range)
    task_run_id   TEXT NOT NULL,            -- the verification run (kind 'verify')
    review_id     TEXT,
    approval_id   TEXT NOT NULL,
    actor         TEXT NOT NULL,
    accepted_at   TEXT NOT NULL,
    PRIMARY KEY (project, task_id)
);

-- Natural-language Telegram conversation (core/chat.py): the durable dialogue Claude interprets each owner
-- message against (owner messages, Jarvis replies and Jarvis's own remote-delegation notices). Context only:
-- nothing in it authorizes anything.
CREATE TABLE IF NOT EXISTS chat_turns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    role        TEXT NOT NULL,              -- owner | jarvis
    text        TEXT NOT NULL,
    intent      TEXT,
    project     TEXT,
    created_at  TEXT NOT NULL
);

-- Owner messages (core/chat.py), recorded on arrival and answered strictly in order; kept while Claude cannot
-- interpret them, never guessed at and never expired.
CREATE TABLE IF NOT EXISTS chat_pending (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    text        TEXT NOT NULL,
    actor       TEXT NOT NULL,
    status      TEXT NOT NULL,              -- WAITING | WORKING | ACTING | DONE
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    worker_pid  INTEGER,                    -- process handling it (WORKING/ACTING)
    worker_at   TEXT,
    told        INTEGER NOT NULL DEFAULT 0, -- the owner was told it waits for Claude
    error       TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

-- Continuous observation of the owner's own work (core/watch.py, owner requirement 2026-10-23).
-- session_index: the incremental structural digest of each Claude Code session file (core/manual_work.Digest):
-- task ids with their time, edited paths, test labels/outcomes, claims, turn structure. Never session text.
CREATE TABLE IF NOT EXISTS session_index (
    path        TEXT PRIMARY KEY,
    profile     TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    size        INTEGER NOT NULL,
    data        TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Commits the owner made outside Jarvis, bound to the roadmap task they complete. An owner commit is progress
-- (core/progress.py); verification is optional and recorded elsewhere (task_acceptances).
CREATE TABLE IF NOT EXISTS owner_commits (
    project       TEXT NOT NULL,
    sha           TEXT NOT NULL,
    task_id       TEXT,                     -- NULL: not bound (yet)
    basis         TEXT NOT NULL,            -- message | session | owner | none (a fix that is not a task)
    session       TEXT,                     -- profile:session of the session that did the work, if known
    subject       TEXT NOT NULL,
    committed_at  TEXT NOT NULL,
    recorded_at   TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'LIVE',   -- LIVE | ORPHANED (no longer in the history)
    asked         INTEGER NOT NULL DEFAULT 0,      -- the owner was asked which task it belongs to
    PRIMARY KEY (project, sha)
);

-- What happened in each project, as facts (no text): sessions starting/working/stopping, the task in progress,
-- uncommitted work, commits. Answers "where did I leave off?" and "what did I do?".
CREATE TABLE IF NOT EXISTS work_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    project   TEXT NOT NULL,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,              -- session_busy | session_idle | session_stopped | task | work | commit
    session   TEXT,
    task_id   TEXT,
    detail    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS work_events_project ON work_events(project, id);

-- Business research reports (core/research.py, owner requirement 2026-11-03): one look at a business on the
-- internet per job; the report and screenshots are kept in report_dir (raporlar/arastirma/, not in git).
CREATE TABLE IF NOT EXISTS research_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    subject     TEXT NOT NULL,              -- the business as the owner named it
    actor       TEXT NOT NULL,
    status      TEXT NOT NULL,              -- QUEUED | RUNNING | ASKED (which business?) | DONE | FAILED
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT NOT NULL,
    worker_pid  INTEGER,
    worker_at   TEXT,
    report_dir  TEXT,
    summary     TEXT,                       -- one plain line of the result
    detail      TEXT,                       -- why it waits or failed, or Jarvis's question
    told        INTEGER NOT NULL DEFAULT 0, -- the owner was told it waits for a Claude account
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""


def connect(db_file: Path | None = None) -> sqlite3.Connection:
    path = db_file or DB_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Columns added after a table was first created (ALTER TABLE ... ADD COLUMN, idempotent).
MIGRATIONS: list[tuple[str, str, str]] = [
    ("claude_runs", "owner_pid", "INTEGER"),          # Jarvis process that started the run (Phase C recovery)
    ("task_runs", "runner_pid", "INTEGER"),           # Jarvis process executing the task run
    ("task_runs", "runner_host", "TEXT"),
    ("task_runs", "runner_started_at", "TEXT"),
    ("task_runs", "kind", "TEXT NOT NULL DEFAULT 'task'"),     # task | continuation
    ("task_runs", "continuation_package_id", "TEXT"),
    ("task_runs", "resume_at", "TEXT"),               # Phase C3: when a paused run may continue (structured)
    ("task_runs", "resume_basis", "TEXT"),            # what resume_at is based on, or why there is none
    ("task_runs", "retry_of", "TEXT"),                # paused run this automatic retry continues
    ("task_runs", "retry_index", "INTEGER NOT NULL DEFAULT 0"),
    ("task_runs", "pause_fingerprint", "TEXT"),       # workspace state when the wait was planned
    ("task_runs", "plan_id", "TEXT"),                 # Phase C6: owner-authorized task range
    ("task_runs", "plan_index", "INTEGER"),
    ("task_runs", "commit_sha", "TEXT"),              # Phase C6: verified commit of an accepted task
    ("chat_pending", "worker_pid", "INTEGER"),        # queued owner messages (core/chat.py)
    ("chat_pending", "worker_at", "TEXT"),
    ("chat_pending", "told", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_pending", "error", "TEXT"),
    ("research_jobs", "kind", "TEXT NOT NULL DEFAULT 'business'"),   # business | question (core/research.py)
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            except sqlite3.OperationalError as e:  # a concurrent connection added it first
                if "duplicate column" not in str(e).lower():
                    raise
    # A paused run can be retried at most once, even by two concurrent Jarvis processes (Phase C3).
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS task_runs_retry_of ON task_runs(retry_of) "
                 "WHERE retry_of IS NOT NULL")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
