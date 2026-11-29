"""Ownership state machine.

Phase A: always HUMAN_ACTIVE (read-only bridge).
Transitions are defined here but not triggered until Phase B.

Single-owner rule: only one actor (human or Jarvis) may drive the
ShopFlow repository at a time. Enforced via durable state + file lock
in Phase B+.
"""
from enum import Enum


class OwnershipState(str, Enum):
    HUMAN_ACTIVE    = "HUMAN_ACTIVE"    # Default; human controls repo
    HANDOFF_OFFERED = "HANDOFF_OFFERED" # Jarvis offered to take over; awaiting explicit yes
    JARVIS_AUTHORIZED = "JARVIS_AUTHORIZED"  # Human said yes; not yet running
    JARVIS_RUNNING  = "JARVIS_RUNNING"  # Jarvis actively working
    WAITING_APPROVAL = "WAITING_APPROVAL"  # Blocked; awaiting human decision
    PAUSED_RATE_LIMIT = "PAUSED_RATE_LIMIT"  # Usage limit reached; waiting reset
    RETURN_REQUESTED = "RETURN_REQUESTED"  # Human requested control back
    BLOCKED         = "BLOCKED"         # Cannot continue; human must resolve
    HANDOFF_READY   = "HANDOFF_READY"   # Safe to hand back; state persisted


# Valid transitions (enforced in Phase B state machine)
ALLOWED_TRANSITIONS: dict[OwnershipState, set[OwnershipState]] = {
    OwnershipState.HUMAN_ACTIVE:       {OwnershipState.HANDOFF_OFFERED},
    OwnershipState.HANDOFF_OFFERED:    {OwnershipState.JARVIS_AUTHORIZED, OwnershipState.HUMAN_ACTIVE},
    OwnershipState.JARVIS_AUTHORIZED:  {OwnershipState.JARVIS_RUNNING, OwnershipState.HUMAN_ACTIVE},
    OwnershipState.JARVIS_RUNNING:     {OwnershipState.WAITING_APPROVAL, OwnershipState.PAUSED_RATE_LIMIT,
                                        OwnershipState.RETURN_REQUESTED, OwnershipState.BLOCKED,
                                        OwnershipState.HANDOFF_READY},
    # Phase C2: from a paused/waiting task Jarvis may *offer* a continuation (another approval is
    # still required); it can never start one directly. BLOCKED (safety) only returns to the human.
    OwnershipState.WAITING_APPROVAL:   {OwnershipState.JARVIS_RUNNING, OwnershipState.BLOCKED,
                                        OwnershipState.HUMAN_ACTIVE, OwnershipState.HANDOFF_OFFERED},
    # PAUSED_RATE_LIMIT -> JARVIS_AUTHORIZED: only task_flow.run() after the owner's `continue_task` approval of a
    # profile switch Jarvis offered while the task waits (the offer itself leaves the wait in place).
    OwnershipState.PAUSED_RATE_LIMIT:  {OwnershipState.JARVIS_RUNNING, OwnershipState.HUMAN_ACTIVE,
                                        OwnershipState.HANDOFF_OFFERED, OwnershipState.JARVIS_AUTHORIZED},
    OwnershipState.RETURN_REQUESTED:   {OwnershipState.HANDOFF_READY},
    OwnershipState.BLOCKED:            {OwnershipState.HUMAN_ACTIVE},
    # Phase C6: the next task of an owner-approved task range (core/advance.py is the only caller; it
    # refuses once the human acknowledged the handback, returned, or the range is not ACTIVE).
    OwnershipState.HANDOFF_READY:      {OwnershipState.HUMAN_ACTIVE, OwnershipState.JARVIS_AUTHORIZED},
}


def can_transition(current: OwnershipState, target: OwnershipState) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, set())
