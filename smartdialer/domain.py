"""Core domain types: agent/call states, ranks, and the transition guard.

Design notes
------------
* Call transitions are guarded by a *monotonic rank*: an inbound event is
  applied only if it moves the call strictly forward. This makes the system
  robust to duplicate, late, and out-of-order provider events without any
  per-provider knowledge (e.g. ``COMPLETED, ANSWERED, RINGING`` applies the
  COMPLETED and drops the stragglers).
* Terminal states are absorbing: nothing can transition out of them.
"""
from __future__ import annotations

from enum import Enum


class AgentState(str, Enum):
    OFFLINE = "OFFLINE"
    AVAILABLE = "AVAILABLE"
    RESERVED = "RESERVED"
    DIALING = "DIALING"
    CONNECTED = "CONNECTED"
    WRAP_UP = "WRAP_UP"
    PAUSED = "PAUSED"


class CallState(str, Enum):
    QUEUED = "QUEUED"
    RESERVED = "RESERVED"
    INITIATED = "INITIATED"
    RINGING = "RINGING"
    ANSWERED = "ANSWERED"
    CONNECTED = "CONNECTED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


CALL_RANK = {
    CallState.QUEUED: 0,
    CallState.RESERVED: 1,
    CallState.INITIATED: 2,
    CallState.RINGING: 3,
    CallState.ANSWERED: 4,
    CallState.CONNECTED: 5,
    CallState.COMPLETED: 6,
    CallState.FAILED: 6,
    CallState.CANCELLED: 6,
}

TERMINAL_CALL_STATES = {CallState.COMPLETED, CallState.FAILED, CallState.CANCELLED}

IN_FLIGHT_CALL_STATES = (
    CallState.QUEUED,
    CallState.RESERVED,
    CallState.INITIATED,
    CallState.RINGING,
)


def transition_allowed(current: CallState, new: CallState) -> bool:
    """Monotonic-rank transition guard.

    * Terminal states are absorbing.
    * A transition is applied only when ``rank(new) > rank(current)``, which
      tolerates lost intermediate events (INITIATED -> ANSWERED is fine when
      the RINGING event was dropped) while rejecting anything that would move
      a call backwards (a late RINGING after COMPLETED is dropped).
    """
    if current in TERMINAL_CALL_STATES:
        return False
    return CALL_RANK[new] > CALL_RANK[current]
