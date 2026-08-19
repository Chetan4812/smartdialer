#!/usr/bin/env python3
"""SmartDialer CLI.

Examples:
    python3 cli.py run-sim --scenario A --mode predictive --agents 20 --duration 600
    python3 cli.py run-sim --scenario D --mode predictive
    python3 cli.py compare --mode predictive
    python3 cli.py demo crash
    python3 cli.py demo outage
    python3 cli.py demo drop
    python3 cli.py demo duplicates
    python3 cli.py demo out-of-order
    python3 cli.py load-test --agents 500 --duration 300
"""
import argparse

from smartdialer.sim import (
    demo_agent_drop,
    demo_duplicates,
    demo_out_of_order,
    demo_provider_outage,
    demo_worker_crash,
    load_test,
    run_all_scenarios,
    run_sim,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="SmartDialer prototype")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sim = sub.add_parser("run-sim", help="run a simulation scenario")
    p_sim.add_argument("--scenario", choices=["A", "B", "C", "D"], default="B")
    p_sim.add_argument("--mode", choices=["progressive", "predictive"], default="predictive")
    p_sim.add_argument("--agents", type=int, default=20)
    p_sim.add_argument("--borrowers", type=int, default=5000)
    p_sim.add_argument("--duration", type=int, default=600)
    p_sim.add_argument("--seed", type=int, default=42)
    p_sim.add_argument("--providers", default="AB", help="A, B, or AB")

    p_cmp = sub.add_parser("compare", help="run scenarios A-D and print a comparison table")
    p_cmp.add_argument("--mode", choices=["progressive", "predictive"], default="predictive")
    p_cmp.add_argument("--agents", type=int, default=20)
    p_cmp.add_argument("--duration", type=int, default=600)

    p_demo = sub.add_parser("demo", help="run a failure-case demo")
    p_demo.add_argument(
        "case", choices=["crash", "outage", "drop", "duplicates", "out-of-order"]
    )

    p_load = sub.add_parser("load-test", help="basic load test")
    p_load.add_argument("--agents", type=int, default=500)
    p_load.add_argument("--borrowers", type=int, default=50000)
    p_load.add_argument("--duration", type=int, default=300)

    args = parser.parse_args()
    if args.command == "run-sim":
        run_sim(
            scenario=args.scenario,
            mode=args.mode,
            agents=args.agents,
            borrowers=args.borrowers,
            duration=args.duration,
            seed=args.seed,
            providers=args.providers,
        )
    elif args.command == "compare":
        run_all_scenarios(mode=args.mode, agents=args.agents, duration=args.duration)
    elif args.command == "demo":
        {
            "crash": demo_worker_crash,
            "outage": demo_provider_outage,
            "drop": demo_agent_drop,
            "duplicates": demo_duplicates,
            "out-of-order": demo_out_of_order,
        }[args.case]()
    elif args.command == "load-test":
        load_test(agents=args.agents, borrowers=args.borrowers, duration=args.duration)


if __name__ == "__main__":
    main()
