# SmartDialer

A small but working SmartDialer prototype with **both** Progressive and Predictive
modes, a non-bypassable **Safety Controller**, two misbehaving mock telecom
providers, crash/duplicate/out-of-order handling, a deterministic simulator,
failure-case demos, tests, and a basic load test.

**Zero dependencies.** Python 3.10+ standard library only (sqlite3, threading,
heapq, unittest). Nothing to install.

## Quickstart

```bash
cd smartdialer

# run the test suite (25 tests)
python3 -m unittest discover -s tests -t . -v

# run a simulation (scenarios A-D from the assignment)
python3 cli.py run-sim --scenario A --mode predictive --agents 20 --duration 600
python3 cli.py run-sim --scenario D --mode predictive     # regime change mid-run
python3 cli.py run-sim --scenario B --mode progressive

# scenario comparison table (A-D)
python3 cli.py compare --mode predictive
python3 cli.py compare --mode progressive

# failure-case demos
python3 cli.py demo crash          # worker crash mid call-setup -> recovery
python3 cli.py demo outage         # provider starts timing out at t=120
python3 cli.py demo drop           # 40% of agents disappear at t=120
python3 cli.py demo duplicates     # duplicate provider events
python3 cli.py demo out-of-order   # reordered provider events

# basic load test
python3 cli.py load-test --agents 500 --duration 300
```

Every run is seeded and deterministic (`--seed`), so results are reproducible.

## Architecture

```
Campaign
   |
   v
Pacing Engine (Progressive | Predictive)     <- returns a NUMBER, nothing else
   |
   v
Safety Controller                            <- the only gate; approve/reduce/
   |                                            reject/fall back to progressive
   v
Call Allocator                               <- the only component that dials
   |
   v
Provider Interface -> MockProviderA (fast, reliable)
                   -> MockProviderB (slow, timeouts, dupes, out-of-order)
   |
   v  provider events
Event Ingestor (idempotency ledger + monotonic rank guard)
   |
   v
SQLite -- single transactional source of truth
   ^
   |
Reaper (lease sweeper + call deadlines)      <- crash recovery, every tick
```

### Module map

| File | Responsibility |
| --- | --- |
| `smartdialer/domain.py` | Agent/call state enums, ranks, transition guard |
| `smartdialer/store.py` | SQLite source of truth: CAS reservations, leases, idempotency ledger, decision log |
| `smartdialer/pacing.py` | Progressive + Predictive pacing (pure functions, numbers only) |
| `smartdialer/safety.py` | Safety Controller: hard caps, abandonment budget, clamps, fallback |
| `smartdialer/allocator.py` | Call Allocator: reserves agent/borrower, talks to providers |
| `smartdialer/providers.py` | Provider interface + two mock providers |
| `smartdialer/engine.py` | Tick loop, event ingestion, side effects, reaper |
| `smartdialer/sim.py` | Scenarios A-D, failure demos, load test |
| `cli.py` | Command-line entry point |
| `tests/` | 25 tests: races, dedupe, ordering, safety invariants, crash recovery, e2e |
| `docs/ADR.md` | Architecture decision document |

## Agent state machine

```
OFFLINE -> AVAILABLE -> RESERVED -> DIALING -> CONNECTED -> WRAP_UP -> AVAILABLE
              ^  |          |          |                        
              |  v          v          v                        
           PAUSED       AVAILABLE  AVAILABLE   (failure / no-answer paths)
```

**Two workers, one agent (the key question):** reservation is a single atomic
compare-and-set, never read-then-write:

```sql
UPDATE agents SET state='RESERVED', reserved_by=?, lease_expires_at=?, version=version+1
WHERE id=? AND state='AVAILABLE';
```

SQLite (or any transactional DB) serializes the two writes; exactly one gets
`rowcount = 1`, the other gets `rowcount = 0` and moves on. There is no window
between "see AVAILABLE" and "mark RESERVED" to exploit. Proven by
`tests/test_reservation.py::test_threaded_race_exactly_one_winner` with real
threads and independent DB connections.

Every reservation carries a **lease** (`reserved_by`, `lease_expires_at`). If
the worker crashes, the reaper returns the agent to AVAILABLE when the lease
expires; `version` bumps stop a zombie worker from overwriting newer state.

## Call state machine

```
QUEUED -> RESERVED -> INITIATED -> RINGING -> ANSWERED -> CONNECTED -> COMPLETED
              \           \           \          \
               CANCELLED   FAILED      FAILED     COMPLETED (abandoned: no agent free)
```

Every inbound provider event goes through three defenses **in one transaction**:

1. **Idempotency ledger** — every event id is `INSERT OR IGNORE`d into
   `processed_events` with the state change. `ANSWERED, ANSWERED, ANSWERED,
   COMPLETED` produces exactly two transitions.
2. **Monotonic rank guard** — a transition applies only if it moves the call
   strictly forward. `COMPLETED, ANSWERED, RINGING` applies COMPLETED and drops
   the stragglers; terminal states are absorbing; lost intermediates are
   tolerated (INITIATED -> ANSWERED is fine).
3. **Deadlines** — every non-terminal call has a deadline; silence can never
   strand a call or an agent.

**Worker crashes right after ANSWERED:** the transition either committed or it
didn't (atomicity means no half-state). A later COMPLETED applies normally from
either state; if nothing ever arrives, the deadline fails the call and frees
the agent. See `tests/test_recovery_and_e2e.py`.

## The Safety Controller

The pacing engine can only *ask* ("I think we can start 15 more calls") — it
returns an integer and has no import of the allocator or providers, so the
safety boundary is **structural**, not a flag it could flip. The controller:

- **Hard cap from live DB counts** (never from the model): progressive mode is
  strictly `granted <= available agents`; predictive mode is
  `available + freeing_soon x confidence - unbound in-flight`.
- **Abandonment budget**: rolling abandonment > 3% forces progressive behaviour
  for a cool-down window. At half the budget, an early warning disables the
  optimistic freeing-soon term.
- **Provider health**: if no provider looks healthy, grants are quartered.
- **Rate-of-change clamp**: grants grow at most +10 per tick.

Every decision is persisted with human-readable reasons
(`decisions` table), so **"why did it dial 17 and not 10?"** is always
answerable after the fact.

## Predictive pacing (explainable, no ML)

```
request = ceil( max(0, target_answers - expected_answers_in_flight) / answer_rate * damping )
target_answers             = available_agents + freeing_soon * confidence
expected_answers_in_flight = unbound_in_flight_calls * answer_rate
```

`answer_rate`, `setup_time`, and `handle_time` are EWMAs updated from observed
outcomes, so a 70% -> 10% answer-rate collapse is absorbed within a few dozen
observations — and while the model is catching up, the abandonment budget and
growth clamp bound the damage. Worst case is progressive behaviour, never less.

## Sample results (20 agents, 600s, seeded)

| Scenario | Answer rate | Talk | Mode | Connected | Abandon % | Utilization |
| --- | --- | --- | --- | --- | --- | --- |
| A | 20% | 120s | predictive | 65 | 0.0% | 58.8% |
| B | 50% | 90s | predictive | 109 | 0.0% | 73.4% |
| C | 70% | 180s | predictive | 69 | 2.8% | 88.7% |
| D | changing | changing | predictive | 75 | 2.6% | 63.2% |

Reproduce with `python3 cli.py compare --mode predictive`.

## Scale: what breaks first (100 -> 1,000 -> 10,000 agents)

1. **SQLite's single-writer lock breaks first.** Every reservation, event, and
   decision is a write against one file with one write lock; at ~10k agents the
   spiky write load queues commits and pacing reads go stale. **Fix:** move the
   same schema and the same CAS SQL to PostgreSQL — row-level locks plus
   `FOR UPDATE SKIP LOCKED` for pulling agents/borrowers without herd
   contention. It's a lock-granularity fix, not "add more servers".
2. **The pacing snapshot breaks second.** Counting states across the fleet
   every second gets expensive — replace with incremental counters maintained
   in the same transaction as each transition.
3. **Event ingest fan-in breaks third.** Shard ingestion by hash(call_id) so
   per-call ordering still holds within a shard.

## Final question

> *How would you get as much of the utilization benefit of predictive dialing
> as possible, while retaining the deterministic safety of progressive dialing?*

Keep the **prediction aggressive and the authority deterministic**. The
predictive model proposes; a deterministic Safety Controller disposes, holding
invariants that never depend on the model being right: a hard cap tied to live
agent counts, an abandonment budget that degrades to progressive when spent,
and rate-of-change clamps. The model can be arbitrarily wrong and the worst
case is progressive-dialer behaviour — you harvest the utilization upside
(over-dialing into low answer rates, dialing into confidence-weighted predicted
agent frees) while the compliance floor rests on simple arithmetic over
observed state. That is exactly how this prototype is wired.
