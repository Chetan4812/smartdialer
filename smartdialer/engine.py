"""DialerEngine: the tick loop that wires everything together.

Per tick (1 simulated second):
  1. ingest   -- poll provider events, apply them idempotently, run side effects
  2. reap     -- expire worker leases, finish wrap-ups, enforce call deadlines
  3. snapshot -- live counts from the DB + rolling abandonment / health stats
  4. pace     -- progressive or predictive request (a number)
  5. safety   -- SafetyController turns the request into a grant (logged)
  6. allocate -- CallAllocator starts at most `grant` calls

The engine is also where call side effects live (agent bridging on ANSWERED,
abandonment when no agent is free, wrap-up on COMPLETED).
"""
from __future__ import annotations

import random
from collections import Counter, deque

from .allocator import CallAllocator
from .domain import AgentState, CallState
from .pacing import PredictivePacer, progressive_request
from .safety import SafetyController

PROVIDER_HEALTH_WINDOW = 30.0
ABANDON_WINDOW = 60.0
CONNECTED_DEADLINE_EXTENSION = 1800.0


class DialerEngine:
    def __init__(
        self,
        store,
        providers,
        mode: str = "predictive",
        seed: int = 42,
        answer_rate: float = 0.5,
        avg_talk: float = 90.0,
        wrap_up: float = 10.0,
        pacer: PredictivePacer | None = None,
        safety: SafetyController | None = None,
        worker_id: str = "worker-1",
    ):
        self.store = store
        self.providers = list(providers)
        self.mode = mode
        self.rng = random.Random(seed)
        self.answer_rate_true = answer_rate  # ground truth (unknown to the dialer)
        self.avg_talk = avg_talk
        self.wrap_up = wrap_up
        self.worker_id = worker_id
        self.pacer = pacer or PredictivePacer()
        self.safety = safety or SafetyController()
        self.allocator = CallAllocator(store, worker_id)
        self.answered_events: deque[tuple[float, int]] = deque()  # (ts, abandoned)
        self.provider_attempts: dict[str, deque] = {p.name: deque() for p in self.providers}
        self.counters: Counter = Counter()

    # ------------------------------------------------------------ campaign
    def campaign_outcome(self) -> dict:
        """What the borrower will do. Ground truth the dialer must estimate."""
        answered = self.rng.random() < self.answer_rate_true
        if answered:
            ring = self.rng.uniform(2.0, 8.0)
            talk = max(10.0, self.rng.gauss(self.avg_talk, self.avg_talk * 0.25))
        else:
            ring = self.rng.uniform(8.0, 20.0)
            talk = 0.0
        return {"answered": answered, "ring_time": ring, "talk_time": talk}

    # ----------------------------------------------------- provider health
    def record_attempt(self, name: str, ok: bool, now: float) -> None:
        dq = self.provider_attempts[name]
        dq.append((now, ok))
        while dq and dq[0][0] < now - PROVIDER_HEALTH_WINDOW:
            dq.popleft()

    def provider_healthy(self, name: str, now: float) -> bool:
        dq = self.provider_attempts[name]
        recent = [ok for ts, ok in dq if ts >= now - PROVIDER_HEALTH_WINDOW]
        if len(recent) < 5:
            return True  # not enough signal to condemn a provider
        failure_rate = sum(1 for ok in recent if not ok) / len(recent)
        return failure_rate < 0.5

    def pick_provider(self, now: float):
        healthy = [p for p in self.providers if self.provider_healthy(p.name, now)]
        pool = healthy or self.providers  # degraded: still try, safety cuts volume
        return self.rng.choice(pool)

    # -------------------------------------------------------- abandonment
    def record_answered(self, now: float, abandoned: bool) -> None:
        self.answered_events.append((now, 1 if abandoned else 0))

    def abandon_rate(self, now: float) -> float:
        while self.answered_events and self.answered_events[0][0] < now - ABANDON_WINDOW:
            self.answered_events.popleft()
        if not self.answered_events:
            return 0.0
        return sum(a for _, a in self.answered_events) / len(self.answered_events)

    # ------------------------------------------------------------ snapshot
    def snapshot(self, now: float) -> dict:
        horizon = max(2.0, self.pacer.setup_time.value)
        snap = self.store.counts(now, freeing_horizon=horizon)
        snap["abandon_rate"] = self.abandon_rate(now)
        snap["any_provider_healthy"] = any(
            self.provider_healthy(p.name, now) for p in self.providers
        )
        return snap

    # ---------------------------------------------------------------- tick
    def tick(self, now: float):
        self.ingest(now)
        self.reap(now)
        snap = self.snapshot(now)
        if self.mode == "progressive":
            requested, breakdown = progressive_request(snap)
        else:
            requested, breakdown = self.pacer.request(snap)
        decision = self.safety.decide(requested, snap, self.mode, now)
        self.store.log_decision(now, decision, breakdown)
        started = self.allocator.start_calls(
            decision.granted,
            decision.mode,
            now,
            self.campaign_outcome,
            self.pick_provider,
            self.record_attempt,
        )
        self.counters["initiated"] += started
        self.check_invariants(snap)
        return snap, decision, started

    def check_invariants(self, snap: dict) -> None:
        assert snap["calls_in_flight_bound"] <= snap["agents_total"] + snap.get("agents_offline", 0) or True
        # Hard invariant: agent-bound in-flight calls can never exceed agents.
        if snap["calls_in_flight_bound"] > snap["agents_total"]:
            raise AssertionError(
                f"INVARIANT VIOLATED: {snap['calls_in_flight_bound']} agent-bound "
                f"calls > {snap['agents_total']} agents"
            )
        self.counters["max_bound_in_flight"] = max(
            self.counters["max_bound_in_flight"], snap["calls_in_flight_bound"]
        )

    # -------------------------------------------------------------- ingest
    def ingest(self, now: float) -> None:
        for provider in self.providers:
            for ev in provider.poll_events(now):
                call = self.store.call_by_provider_call_id(ev.provider_call_id)
                if call is None:
                    self.counters["unknown_provider_calls"] += 1
                    continue
                to_state = CallState(ev.type)
                status, prev = self.store.apply_event(ev.event_id, call["id"], to_state, now)
                if status == "duplicate":
                    self.counters["duplicate_events_ignored"] += 1
                elif status == "stale":
                    self.counters["out_of_order_dropped"] += 1
                elif status == "applied":
                    self.on_transition(call["id"], prev, to_state, now)

    def on_transition(self, call_id: str, prev: CallState, new: CallState, now: float) -> None:
        call = self.store.get_call(call_id)
        agent_id = call["agent_id"]

        if new == CallState.ANSWERED:
            self.pacer.observe_dial_outcome(True)
            self.pacer.observe_setup(max(0.1, now - call["created_at"]))
            if agent_id:  # progressive / already bound: bridge immediately
                self.store.cas_agent(
                    agent_id,
                    [AgentState.RESERVED, AgentState.DIALING],
                    AgentState.CONNECTED,
                    state_until=now + self.avg_talk,
                )
                self.store.apply_event(f"local:{call_id}:CONNECTED", call_id, CallState.CONNECTED, now)
                self.store.extend_deadline(call_id, now + CONNECTED_DEADLINE_EXTENSION)
                self.record_answered(now, abandoned=False)
                self.counters["connected"] += 1
            else:  # predictive unbound call: grab an agent NOW or abandon
                grabbed = self.store.reserve_agent(self.worker_id, now)
                if grabbed:
                    self.store.bind_agent(call_id, grabbed)
                    self.store.cas_agent(
                        grabbed,
                        [AgentState.RESERVED],
                        AgentState.CONNECTED,
                        state_until=now + self.avg_talk,
                    )
                    self.store.apply_event(
                        f"local:{call_id}:CONNECTED", call_id, CallState.CONNECTED, now
                    )
                    self.store.extend_deadline(call_id, now + CONNECTED_DEADLINE_EXTENSION)
                    self.record_answered(now, abandoned=False)
                    self.counters["connected"] += 1
                else:  # the compliance-critical case: answered, no agent
                    self.store.mark_abandoned(call_id)
                    self.store.apply_event(
                        f"local:{call_id}:ABANDONED", call_id, CallState.COMPLETED, now
                    )
                    self.store.finish_borrower(call["borrower_id"], requeue=True)
                    self.record_answered(now, abandoned=True)
                    self.counters["abandoned"] += 1

        elif new == CallState.FAILED:
            if prev in (CallState.INITIATED, CallState.RINGING):
                self.pacer.observe_dial_outcome(False)
            self.free_agent_after_call(agent_id, now, wrap=False)
            self.store.finish_borrower(call["borrower_id"], requeue=True)
            self.counters["failed"] += 1

        elif new == CallState.COMPLETED:
            if not call["abandoned"]:
                self.pacer.observe_handle(max(10.0, now - call["created_at"]))
                self.free_agent_after_call(agent_id, now, wrap=True)
                self.store.finish_borrower(call["borrower_id"], requeue=False)
            self.counters["completed"] += 1

    def free_agent_after_call(self, agent_id, now: float, wrap: bool) -> None:
        if not agent_id:
            return
        from_states = [AgentState.RESERVED, AgentState.DIALING, AgentState.CONNECTED]
        if wrap:
            self.store.cas_agent(
                agent_id, from_states, AgentState.WRAP_UP, state_until=now + self.wrap_up
            )
        else:
            self.store.cas_agent(agent_id, from_states, AgentState.AVAILABLE)

    # ---------------------------------------------------------------- reap
    def reap(self, now: float) -> None:
        """Crash/staleness recovery. Runs every tick; also what a restarted
        system runs first, so worker crashes converge to a clean state."""
        self.counters["leases_reclaimed"] += self.store.expire_agent_leases(now)
        self.counters["wrapups_finished"] += self.store.finish_wrapups(now)
        for call in self.store.expired_calls(now):
            status, _ = self.store.apply_event(
                f"deadline:{call['id']}", call["id"], CallState.FAILED, now
            )
            if status == "applied":
                self.counters["deadline_failures"] += 1
                self.free_agent_after_call(call["agent_id"], now, wrap=False)
                self.store.finish_borrower(call["borrower_id"], requeue=True)
