"""Crash recovery + end-to-end simulation invariants."""
import unittest

from smartdialer.domain import CallState
from smartdialer.engine import DialerEngine
from smartdialer.sim import demo_worker_crash, run_sim
from smartdialer.store import Store


class TestCrashRecovery(unittest.TestCase):
    def test_worker_crash_converges_to_clean_state(self):
        result = demo_worker_crash()
        self.assertEqual(result["agent"], "AVAILABLE")
        self.assertEqual(result["call"], "FAILED")
        self.assertEqual(result["borrower"], "QUEUED")

    def test_crash_after_answered_then_completed_arrives(self):
        """Provider sends ANSWERED, worker crashes, COMPLETED arrives later."""
        store = Store()
        store.add_agents(1)
        store.add_borrowers(1)
        store.create_call("c1", "borrower-00001", None, "predictive", "providerA", 0.0, 60.0)
        store.apply_event("ev-init", "c1", CallState.INITIATED, 0.5)
        status, _ = store.apply_event("ev-ans", "c1", CallState.ANSWERED, 1.0)
        self.assertEqual(status, "applied")  # committed before the 'crash'
        # worker crashes here -- no side effects ran. Later, COMPLETED arrives
        # (possibly processed by another worker):
        status2, prev = store.apply_event("ev-done", "c1", CallState.COMPLETED, 90.0)
        self.assertEqual(status2, "applied")
        self.assertEqual(prev, CallState.ANSWERED)
        self.assertEqual(store.get_call("c1")["state"], "COMPLETED")


class TestEndToEnd(unittest.TestCase):
    def test_progressive_never_abandons_and_respects_cap(self):
        engine, summary = run_sim(
            scenario="B", mode="progressive", agents=10, borrowers=1000,
            duration=180, quiet=True,
        )
        self.assertGreater(summary["connected"], 0)
        self.assertEqual(summary["abandoned"], 0)  # agent-bound calls can't abandon
        self.assertLessEqual(summary["max_bound_in_flight"], 10)
        self.assertEqual(summary["duplicate_state_transitions"], 0)

    def test_predictive_scenarios_stay_consistent(self):
        for scenario in ("A", "C"):
            engine, summary = run_sim(
                scenario=scenario, mode="predictive", agents=15, borrowers=2000,
                duration=240, quiet=True,
            )
            self.assertGreater(summary["connected"], 0, scenario)
            self.assertEqual(summary["duplicate_state_transitions"], 0, scenario)
            # abandonment stays bounded by the safety controller
            self.assertLess(summary["abandon_rate_overall"], 0.10, scenario)

    def test_regime_change_scenario_d_survives(self):
        engine, summary = run_sim(
            scenario="D", mode="predictive", agents=15, borrowers=3000,
            duration=300, quiet=True,
        )
        self.assertEqual(summary["duplicate_state_transitions"], 0)
        self.assertLess(summary["abandon_rate_overall"], 0.10)

    def test_decisions_are_logged_and_explainable(self):
        engine, _ = run_sim(
            scenario="B", mode="predictive", agents=10, borrowers=500,
            duration=60, quiet=True,
        )
        decisions = engine.store.decisions(limit=5)
        self.assertTrue(decisions)
        for d in decisions:
            self.assertIn("hard cap", d["reasons"])


if __name__ == "__main__":
    unittest.main()
