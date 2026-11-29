"""Durable human approvals (Phase B): single-use, scoped, expiring, nonce-bound.

- Only the sha256 of the nonce is stored; the nonce goes to the operator channel (Telegram
  button / CLI output) once.
- answer(): the approval must be PENDING and unexpired, and the nonce must match (constant-time).
  Unknown, expired, replayed or forged answers are refused. Silence is never approval.
- consume(): the action that needs the approval atomically flips APPROVED -> USED, and only if
  the operation and scope match exactly. A second consume fails.
- High-risk operations cannot be approved by voice (local API contract). The Phase D phone channel is
  different: a PIN-authenticated call bound to the approval may approve or refuse any risk level.
- answer_verified() (Phase D): a channel that cannot carry the nonce (a telephone call) answers through
  its own verification, run inside the same transaction; every other rule is identical.
- reissue_nonce() (Phase D): a phone-first approval is offered on Telegram only after the call failed; its
  buttons then carry a fresh nonce (the first one was never delivered anywhere).
"""
from __future__ import annotations
import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal, Optional

from .audit import log_event
from .db import transaction

Risk = Literal["routine", "elevated", "high"]
Channel = Literal["telegram", "cli", "voice", "local_ui", "phone"]


class ApprovalError(RuntimeError):
    pass


@dataclass
class Approval:
    approval_id: str
    project: str
    operation: str
    scope: str
    reason_tr: str
    consequences_tr: str
    risk: str
    created_at: str
    expires_at: str
    status: str
    answered_by: Optional[str]
    answered_channel: Optional[str]
    answered_at: Optional[str]
    used_at: Optional[str]


def _h(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create(conn: sqlite3.Connection, project: str, operation: str, scope: str, reason_tr: str,
           consequences_tr: str, risk: Risk = "elevated", ttl_s: int = 3600,
           now: Optional[datetime] = None) -> tuple[str, str]:
    now = now or _now()
    approval_id, nonce = secrets.token_hex(6), secrets.token_hex(8)
    with transaction(conn):
        conn.execute(
            "INSERT INTO approvals(approval_id, nonce_sha256, project, operation, scope, reason_tr, consequences_tr, "
            "risk, created_at, expires_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')",
            (approval_id, _h(nonce), project, operation, scope, reason_tr, consequences_tr, risk, now.isoformat(),
             (now + timedelta(seconds=ttl_s)).isoformat()))
        log_event(conn, "approval_requested", project, {"approval_id": approval_id, "operation": operation,
                                                         "scope": scope, "risk": risk, "ttl_s": ttl_s})
    return approval_id, nonce


def get(conn: sqlite3.Connection, approval_id: str) -> Optional[Approval]:
    row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
    return Approval(**{k: row[k] for k in row.keys() if k != "nonce_sha256"}) if row else None


def answer(conn: sqlite3.Connection, approval_id: str, nonce: str, decision: Literal["approve", "reject"],
           actor: str, channel: Channel, now: Optional[datetime] = None) -> tuple[bool, str]:
    return _answer(conn, approval_id, decision, actor, channel, now,
                   lambda row: None if hmac.compare_digest(row["nonce_sha256"], _h(nonce or "")) else
                   "Onay doğrulanamadı.")


def answer_verified(conn: sqlite3.Connection, approval_id: str, decision: Literal["approve", "reject"], actor: str,
                    channel: Channel, verify: Callable[[sqlite3.Row], Optional[str]],
                    now: Optional[datetime] = None) -> tuple[bool, str]:
    """For a channel that proves the owner's identity itself (Phase D phone call: Jarvis-placed or
    allowlisted call, PIN, call bound to this approval). `verify(row)` returns an error or None; it runs
    inside the answer's transaction."""
    return _answer(conn, approval_id, decision, actor, channel, now, verify)


def _answer(conn: sqlite3.Connection, approval_id: str, decision: str, actor: str, channel: Channel,
            now: Optional[datetime], verify: Callable[[sqlite3.Row], Optional[str]]) -> tuple[bool, str]:
    now = now or _now()
    with transaction(conn):
        row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        ok, msg = False, ""
        if row is None:
            msg = "Onay bulunamadı."
        elif (err := verify(row)) is not None:
            msg = err
        elif row["status"] != "PENDING":
            msg = f"Onay zaten sonuçlanmış ({row['status']})."
        elif datetime.fromisoformat(row["expires_at"]) <= now:
            conn.execute("UPDATE approvals SET status = 'EXPIRED' WHERE approval_id = ?", (approval_id,))
            msg = "Onayın süresi dolmuş."
        elif channel == "voice" and row["risk"] == "high":
            msg = "Yüksek riskli işlemler sesle onaylanamaz; Telegram'dan onayla."
        else:
            status = "APPROVED" if decision == "approve" else "REJECTED"
            conn.execute("UPDATE approvals SET status = ?, answered_by = ?, answered_channel = ?, answered_at = ? "
                         "WHERE approval_id = ? AND status = 'PENDING'",
                         (status, actor, channel, now.isoformat(), approval_id))
            ok, msg = True, "Onaylandı." if status == "APPROVED" else "Reddedildi."
        log_event(conn, "approval_answer", row["project"] if row else "jarvis",
                  {"approval_id": approval_id, "decision": decision, "accepted": ok, "actor": actor,
                   "channel": channel, "risk": row["risk"] if row else None, "message": msg})
    return ok, msg


def reissue_nonce(conn: sqlite3.Connection, approval_id: str, now: Optional[datetime] = None) -> Optional[str]:
    """New nonce for a still-PENDING, unexpired approval; the old one stops working. None otherwise."""
    now, nonce = now or _now(), secrets.token_hex(8)
    with transaction(conn):
        cur = conn.execute("UPDATE approvals SET nonce_sha256 = ? WHERE approval_id = ? AND status = 'PENDING' "
                           "AND expires_at > ?", (_h(nonce), approval_id, now.isoformat()))
        if cur.rowcount != 1:
            return None
        row = conn.execute("SELECT project FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        log_event(conn, "approval_nonce_reissued", row["project"], {"approval_id": approval_id})
    return nonce


def consume(conn: sqlite3.Connection, approval_id: str, operation: str, scope: str,
            now: Optional[datetime] = None) -> Approval:
    now = now or _now()
    with transaction(conn):
        row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if row is None:
            raise ApprovalError("approval not found")
        if row["operation"] != operation or row["scope"] != scope:
            raise ApprovalError("approval does not cover this operation/scope")
        if row["status"] != "APPROVED":
            raise ApprovalError(f"approval is {row['status']}, not APPROVED")
        if datetime.fromisoformat(row["expires_at"]) <= now:
            conn.execute("UPDATE approvals SET status = 'EXPIRED' WHERE approval_id = ?", (approval_id,))
            raise ApprovalError("approval expired before use")
        cur = conn.execute("UPDATE approvals SET status = 'USED', used_at = ? WHERE approval_id = ? AND status = "
                           "'APPROVED'", (now.isoformat(), approval_id))
        if cur.rowcount != 1:
            raise ApprovalError("approval already used")
        log_event(conn, "approval_used", row["project"], {"approval_id": approval_id, "operation": operation})
    return get(conn, approval_id)
