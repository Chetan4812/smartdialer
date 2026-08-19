"""Safety Controller: the only gate between pacing and the Call Allocator.

The pacing engine proposes; the Safety Controller disposes. Its invariants
never depend on the prediction being right:

1. Hard cap tied to *live* agent counts (progressive: strictly <= available
   agents; predictive: available + confidence-weighted freeing-soon minus
   unbound in-flight calls).
2. Abandonment budget: if the rolling abandonment rate exceeds the budget,
   grants fall to progressive behaviour for a cool-down window.
3. Provider circuit awareness: if no provider looks healthy, grants are cut.
4. Rate-of-change clamp: grants can grow at most +max_growth per tick, so a
   suddenly optimistic model cannot spike dials.

Every decision is returned with human-readable reasons and persisted, so
"why did it dial 17 and not 10?" is always answerable.
There is no off switch: parameters can only tighten within hard bounds.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SafetyDecision:
    requested: int
    granted: int
    mode: str  # effective mode after any forced fallback
    reasons: list[str] = field(default_factory=list)


class SafetyController:
    def __init__(
        self,
        abandon_budget: float = 0.03,
        cooldown: float = 30.0,
        max_growth: int = 10,
        freeing_confidence: float = 0.3,
    ):
        self.abandon_budget = abandon_budget
        self.cooldown = cooldown
        self.max_growth = max_growth
        self.freeing_confidence = freeing_confidence
        self._last_grant = 0
        self._forced_progressive_until = 0.0

    def decide(self, requested: int, snap: dict, mode: str, now: float) -> SafetyDecision:
        reasons: list[str] = []

        # 1. Abandonment budget -> forced progressive fallback
        abandon_rate = snap.get("abandon_rate", 0.0)
        if (
            mode == "predictive"
            and abandon_rate > self.abandon_budget
            and now >= self._forced_progressive_until
        ):
            self._forced_progressive_until = now + self.cooldown
            reasons.append(
                f"abandon rate {abandon_rate:.1%} > budget {self.abandon_budget:.0%}: "
                f"forcing progressive for {self.cooldown:.0f}s"
            )
        forced = now < self._forced_progressive_until
        effective_mode = "progressive" if (mode == "progressive" or forced) else "predictive"
        if forced and mode == "predictive" and not reasons:
            reasons.append("fallback active: progressive behaviour enforced")

        # 2. Hard cap from live DB counts (never from the model)
        available = snap["agents_available"]
        if effective_mode == "progressive":
            cap = available
            reasons.append(f"hard cap = available agents = {available}")
        else:
            freeing_term = snap["agents_freeing_soon"] * self.freeing_confidence
            if abandon_rate > self.abandon_budget / 2:
                # Early warning: before the budget is spent, stop dialing
                # against *predicted* agent frees. Only live availability counts.
                freeing_term = 0.0
                reasons.append(
                    f"early warning: abandon rate {abandon_rate:.1%} > half budget; "
                    "freeing-soon term disabled"
                )
            cap = int(available + freeing_term - snap["calls_in_flight_unbound"])
            reasons.append(
                f"hard cap = avail {available} + freeing "
                f"{freeing_term:.1f} - unbound in-flight "
                f"{snap['calls_in_flight_unbound']} = {cap}"
            )
        cap = max(0, cap)
        granted = max(0, min(requested, cap))

        # 3. Provider health
        if not snap.get("any_provider_healthy", True):
            quartered = max(0, cap // 4)
            if granted > quartered:
                reasons.append(f"no healthy provider: grant cut {granted} -> {quartered}")
            granted = min(granted, quartered)

        # 4. Rate-of-change clamp
        growth_cap = self._last_grant + self.max_growth
        if granted > growth_cap:
            reasons.append(f"growth clamp: {granted} -> {growth_cap}")
            granted = growth_cap

        if granted < requested and len(reasons) == 1:
            reasons.append(f"reduced request {requested} -> {granted}")
        self._last_grant = granted
        return SafetyDecision(requested=requested, granted=granted, mode=effective_mode, reasons=reasons)
