"""SQLite-backed single source of truth.

All coordination happens here through *atomic compare-and-set* statements --
never read-then-write in application code:

* Agent/borrower reservation is a conditional ``UPDATE ... WHERE state = ...``.
  When two workers race, SQLite serializes the writes and exactly one gets
  ``rowcount == 1``. There is no read-modify-write window to exploit.
* Every reservation carries a lease (``reserved_by``, ``lease_expires_at``).
  If a worker crashes, the reaper returns the row to a safe state when the
  lease expires.
* Provider events are applied through an idempotency ledger
  (``processed_events``) plus the monotonic rank guard, inside one
  transaction, so duplicates and out-of-order events cause exactly zero or
  one state change.

There is deliberately no cache. If a cache disagreed with the DB, the DB
would win -- so we skip the cache entirely at this scale.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Optional

from .domain import AgentState, CallState, transition_allowed

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id               TEXT PRIMARY KEY,
    state            TEXT NOT NULL,
    reserved_by      TEXT,
    lease_expires_at REAL,
    state_until      REAL,
    version          INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS borrowers (
    id               TEXT PRIMARY KEY,
    state            TEXT NOT NULL,
    reserved_by      TEXT,
    lease_expires_at REAL,
    attempts         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS calls (
    id               TEXT PRIMARY KEY,
    borrower_id      TEXT,
    agent_id         TEXT,
    mode             TEXT,
    state            TEXT NOT NULL,
    provider         TEXT,
    provider_call_id TEXT,
    deadline_at      REAL,
    created_at       REAL,
    updated_at       REAL,
    abandoned        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_calls_pcid ON calls(provider_call_id);
CREATE INDEX IF NOT EXISTS idx_calls_state ON calls(state);
CREATE TABLE IF NOT EXISTS processed_events (
    event_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS transitions (
    call_id    TEXT,
    from_state TEXT,
    to_state   TEXT,
    event_id   TEXT,
    ts         REAL
);
CREATE TABLE IF NOT EXISTS decisions (
    ts        REAL,
    mode      TEXT,
    requested INTEGER,
    granted   INTEGER,
    reasons   TEXT,
    breakdown TEXT
);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------- setup
    def add_agents(self, n: int) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT INTO agents(id, state) VALUES (?, ?)",
                [(f"agent-{i:04d}", AgentState.AVAILABLE.value) for i in range(1, n + 1)],
            )

    def add_borrowers(self, n: int) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT INTO borrowers(id, state) VALUES (?, 'QUEUED')",
                [(f"borrower-{i:05d}",) for i in range(1, n + 1)],
            )

    # ------------------------------------------------------------- agents
    def cas_agent(
        self,
        agent_id: str,
        from_states: list[AgentState],
        to_state: AgentState,
        *,
        reserved_by: Optional[str] = None,
        lease_expires_at: Optional[float] = None,
        state_until: Optional[float] = None,
    ) -> bool:
        """Atomic compare-and-set on an agent row. Returns True iff applied."""
        marks = ",".join("?" for _ in from_states)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE agents SET state=?, reserved_by=?, lease_expires_at=?, "
                f"state_until=?, version=version+1 WHERE id=? AND state IN ({marks})",
                [
                    to_state.value,
                    reserved_by,
                    lease_expires_at,
                    state_until,
                    agent_id,
                    *[s.value for s in from_states],
                ],
            )
            return cur.rowcount == 1

    def reserve_agent(self, worker_id: str, now: float, lease_ttl: float = 30.0) -> Optional[str]:
        """Reserve one AVAILABLE agent. Race-safe: the CAS decides the winner."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM agents WHERE state=? ORDER BY id LIMIT 10",
                (AgentState.AVAILABLE.value,),
            ).fetchall()
        for row in rows:
            if self.cas_agent(
                row["id"],
                [AgentState.AVAILABLE],
                AgentState.RESERVED,
                reserved_by=worker_id,
                lease_expires_at=now + lease_ttl,
            ):
                return row["id"]
        return None

    def agent_state(self, agent_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT state FROM agents WHERE id=?", (agent_id,)).fetchone()
        return row["state"] if row else None

    def set_agents_offline(self, fraction: float, rng) -> int:
        """Simulates a sudden availability drop (agents log out / go on break)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM agents WHERE state=?", (AgentState.AVAILABLE.value,)
            ).fetchall()
        ids = [r["id"] for r in rows]
        rng.shuffle(ids)
        count = 0
        for agent_id in ids[: int(len(ids) * fraction)]:
            if self.cas_agent(agent_id, [AgentState.AVAILABLE], AgentState.OFFLINE):
                count += 1
        return count

    def expire_agent_leases(self, now: float) -> int:
        """Reaper: RESERVED/DIALING agents whose worker lease expired -> AVAILABLE."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE agents SET state=?, reserved_by=NULL, lease_expires_at=NULL, "
                "version=version+1 WHERE state IN (?, ?) AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at < ?",
                (
                    AgentState.AVAILABLE.value,
                    AgentState.RESERVED.value,
                    AgentState.DIALING.value,
                    now,
                ),
            )
            return cur.rowcount

    def finish_wrapups(self, now: float) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE agents SET state=?, state_until=NULL, version=version+1 "
                "WHERE state=? AND state_until IS NOT NULL AND state_until < ?",
                (AgentState.AVAILABLE.value, AgentState.WRAP_UP.value, now),
            )
            return cur.rowcount

    # ---------------------------------------------------------- borrowers
    def reserve_borrower(self, worker_id: str, now: float, lease_ttl: float = 60.0) -> Optional[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM borrowers WHERE state='QUEUED' ORDER BY attempts, id LIMIT 10"
            ).fetchall()
        for row in rows:
            with self._lock:
                cur = self._conn.execute(
                    "UPDATE borrowers SET state='RESERVED', reserved_by=?, lease_expires_at=? "
                    "WHERE id=? AND state='QUEUED'",
                    (worker_id, now + lease_ttl, row["id"]),
                )
                if cur.rowcount == 1:
                    return row["id"]
        return None

    def finish_borrower(self, borrower_id: str, requeue: bool, max_attempts: int = 3) -> None:
        with self._lock:
            if requeue:
                self._conn.execute(
                    "UPDATE borrowers SET attempts=attempts+1, reserved_by=NULL, "
                    "state=CASE WHEN attempts+1 >= ? THEN 'EXHAUSTED' ELSE 'QUEUED' END WHERE id=?",
                    (max_attempts, borrower_id),
                )
            else:
                self._conn.execute(
                    "UPDATE borrowers SET state='DONE', reserved_by=NULL WHERE id=?",
                    (borrower_id,),
                )

    def borrower_state(self, borrower_id: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT state FROM borrowers WHERE id=?", (borrower_id,)).fetchone()
        return row["state"] if row else None

    # -------------------------------------------------------------- calls
    def create_call(
        self,
        call_id: str,
        borrower_id: str,
        agent_id: Optional[str],
        mode: str,
        provider: str,
        now: float,
        deadline: float,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO calls(id, borrower_id, agent_id, mode, state, provider, "
                "deadline_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (call_id, borrower_id, agent_id, mode, CallState.QUEUED.value, provider, deadline, now, now),
            )

    def set_provider_call(self, call_id: str, provider_call_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE calls SET provider_call_id=? WHERE id=?", (provider_call_id, call_id)
            )

    def bind_agent(self, call_id: str, agent_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE calls SET agent_id=? WHERE id=?", (agent_id, call_id))

    def mark_abandoned(self, call_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE calls SET abandoned=1 WHERE id=?", (call_id,))

    def extend_deadline(self, call_id: str, deadline: float) -> None:
        with self._lock:
            self._conn.execute("UPDATE calls SET deadline_at=? WHERE id=?", (deadline, call_id))

    def get_call(self, call_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        return dict(row) if row else None

    def call_by_provider_call_id(self, provider_call_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM calls WHERE provider_call_id=?", (provider_call_id,)
            ).fetchone()
        return dict(row) if row else None

    def expired_calls(self, now: float) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM calls WHERE state NOT IN ('COMPLETED','FAILED','CANCELLED') "
                "AND deadline_at IS NOT NULL AND deadline_at < ?",
                (now,),
            ).fetchall()
        return [dict(r) for r in rows]

    def apply_event(
        self, event_id: str, call_id: str, to_state: CallState, now: float
    ) -> tuple[str, Optional[CallState]]:
        """Apply a call state transition exactly once.

        Returns (status, previous_state) where status is one of:
        ``applied`` | ``duplicate`` | ``stale`` | ``unknown_call``.
        Ledger insert + rank guard + state change commit atomically.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO processed_events(event_id) VALUES (?)", (event_id,)
                )
                if cur.rowcount == 0:
                    self._conn.execute("COMMIT")
                    return "duplicate", None
                row = self._conn.execute("SELECT state FROM calls WHERE id=?", (call_id,)).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return "unknown_call", None
                current = CallState(row["state"])
                if not transition_allowed(current, to_state):
                    self._conn.execute("COMMIT")
                    return "stale", current
                self._conn.execute(
                    "UPDATE calls SET state=?, updated_at=? WHERE id=?",
                    (to_state.value, now, call_id),
                )
                self._conn.execute(
                    "INSERT INTO transitions(call_id, from_state, to_state, event_id, ts) "
                    "VALUES (?,?,?,?,?)",
                    (call_id, current.value, to_state.value, event_id, now),
                )
                self._conn.execute("COMMIT")
                return "applied", current
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def duplicate_transitions(self) -> list[dict[str, Any]]:
        """Sanity check: any (call, to_state) applied more than once? Must be []."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT call_id, to_state, COUNT(*) AS n FROM transitions "
                "GROUP BY call_id, to_state HAVING n > 1"
            ).fetchall()
        return [dict(r) for r in rows]

    def transitions_for(self, call_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transitions WHERE call_id=? ORDER BY ts", (call_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------- decisions
    def log_decision(self, now: float, decision, breakdown: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO decisions(ts, mode, requested, granted, reasons, breakdown) "
                "VALUES (?,?,?,?,?,?)",
                (
                    now,
                    decision.mode,
                    decision.requested,
                    decision.granted,
                    json.dumps(decision.reasons),
                    json.dumps(breakdown),
                ),
            )

    def decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM decisions ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- counts
    def counts(self, now: float, freeing_horizon: float = 5.0) -> dict[str, int]:
        """Live snapshot used by pacing + safety. Computed from DB truth."""
        with self._lock:
            def one(sql: str, *params) -> int:
                return self._conn.execute(sql, params).fetchone()[0]

            return {
                "agents_total": one("SELECT COUNT(*) FROM agents WHERE state != 'OFFLINE'"),
                "agents_available": one("SELECT COUNT(*) FROM agents WHERE state='AVAILABLE'"),
                "agents_connected": one("SELECT COUNT(*) FROM agents WHERE state='CONNECTED'"),
                "agents_freeing_soon": one(
                    "SELECT COUNT(*) FROM agents WHERE state IN ('CONNECTED','WRAP_UP') "
                    "AND state_until IS NOT NULL AND state_until <= ?",
                    now + freeing_horizon,
                ),
                "calls_in_flight_bound": one(
                    "SELECT COUNT(*) FROM calls WHERE agent_id IS NOT NULL "
                    "AND state IN ('QUEUED','RESERVED','INITIATED','RINGING')"
                ),
                "calls_in_flight_unbound": one(
                    "SELECT COUNT(*) FROM calls WHERE agent_id IS NULL "
                    "AND state IN ('QUEUED','RESERVED','INITIATED','RINGING')"
                ),
                "borrowers_queued": one("SELECT COUNT(*) FROM borrowers WHERE state='QUEUED'"),
            }
