"""Predictive pacing behaviour: explainable and directionally correct."""
import unittest

from smartdialer.pacing import PredictivePacer, progressive_request


def snap(**overrides):
    base = {
        "agents_available": 10,
        "agents_freeing_soon": 0,
        "calls_in_flight_unbound": 0,
    }
    base.update(overrides)
    return base


class TestPacing(unittest.TestCase):
    def test_progressive_is_one_to_one(self):
        n, breakdown = progressive_request(snap(agents_available=7))
        self.assertEqual(n, 7)
        self.assertIn("progressive", breakdown["rule"])

    def test_lower_answer_rate_dials_more(self):
        low = PredictivePacer(answer_rate=0.2)
        high = PredictivePacer(answer_rate=0.7)
        n_low, _ = low.request(snap())
        n_high, _ = high.request(snap())
        self.assertGreater(n_low, n_high)

    def test_in_flight_calls_reduce_request(self):
        pacer = PredictivePacer(answer_rate=0.5)
        n_idle, _ = pacer.request(snap())
        n_busy, _ = pacer.request(snap(calls_in_flight_unbound=15))
        self.assertGreater(n_idle, n_busy)

    def test_ewma_adapts_to_regime_change(self):
        pacer = PredictivePacer(answer_rate=0.7)
        for _ in range(30):  # answer rate collapses to ~0
            pacer.observe_dial_outcome(False)
        self.assertLess(pacer.answer_rate.value, 0.05)

    def test_breakdown_is_explainable(self):
        pacer = PredictivePacer(answer_rate=0.5)
        n, breakdown = pacer.request(snap())
        self.assertEqual(n, breakdown["requested"])
        for key in ("answer_rate_ewma", "target_answers", "expected_answers_in_flight"):
            self.assertIn(key, breakdown)


if __name__ == "__main__":
    unittest.main()
