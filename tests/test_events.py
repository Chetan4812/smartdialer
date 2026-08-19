"""Hostile provider events: duplicates, out-of-order, lost intermediates."""
import unittest

from smartdialer.domain import CallState
from smartdialer.store import Store


def make_call(store: Store, call_id: str = "c1") -> str:
    store.add_borrowers(1)
    store.create_call(call_id, "borrower-00001", None, "predictive", "providerA", 0.0, 60.0)
    return call_id


class TestEvents(unittest.TestCase):
    def test_duplicate_event_id_applies_once(self):
        store = Store()
        cid = make_call(store)
        status1, _ = store.apply_event("ev-ring", cid, CallState.RINGING, 1.0)
        status2, _ = store.apply_event("ev-ring", cid, CallState.RINGING, 2.0)
        status3, _ = store.apply_event("ev-ring", cid, CallState.RINGING, 3.0)
        self.assertEqual(status1, "applied")
        self.assertEqual(status2, "duplicate")
        self.assertEqual(status3, "duplicate")
        self.assertEqual(store.get_call(cid)["state"], "RINGING")
        self.assertEqual(store.duplicate_transitions(), [])

    def test_triple_answered_then_completed(self):
        """The exact sequence from the assignment: ANSWERED x3 then COMPLETED."""
        store = Store()
        cid = make_call(store)
        results = [
            store.apply_event("ev-a", cid, CallState.ANSWERED, 1.0)[0],
            store.apply_event("ev-a", cid, CallState.ANSWERED, 2.0)[0],
            store.apply_event("ev-a", cid, CallState.ANSWERED, 3.0)[0],
            store.apply_event("ev-c", cid, CallState.COMPLETED, 4.0)[0],
        ]
        self.assertEqual(results, ["applied", "duplicate", "duplicate", "applied"])
        self.assertEqual(store.get_call(cid)["state"], "COMPLETED")
        self.assertEqual(len(store.transitions_for(cid)), 2)

    def test_out_of_order_completed_first(self):
        """The other assignment sequence: COMPLETED, ANSWERED, RINGING."""
        store = Store()
        cid = make_call(store)
        s1, _ = store.apply_event("ev-1", cid, CallState.COMPLETED, 1.0)
        s2, _ = store.apply_event("ev-2", cid, CallState.ANSWERED, 2.0)
        s3, _ = store.apply_event("ev-3", cid, CallState.RINGING, 3.0)
        self.assertEqual([s1, s2, s3], ["applied", "stale", "stale"])
        self.assertEqual(store.get_call(cid)["state"], "COMPLETED")  # terminal wins

    def test_lost_intermediate_event_is_tolerated(self):
        """RINGING lost -> INITIATED straight to ANSWERED still applies."""
        store = Store()
        cid = make_call(store)
        store.apply_event("ev-i", cid, CallState.INITIATED, 1.0)
        status, prev = store.apply_event("ev-a", cid, CallState.ANSWERED, 2.0)
        self.assertEqual(status, "applied")
        self.assertEqual(prev, CallState.INITIATED)

    def test_terminal_states_are_absorbing(self):
        store = Store()
        cid = make_call(store)
        store.apply_event("ev-f", cid, CallState.FAILED, 1.0)
        status, _ = store.apply_event("ev-x", cid, CallState.CONNECTED, 2.0)
        self.assertEqual(status, "stale")
        self.assertEqual(store.get_call(cid)["state"], "FAILED")


if __name__ == "__main__":
    unittest.main()
