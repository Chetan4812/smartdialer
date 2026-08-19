"""The 'two workers see the same available agent' question, proven by test."""
import os
import tempfile
import threading
import unittest

from smartdialer.domain import AgentState
from smartdialer.store import Store


class TestReservation(unittest.TestCase):
    def test_second_reserve_gets_nothing(self):
        store = Store()
        store.add_agents(1)
        first = store.reserve_agent("worker-1", 0.0)
        second = store.reserve_agent("worker-2", 0.0)
        self.assertEqual(first, "agent-0001")
        self.assertIsNone(second)

    def test_threaded_race_exactly_one_winner(self):
        """Two real threads with independent connections race the same agent,
        repeatedly. The CAS must produce exactly one winner every round."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "race.sqlite")
            seed = Store(path)
            seed.add_agents(1)
            for round_no in range(10):
                results = []
                barrier = threading.Barrier(2)

                def worker(worker_id):
                    s = Store(path)
                    barrier.wait()  # maximize collision probability
                    results.append(s.reserve_agent(worker_id, 0.0))

                threads = [
                    threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                winners = [r for r in results if r is not None]
                self.assertEqual(
                    len(winners), 1, f"round {round_no}: expected exactly 1 winner, got {results}"
                )
                # reset for the next round
                self.assertTrue(
                    seed.cas_agent("agent-0001", [AgentState.RESERVED], AgentState.AVAILABLE)
                )

    def test_lease_expiry_frees_agent(self):
        store = Store()
        store.add_agents(1)
        store.reserve_agent("worker-1", 0.0, lease_ttl=30.0)
        self.assertEqual(store.agent_state("agent-0001"), "RESERVED")
        self.assertEqual(store.expire_agent_leases(10.0), 0)  # lease still valid
        self.assertEqual(store.expire_agent_leases(31.0), 1)  # expired -> reclaimed
        self.assertEqual(store.agent_state("agent-0001"), "AVAILABLE")


if __name__ == "__main__":
    unittest.main()
