"""Safety Controller invariants: caps, fallback, clamps."""
import unittest

from smartdialer.safety import SafetyController


def snap(**overrides):
    base = {
        "agents_available": 5,
        "agents_freeing_soon": 0,
        "calls_in_flight_unbound": 0,
        "abandon_rate": 0.0,
        "any_provider_healthy": True,
    }
    base.update(overrides)
    return base


class TestSafetyController(unittest.TestCase):
    def test_hard_cap_clamps_optimistic_request(self):
        sc = SafetyController(max_growth=1000)
        d = sc.decide(50, snap(), "predictive", 0.0)
        self.assertLessEqual(d.granted, 5)
        self.assertTrue(any("hard cap" in r for r in d.reasons))

    def test_progressive_cap_is_available_agents(self):
        sc = SafetyController(max_growth=1000)
        d = sc.decide(99, snap(agents_available=7), "progressive", 0.0)
        self.assertEqual(d.granted, 7)
        self.assertEqual(d.mode, "progressive")

    def test_abandon_budget_forces_progressive_fallback(self):
        sc = SafetyController(abandon_budget=0.03, cooldown=30.0, max_growth=1000)
        d1 = sc.decide(50, snap(abandon_rate=0.10, agents_available=10), "predictive", 0.0)
        self.assertEqual(d1.mode, "progressive")
        self.assertLessEqual(d1.granted, 10)
        # still forced during cooldown
        d2 = sc.decide(50, snap(agents_available=10), "predictive", 10.0)
        self.assertEqual(d2.mode, "progressive")
        # released after cooldown
        d3 = sc.decide(50, snap(agents_available=10), "predictive", 31.0)
        self.assertEqual(d3.mode, "predictive")

    def test_growth_clamp(self):
        sc = SafetyController(max_growth=3)
        d1 = sc.decide(100, snap(agents_available=100), "predictive", 0.0)
        self.assertLessEqual(d1.granted, 3)
        d2 = sc.decide(100, snap(agents_available=100), "predictive", 1.0)
        self.assertLessEqual(d2.granted, 6)

    def test_unhealthy_providers_cut_grant(self):
        sc = SafetyController(max_growth=1000)
        d = sc.decide(20, snap(agents_available=20, any_provider_healthy=False), "predictive", 0.0)
        self.assertLessEqual(d.granted, 5)  # cap // 4

    def test_never_negative_or_above_request(self):
        sc = SafetyController(max_growth=1000)
        d = sc.decide(2, snap(agents_available=0, calls_in_flight_unbound=50), "predictive", 0.0)
        self.assertEqual(d.granted, 0)
        d2 = sc.decide(1, snap(agents_available=100), "predictive", 1.0)
        self.assertLessEqual(d2.granted, 1)


if __name__ == "__main__":
    unittest.main()
