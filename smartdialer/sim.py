"""Simulator: scenarios A-D, failure demos, and a basic load test.

Deterministic discrete-event simulation: one tick == one simulated second,
seeded RNG everywhere, so every run is reproducible and explainable.
"""
from __future__ import annotations

import json
import random
import time

from .domain import AgentState, CallState
from .engine import DialerEngine
from .providers import provider_a, provider_b
from .store import Store

SCENARIOS = {
    "A": {"answer_rate": 0.20, "avg_talk": 120.0},
    "B": {"answer_rate": 0.50, "avg_talk": 90.0},
    "C": {"answer_rate": 0.70, "avg_talk": 180.0},
    "D": {"answer_rate": 0.60, "avg_talk": 90.0},  # regime change mid-run
}


def build_engine(
    agents: int = 20,
    borrowers: int = 5000,
    mode: str = "predictive",
    scenario: str = "B",
    seed: int = 42,
    providers: str = "AB",
) -> DialerEngine:
    store = Store()
    store.add_agents(agents)
    store.add_borrowers(borrowers)
    provs = []
    if "A" in providers:
        provs.append(provider_a(random.Random(seed + 1)))
    if "B" in providers:
        provs.append(provider_b(random.Random(seed + 2)))
    params = SCENARIOS[scenario]
    return DialerEngine(
        store,
        provs,
        mode=mode,
        seed=seed,
        answer_rate=params["answer_rate"],
        avg_talk=params["avg_talk"],
    )


def run_sim(
    scenario: str = "B",
    mode: str = "predictive",
    agents: int = 20,
    borrowers: int = 5000,
    duration: int = 600,
    seed: int = 42,
    providers: str = "AB",
    quiet: bool = False,
    print_every: int = 30,
    hook=None,
):
    engine = build_engine(agents, borrowers, mode, scenario, seed, providers)
    util_samples = []
    if not quiet:
        print(f"scenario={scenario} mode={mode} agents={agents} duration={duration}s")
        print(f"{'t':>5} {'mode':<12} {'avail':>5} {'free~':>5} {'req':>5} {'grant':>5} "
              f"{'start':>5} {'conn':>5} {'aband%':>7}  reasons")
    for t in range(duration):
        now = float(t)
        if scenario == "D" and t == duration // 2:
            engine.answer_rate_true = 0.10
            engine.avg_talk = 180.0
            if not quiet:
                print(f"{t:>5} *** REGIME CHANGE: true answer rate 60% -> 10%, talk 90s -> 180s ***")
        if hook:
            hook(engine, t)
        snap, decision, started = engine.tick(now)
        util_samples.append(snap["agents_connected"] / max(1, snap["agents_total"]))
        if not quiet and t % print_every == 0:
            print(
                f"{t:>5} {decision.mode:<12} {snap['agents_available']:>5} "
                f"{snap['agents_freeing_soon']:>5} {decision.requested:>5} "
                f"{decision.granted:>5} {started:>5} {snap['agents_connected']:>5} "
                f"{snap['abandon_rate']:>6.1%}  {decision.reasons[0] if decision.reasons else ''}"
            )
    c = engine.counters
    answered_total = c["connected"] + c["abandoned"]
    summary = {
        "scenario": scenario,
        "mode": mode,
        "agents": agents,
        "duration_s": duration,
        "initiated": c["initiated"],
        "connected": c["connected"],
        "abandoned": c["abandoned"],
        "failed": c["failed"],
        "completed": c["completed"],
        "abandon_rate_overall": round(c["abandoned"] / max(1, answered_total), 4),
        "avg_utilization": round(sum(util_samples) / max(1, len(util_samples)), 4),
        "max_bound_in_flight": c["max_bound_in_flight"],
        "duplicate_events_ignored": c["duplicate_events_ignored"],
        "out_of_order_dropped": c["out_of_order_dropped"],
        "deadline_failures": c["deadline_failures"],
        "leases_reclaimed": c["leases_reclaimed"],
    }
    dupes = engine.store.duplicate_transitions()
    summary["duplicate_state_transitions"] = len(dupes)  # MUST be 0
    if not quiet:
        print("\nSummary:")
        print(json.dumps(summary, indent=2))
    return engine, summary


# ---------------------------------------------------------------- failure demos

def demo_worker_crash() -> dict:
    """Agent reserved > borrower reserved > call initiated > worker crashes.
    On restart the reaper reclaims everything via leases + call deadlines."""
    print("=== Demo: worker crash mid call-setup ===")
    store = Store()
    store.add_agents(3)
    store.add_borrowers(5)
    now = 0.0
    agent_id = store.reserve_agent("worker-1", now, lease_ttl=30.0)
    borrower_id = store.reserve_borrower("worker-1", now)
    call_id = "call-crash-demo"
    store.create_call(call_id, borrower_id, agent_id, "progressive", "providerA", now, deadline=45.0)
    store.apply_event("local:crash:RESERVED", call_id, CallState.RESERVED, now)
    store.apply_event("local:crash:INITIATED", call_id, CallState.INITIATED, now)
    print(f"t=0   worker-1 reserved {agent_id} + {borrower_id}, call INITIATED... then CRASHES")
    print(f"      agent={store.agent_state(agent_id)} call={store.get_call(call_id)['state']} "
          f"borrower={store.borrower_state(borrower_id)}")

    print("t=50  system restarts, reaper runs:")
    engine = DialerEngine(store, [], mode="progressive")
    engine.reap(50.0)
    result = {
        "agent": store.agent_state(agent_id),
        "call": store.get_call(call_id)["state"],
        "borrower": store.borrower_state(borrower_id),
        "leases_reclaimed": engine.counters["leases_reclaimed"],
        "deadline_failures": engine.counters["deadline_failures"],
    }
    print(f"      agent={result['agent']} (freed) call={result['call']} (deadline-failed) "
          f"borrower={result['borrower']} (requeued for retry)")
    return result


def demo_provider_outage(duration: int = 360) -> dict:
    """providerB starts timing out at t=120. Existing calls keep their timers,
    new calls route to providerA, the health check + safety cut volume."""
    print("=== Demo: provider outage at t=120 (providerB 100% timeouts) ===")

    def hook(engine, t):
        if t == 120:
            for p in engine.providers:
                if p.name == "providerB":
                    p.outage = True
            print("t=120 *** providerB OUTAGE begins ***")

    engine, summary = run_sim(
        scenario="B", mode="predictive", agents=15, duration=duration, hook=hook, print_every=30
    )
    healthy_b = engine.provider_healthy("providerB", float(duration))
    print(f"\nproviderB healthy at end? {healthy_b} (breaker open = routed away)")
    summary["providerB_healthy_at_end"] = healthy_b
    return summary


def demo_agent_drop(duration: int = 300) -> dict:
    """100 agents, 40% vanish at t=120. The hard cap is computed from live DB
    counts, so grants collapse on the very next tick."""
    print("=== Demo: 40% of agents disappear at t=120 ===")
    grants_around = {}

    def hook(engine, t):
        if t == 120:
            dropped = engine.store.set_agents_offline(0.4, engine.rng)
            print(f"t=120 *** {dropped} agents went OFFLINE ***")
        if t in (118, 119, 120, 121, 122, 125):
            snap = engine.store.counts(float(t))
            grants_around[t] = snap["agents_available"]

    engine, summary = run_sim(
        scenario="B", mode="predictive", agents=100, duration=duration, hook=hook, print_every=20
    )
    print(f"\navailable agents around the drop: {grants_around}")
    summary["available_around_drop"] = grants_around
    return summary


def demo_duplicates(duration: int = 300) -> dict:
    """providerB duplicates ~10% of events. The idempotency ledger must make
    duplicate state transitions impossible."""
    print("=== Demo: duplicate provider events ===")
    engine, summary = run_sim(
        scenario="B", mode="predictive", agents=15, duration=duration, providers="B", print_every=60
    )
    dupes = engine.store.duplicate_transitions()
    print(f"\nduplicate events ignored: {summary['duplicate_events_ignored']}")
    print(f"duplicate state transitions (MUST be 0): {len(dupes)}")
    assert not dupes, "duplicate transitions found!"
    return summary


def demo_out_of_order(duration: int = 300) -> dict:
    """providerB delivery jitter reorders events. The monotonic rank guard
    must keep every call moving strictly forward."""
    print("=== Demo: out-of-order provider events ===")
    engine, summary = run_sim(
        scenario="B", mode="predictive", agents=15, duration=duration, providers="B", print_every=60
    )
    print(f"\nout-of-order events dropped by rank guard: {summary['out_of_order_dropped']}")
    print(f"duplicate state transitions (MUST be 0): {summary['duplicate_state_transitions']}")
    return summary


def load_test(agents: int = 500, borrowers: int = 50000, duration: int = 300) -> dict:
    """Wall-clock throughput of the whole loop at a bigger scale."""
    print(f"=== Load test: {agents} agents, {duration} simulated seconds ===")
    t0 = time.perf_counter()
    engine, summary = run_sim(
        scenario="B", mode="predictive", agents=agents, borrowers=borrowers,
        duration=duration, quiet=True,
    )
    wall = time.perf_counter() - t0
    stats = {
        "wall_seconds": round(wall, 2),
        "ticks_per_wall_second": round(duration / wall, 1),
        "calls_initiated": summary["initiated"],
        "calls_per_wall_second": round(summary["initiated"] / wall, 1),
        "avg_utilization": summary["avg_utilization"],
        "abandon_rate_overall": summary["abandon_rate_overall"],
        "max_bound_in_flight": summary["max_bound_in_flight"],
    }
    print(json.dumps(stats, indent=2))
    return stats


def run_all_scenarios(mode: str = "predictive", agents: int = 20, duration: int = 600) -> list[dict]:
    """The comparison table the assignment asks for."""
    rows = []
    for scenario in ("A", "B", "C", "D"):
        _, summary = run_sim(
            scenario=scenario, mode=mode, agents=agents, duration=duration, quiet=True
        )
        rows.append(summary)
    print(f"\n=== Scenario comparison ({mode}, {agents} agents, {duration}s) ===")
    print(f"{'scen':<5} {'initiated':>9} {'connected':>9} {'abandoned':>9} "
          f"{'aband%':>7} {'util%':>6} {'dupes_ok':>8}")
    for r in rows:
        print(f"{r['scenario']:<5} {r['initiated']:>9} {r['connected']:>9} "
              f"{r['abandoned']:>9} {r['abandon_rate_overall']:>7.1%} "
              f"{r['avg_utilization']:>6.1%} {'yes' if r['duplicate_state_transitions']==0 else 'NO':>8}")
    return rows
