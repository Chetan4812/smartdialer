"""Call Allocator: the ONLY component that talks to telecom providers, and it
only ever acts on a SafetyController grant (an integer it did not compute).

Progressive mode: reserve the agent FIRST (atomic CAS), then dial. If no
agent can be reserved, the borrower goes back to the queue -- so it is
structurally impossible to have more agent-bound calls than agents.

Predictive mode: calls start unbound; the engine binds an agent at ANSWERED
time (or records an abandonment if none is free).
"""
from __future__ import annotations

import uuid

from .domain import AgentState, CallState
from .providers import ProviderError


class CallAllocator:
    def __init__(self, store, worker_id: str = "worker-1", lease_ttl: float = 45.0, ring_deadline: float = 60.0):
        self.store = store
        self.worker_id = worker_id
        self.lease_ttl = lease_ttl
        self.ring_deadline = ring_deadline

    def start_calls(self, granted: int, mode: str, now: float, outcome_fn, pick_provider, record_attempt) -> int:
        """Start up to ``granted`` calls. Returns how many were actually initiated."""
        started = 0
        for _ in range(granted):
            borrower_id = self.store.reserve_borrower(self.worker_id, now)
            if borrower_id is None:
                break  # campaign exhausted

            agent_id = None
            if mode == "progressive":
                agent_id = self.store.reserve_agent(self.worker_id, now, self.lease_ttl)
                if agent_id is None:
                    self.store.finish_borrower(borrower_id, requeue=True)
                    break  # no agent -> no call. The invariant, enforced.

            call_id = f"call-{uuid.uuid4().hex[:10]}"
            provider = pick_provider(now)
            self.store.create_call(
                call_id, borrower_id, agent_id, mode, provider.name, now, now + self.ring_deadline
            )
            self.store.apply_event(f"local:{call_id}:RESERVED", call_id, CallState.RESERVED, now)

            try:
                pcid = provider.initiate_call(call_id, idempotency_key=call_id, outcome=outcome_fn(), now=now)
            except ProviderError:
                record_attempt(provider.name, False, now)
                self.store.apply_event(f"local:{call_id}:FAILED", call_id, CallState.FAILED, now)
                if agent_id:
                    self.store.cas_agent(agent_id, [AgentState.RESERVED], AgentState.AVAILABLE)
                self.store.finish_borrower(borrower_id, requeue=True)
                continue

            record_attempt(provider.name, True, now)
            self.store.set_provider_call(call_id, pcid)
            self.store.apply_event(f"local:{call_id}:INITIATED", call_id, CallState.INITIATED, now)
            if agent_id:
                self.store.cas_agent(
                    agent_id,
                    [AgentState.RESERVED],
                    AgentState.DIALING,
                    reserved_by=self.worker_id,
                    lease_expires_at=now + self.lease_ttl,
                )
            started += 1
        return started
