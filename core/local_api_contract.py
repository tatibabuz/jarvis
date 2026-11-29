"""Local API contract between the Jarvis core and the jarvis-windows voice assistant.

STATUS: contract only. No server is started in Phase A.

Transport
- HTTP/1.1 on 127.0.0.1:57291 only. Requests from any non-loopback peer are rejected.
- Header `Authorization: Bearer <token>`; token stored in Windows Credential Manager
  under service "jarvis-dev-bridge", name "local_api_token". The voice assistant reads it
  from the same store; it is never written to disk or logs.
- All human-facing strings are Turkish (`*_tr`). Responses never contain diffs, raw logs,
  secrets or full prompts.

Endpoints
- GET  /v1/status                   -> StatusResponse
- POST /v1/ownership                -> OwnershipResponse   (body: OwnershipRequest)
- GET  /v1/approvals/pending        -> PendingApprovalsResponse
- POST /v1/approvals/{approval_id}  -> ApprovalAnswerResponse (body: ApprovalAnswerRequest)

Rules the server will enforce (Phase B/C)
- `takeover` from the voice assistant creates the same explicit authorization as the
  Telegram Accept button; it is never inferred from idleness.
- `release` stops scheduling new agent turns immediately and returns HANDOFF_READY once the
  current safe operation has finished.
- Approval answers are single-use: approval_id + nonce must match an open, unexpired
  approval; replays, expired or unknown IDs return accepted=false.
- Voice confirmations of high-risk operations (push, deploy, destructive git) are refused
  and redirected to Telegram.
"""
from __future__ import annotations
from typing import Literal, Optional

from pydantic import BaseModel

from .ownership import OwnershipState

LOCAL_API_HOST = "127.0.0.1"
LOCAL_API_PORT = 57291


class StatusResponse(BaseModel):
    ownership: OwnershipState
    active_project: Optional[str]
    current_task: Optional[str]
    workflow_stage: str
    last_review_decision: Optional[str]
    pending_approvals: int
    summary_tr: str
    updated_at: str


class OwnershipRequest(BaseModel):
    project_id: str
    action: Literal["takeover", "release", "pause", "emergency_stop"]
    request_id: str  # client-generated UUID; duplicate request_ids are ignored


class OwnershipResponse(BaseModel):
    accepted: bool
    ownership: OwnershipState
    message_tr: str


class PendingApproval(BaseModel):
    approval_id: str
    project_id: str
    operation: str
    scope: str
    reason_tr: str
    consequences_tr: str
    risk: Literal["routine", "elevated", "high"]
    expires_at: str
    voice_allowed: bool


class PendingApprovalsResponse(BaseModel):
    approvals: list[PendingApproval]


class ApprovalAnswerRequest(BaseModel):
    nonce: str
    answer: Literal["approve", "reject"]
    channel: Literal["voice", "local_ui"]


class ApprovalAnswerResponse(BaseModel):
    accepted: bool
    message_tr: str
