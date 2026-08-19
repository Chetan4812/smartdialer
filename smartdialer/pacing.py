"""Pacing engines: progressive and predictive.

SAFETY BOUNDARY (structural, not a flag): pacing returns *numbers only*.
This module has no import of the allocator or the providers, so the
predictive algorithm has no code path that could place a call or switch the
Safety Controller off. The only thing it can do is ask.
"""
from __future__ import annotations

import math


class Ewma:
    """Exponentially weighted moving average -- adapts to regime changes."""

    def __init__(self, alpha: float, value: float):
        self.alpha = alpha
        self.value = value

    def update(self, sample: float) -> None:
        self.value = self.alpha * sample + (1 - self.alpha) * self.value


def progressive_request(snap: dict) -> tuple[int, dict]:
    """Progressive: 1 available agent -> 1 agent-bound outbound call."""
    n = max(0, snap["agents_available"])
    return n, {
        "rule": "progressive: one available agent -> one agent-bound call",
        "agents_available": snap["agents_available"],
    }


class PredictivePacer:
    """Explainable EWMA-based over-dialing. No ML, every term is loggable.

    request = ceil( max(0, target_answers - expected_answers_in_flight)
                    / answer_rate * damping )
    where
      target_answers = available_agents + freeing_soon * confidence
      expected_answers_in_flight = unbound in-flight calls * answer_rate
    """

    def __init__(
        self,
        answer_rate: float = 0.5,
        setup_time: float = 3.0,
        handle_time: float = 120.0,
        confidence: float = 0.7,
        damping: float = 0.85,
    ):
        self.answer_rate = Ewma(0.2, answer_rate)
        self.setup_time = Ewma(0.2, setup_time)
        self.handle_time = Ewma(0.1, handle_time)
        self.confidence = confidence
        self.damping = damping

    # ------------------------------------------------------- observations
    def observe_dial_outcome(self, answered: bool) -> None:
        self.answer_rate.update(1.0 if answered else 0.0)

    def observe_setup(self, seconds: float) -> None:
        self.setup_time.update(seconds)

    def observe_handle(self, seconds: float) -> None:
        self.handle_time.update(seconds)

    # ------------------------------------------------------------ request
    def request(self, snap: dict) -> tuple[int, dict]:
        ar = min(0.95, max(0.05, self.answer_rate.value))
        target = snap["agents_available"] + snap["agents_freeing_soon"] * self.confidence
        expected_in_flight = snap["calls_in_flight_unbound"] * ar
        need = max(0.0, target - expected_in_flight)
        n = math.ceil(need / ar * self.damping)
        breakdown = {
            "rule": "predictive: ceil(max(0, target - in_flight*ar) / ar * damping)",
            "answer_rate_ewma": round(ar, 3),
            "setup_time_ewma": round(self.setup_time.value, 2),
            "handle_time_ewma": round(self.handle_time.value, 1),
            "agents_available": snap["agents_available"],
            "agents_freeing_soon": snap["agents_freeing_soon"],
            "confidence": self.confidence,
            "target_answers": round(target, 2),
            "expected_answers_in_flight": round(expected_in_flight, 2),
            "damping": self.damping,
            "requested": n,
        }
        return n, breakdown
