"""Telecom provider interface + two mock providers with different behaviour.

The dialer only ever sees ``initiate_call()`` and ``poll_events()``. All the
ugliness (latency, failures, timeouts, duplicate events, out-of-order
delivery) is a property of the mock, not something the dialer knows about.

* ``providerA``: fast, reliable, ordered, low failure rate.
* ``providerB``: slow, occasional timeouts, ~10% duplicate events, delivery
  jitter that reorders events.

Event ids are stable per (provider_call_id, type), so a duplicated event
carries the same id -- exactly what a real webhook retry looks like.
"""
from __future__ import annotations

import heapq
import itertools
import uuid
from dataclasses import dataclass, field


class ProviderError(Exception):
    pass


class ProviderTimeout(ProviderError):
    pass


@dataclass(order=True)
class ScheduledEvent:
    deliver_at: float
    seq: int
    event_id: str = field(compare=False)
    provider_call_id: str = field(compare=False)
    type: str = field(compare=False)  # RINGING | ANSWERED | FAILED | COMPLETED


class MockProvider:
    def __init__(
        self,
        name: str,
        rng,
        *,
        setup_range: tuple[float, float] = (0.3, 0.8),
        fail_rate: float = 0.01,
        timeout_rate: float = 0.0,
        duplicate_rate: float = 0.0,
        reorder_jitter: float = 0.0,
    ):
        self.name = name
        self.rng = rng
        self.setup_range = setup_range
        self.fail_rate = fail_rate
        self.timeout_rate = timeout_rate
        self.duplicate_rate = duplicate_rate
        self.reorder_jitter = reorder_jitter
        self.outage = False  # flip to True to simulate a full outage
        self._heap: list[ScheduledEvent] = []
        self._seq = itertools.count()
        self._initiated: dict[str, str] = {}  # idempotency_key -> provider_call_id

    # ------------------------------------------------------------------ api
    def initiate_call(self, call_id: str, idempotency_key: str, outcome: dict, now: float) -> str:
        """Start an outbound call. Idempotent per ``idempotency_key``.

        ``outcome`` describes what the borrower will do (decided by the
        campaign simulation, not the provider): answered?, ring_time, talk_time.
        """
        if idempotency_key in self._initiated:
            return self._initiated[idempotency_key]  # retry-safe: same call
        if self.outage or self.rng.random() < self.timeout_rate:
            raise ProviderTimeout(f"{self.name} timed out")
        pcid = f"{self.name}-{uuid.uuid4().hex[:8]}"
        self._initiated[idempotency_key] = pcid
        setup = self.rng.uniform(*self.setup_range)
        t = now + setup
        if self.rng.random() < self.fail_rate:
            self._emit(t, pcid, "FAILED")
            return pcid
        self._emit(t, pcid, "RINGING")
        if outcome["answered"]:
            t_answer = t + outcome["ring_time"]
            self._emit(t_answer, pcid, "ANSWERED")
            self._emit(t_answer + outcome["talk_time"], pcid, "COMPLETED")
        else:
            self._emit(t + outcome["ring_time"], pcid, "FAILED")  # no answer
        return pcid

    def poll_events(self, now: float) -> list[ScheduledEvent]:
        """Deliver every event whose (jittered) delivery time has passed."""
        out: list[ScheduledEvent] = []
        while self._heap and self._heap[0].deliver_at <= now:
            out.append(heapq.heappop(self._heap))
        return out

    # ------------------------------------------------------------- internal
    def _emit(self, at: float, pcid: str, type_: str) -> None:
        event_id = f"{pcid}:{type_}"  # stable id: retries share the same id
        jitter = self.rng.uniform(0.0, self.reorder_jitter)
        heapq.heappush(
            self._heap, ScheduledEvent(at + jitter, next(self._seq), event_id, pcid, type_)
        )
        if self.rng.random() < self.duplicate_rate:  # webhook retry
            heapq.heappush(
                self._heap,
                ScheduledEvent(
                    at + jitter + self.rng.uniform(0.5, 3.0), next(self._seq), event_id, pcid, type_
                ),
            )


def provider_a(rng) -> MockProvider:
    return MockProvider("providerA", rng, setup_range=(0.3, 0.8), fail_rate=0.01)


def provider_b(rng) -> MockProvider:
    return MockProvider(
        "providerB",
        rng,
        setup_range=(1.0, 4.0),
        fail_rate=0.08,
        timeout_rate=0.05,
        duplicate_rate=0.10,
        reorder_jitter=1.5,
    )
