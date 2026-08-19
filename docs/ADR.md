# Architecture Decision Record — SmartDialer

## ADR-1: One process, one SQLite file, no message broker

**Decision:** Single Python process, SQLite (WAL) as the only source of truth.
No Kafka, Redis, or microservices.

**Why:** Every hard problem in this assignment — double reservation, duplicate
events, out-of-order events, crash recovery — is a *consistency* problem, and
the cheapest correct answer to a consistency problem is one transactional
store. Each extra moving part (cache, queue, second service) is another thing
that can disagree about state.

**What it solves:** atomic compare-and-set reservations, transactional
idempotency ledger, one place for the reaper to repair.

**What it makes harder:** write throughput (see ADR-6) and horizontal scale of
the tick loop. Both are acceptable at prototype scale and have a clear upgrade
path (same SQL on PostgreSQL).

## ADR-2: Reservation = atomic CAS + lease, not locks

**Decision:** `UPDATE agents SET state='RESERVED', ... WHERE id=? AND
state='AVAILABLE'` and check `rowcount`. Every reservation carries
`reserved_by` + `lease_expires_at`; a reaper reclaims expired leases.

**Why:** Application-level locks die with their process. A conditional UPDATE
is serialized by the database and leaves no read-modify-write window; the
lease bounds how long a crashed worker can hold anything. `version` bumps
prevent zombie writes after reclaim.

**Rejected:** advisory locks (die with connections), in-memory mutexes (single
process only), distributed lock services (a new failure domain for no gain
here).

## ADR-3: Event handling = idempotency ledger + monotonic rank guard + deadlines

**Decision:** Every provider event id is inserted into `processed_events` in
the same transaction as the state change; a transition applies only if it
moves the call strictly forward in rank; every non-terminal call has a
deadline.

**Why:** This makes the three hostile sequences from the brief safe by
construction: duplicates hit the ledger, out-of-order events hit the rank
guard, and lost/missing events hit the deadline. No per-provider logic needed.

**Trade-off:** rank-forward tolerates skipped intermediate states (QUEUED ->
COMPLETED applies). That is deliberate: with an unreliable provider, the later
state is the better estimate of reality.

## ADR-4: The safety boundary is structural

**Decision:** The pacing engine returns an integer and imports neither the
allocator nor the providers. Only the Safety Controller's grant reaches the
Call Allocator, and every decision is persisted with reasons.

**Why:** "The predictive algorithm should not have a way to simply switch the
safety mechanism off." A config flag can be flipped; a missing code path
cannot. Explainability falls out for free from the decision log.

## ADR-5: Predictive = EWMA arithmetic, not ML

**Decision:** EWMAs for answer rate, setup time, handle time;
`request = ceil(max(0, target - in_flight*ar) / ar * damping)`.

**Why:** The evaluation question is "why did it dial N right now?" — every
term of this formula is logged per tick. An ML model would be slower to build,
harder to defend, and no safer: safety comes from the controller, not the
predictor.

## ADR-6: What breaks first at scale, and the fix

100 -> 1,000 agents: fine. At ~10,000 agents:

1. **SQLite single-writer lock** (first): all reservations/events/decisions
   contend on one write lock. Fix: PostgreSQL, identical CAS SQL, row-level
   locks, `FOR UPDATE SKIP LOCKED` for agent/borrower pulls. Multiple dialer
   workers then run the same tick loop safely because all coordination is
   already CAS + leases + idempotent events (that is why the prototype was
   built this way even though it runs one worker).
2. **Snapshot aggregation** (second): per-tick COUNTs across the fleet. Fix:
   incremental counters updated in the same transaction as transitions.
3. **Event ingest fan-in** (third): shard by hash(call_id); per-call ordering
   holds within a shard.

## ADR-7: Simulated clock, not wall clock

**Decision:** Discrete-event simulation with a seeded RNG; providers schedule
events on a heap keyed by simulated time.

**Why:** Deterministic, reproducible runs (`--seed`), instant simulation of
10-minute campaigns, and race tests that do not flake. The engine only ever
sees `now: float`, so swapping in wall-clock time is trivial.
