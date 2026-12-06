# Factory Floor Traffic & Bay Interlock System

An industrial traffic-signal interlock controller for factory junctions
where forklifts, AGVs, delivery trucks and emergency vehicles share
narrow corridors. Vehicles report arrivals/clearances as telemetry
events; a deterministic scheduler decides which axis gets green; hard
safety invariants (no conflicting greens, mandatory clearance phases,
fail-safe all-red on controller divergence) are enforced in a
framework-agnostic domain engine — not in the HTTP layer.

**Author:** Md Mehedi Hossain — CSI Smart Tech, Full-Stack Developer
Intern assessment.

## Run instructions

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python run.py            # http://127.0.0.1:5000
```

Open `http://127.0.0.1:5000/` for the operator console. A default
junction **A** is created automatically; more junctions can be created
from the console or via `POST /api/junctions`.

Run the tests (33 tests, fake-clock deterministic engine tests + API
tests):

```bash
.venv/bin/python -m pytest
```

Configuration is via environment variables (see `app/config.py`):
`PORT`, `HOST`, `FACTORY_DB_PATH` (default `./factory_interlock.db`),
and timing overrides such as `FACTORY_YELLOW_SECONDS`,
`FACTORY_ALL_RED_SECONDS`, `FACTORY_MIN_GREEN_SECONDS`,
`FACTORY_MANUAL_TIMEOUT_SECONDS`, `FACTORY_CONTROLLER_TIMEOUT_SECONDS`.

## API summary

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/telemetry/events` | Ingest `VEHICLE_ARRIVED` / `VEHICLE_CLEARED` events (idempotent by `event_id`, out-of-order safe) |
| POST | `/api/junctions` | Create a junction dynamically (`{"junction_id": "B"}`) |
| GET | `/api/junctions` | List junctions with live state snapshots |
| GET | `/api/junctions/:id/state` | Desired vs actual signals, queues, mode, phase, axis scores, controller status |
| POST | `/api/junctions/:id/commands` | Operator intents: `MANUAL_GREEN_REQUEST`, `RETURN_TO_AUTOMATIC` (raw-state writes → 400) |
| POST | `/api/controller/ack` | Simulate the PLC link: `ACK` / `NACK` / `OFFLINE` / `DELAYED` |
| GET | `/api/junctions/:id/history` | Immutable audit log, filterable by `event_type`, `direction`, `mode`, `limit` |
| GET | `/api/junctions/:id/events` | Server-Sent Events stream of live state snapshots |
| GET | `/` | Operator console (vanilla HTML/CSS/JS, no build step) |
| GET | `/healthz` | Liveness probe |

Full details: [API.md](API.md) · Postman collection:
[docs/postman_collection.json](docs/postman_collection.json) ·
Plain-language design walkthrough: [WALKTHROUGH.md](WALKTHROUGH.md)

---

## 1. Architecture & Concurrency Strategy

The code is split into four layers with one-way dependencies, so the
safety logic can be tested and trusted on its own:

| Layer | Code | Responsibility |
|---|---|---|
| Transport | `app/api/routes.py`, `app/api/flask_app.py`, `run.py` | Flask REST API + SSE + static console. Parses/validates HTTP, renders JSON. Contains **no traffic rules**. |
| Domain engine | `app/domain/engine.py`, `app/domain/models.py` | `JunctionEngine`: the state machine, scheduler, safety invariants, manual/emergency arbitration, controller-failure handling. Pure Python — no Flask, no sqlite3, no threads, no `sleep()`; every method takes an explicit `now`. |
| Persistence | `app/persistence/store.py` | `SqliteStore` (sqlite3 stdlib): engine snapshots per junction + append-only audit log. |
| Controller adapter | `app/controller/adapter.py` | Simulates the physical PLC: `transmit(desired, now)` → ACK now / ACK after a delay / NACK / silence. Swappable for a real PLC protocol without touching the engine. |
| Runtime glue | `app/runtime/actor.py`, `app/runtime/manager.py` | One actor per junction; `JunctionManager` owns the store, restores junctions on startup, creates them dynamically. |

All timing values live in `EngineConfig` (`app/config.py`) — yellow 5s,
all-red 2s, minimum green 8s, max green 60s, starvation threshold 45s,
manual timeout 120s, controller timeout 3s — so tests inject shortened
durations and the HTTP layer hard-codes nothing.

**Concurrency — the actor model.** Each junction has one FIFO queue and
one worker thread (`JunctionActor`). *Every* engine mutation — telemetry
events, operator commands, controller behaviour changes, and the
periodic `tick(now)` — is submitted to that queue and executed by the
worker, one at a time, in arrival order. Consequences:

- The engine needs **no locks**: inside the engine the world is
  single-threaded, so the classic read-modify-write race (two requests
  both reading "queue = 2" and both writing "queue = 3") is impossible
  by construction.
- Ordering is total and explainable: the audit log shows exactly the
  order in which inputs were applied.
- Different junctions have different actors and run in parallel; they
  share nothing mutable.
- Timers cannot be starved by request floods: the worker interleaves a
  scheduled `tick` between queued messages whenever one is due, instead
  of only ticking when the queue is idle.
- HTTP handlers never touch the engine directly; they submit a function
  to the actor and wait for its result (domain errors propagate back and
  are mapped to 400/409/404 by `DomainError.http_status`).

The engine emits audit entries through an `audit_sink` callback wired by
the runtime to the store — that single callback is the engine's entire
coupling to the database.

**Desired vs actual.** The engine never assumes a command took effect.
It transmits the *desired* signal pattern to the controller adapter;
*actual* changes only when the controller ACKs. Divergence, NACK or
timeout → DEGRADED (desired forced to ALL_RED) → FAIL_SAFE after
`controller_max_retries` (3) failed attempts, with automatic recovery
when an ACK lands.

## 2. Scheduling & State Machine

**Phases.** The junction cycles `GREEN → YELLOW (5s) → ALL_RED (2s) →
GREEN`. `start_transition()` is the *only* way green changes axis, and
it always enters YELLOW first; `_advance_phase()` can only move forward
through the clearance phases as their deadlines pass. There is no code
path — scheduler, manual override, or emergency preemption — that skips
a phase.

**Desired signals are derived, not stored.** `_compute_desired()` is a
pure function of (phase, green_axis, mode): both directions of one axis
are always set together, only one axis can be non-red, and
DEGRADED/FAIL_SAFE force ALL_RED. A conflicting-green pattern is
therefore *unrepresentable*; `_assert_safe()` additionally validates
every pattern before transmission.

**Modes.** `AUTOMATIC` (scheduler drives), `MANUAL` (an operator's
green request is honoured, with expiry), `DEGRADED` / `FAIL_SAFE`
(controller link broken; all-red desired, retrying).

**Scheduling.** In AUTOMATIC mode the scheduler compares the two axes
with a deterministic scoring function:

```
score(axis) = 10.0 × queue_size(axis)
            +  2.0 × Σ priority_weight(vehicle)     for vehicles on the axis
            +  0.5 × longest_wait_seconds(axis)
            + 1000   if longest_wait ≥ 45s           (starvation protection)

priority_weight: EMERGENCY 50 · TRUCK 10 · FORKLIFT 5 · EMPLOYEE_VEHICLE 1
```

The green axis keeps green for at least `min_green_seconds` (8s). After
that, the challenger axis wins if any of these holds: the current axis
has no vehicles waiting; `max_green_seconds` (60s) elapsed; the
challenger is starving (the +1000 boost dominates any ordinary score);
or the challenger's score beats the holder's by more than the switch
margin (5). Every decision is written to the audit log
(`SCHEDULER_DECISION`, with both scores) so it can be explained later.

**Emergency preemption.** An EMERGENCY vehicle waiting on the non-green
axis preempts immediately: it ignores minimum-green, cancels any manual
override (`MANUAL_OVERRIDDEN_BY_EMERGENCY`), and retargets an
in-progress clearance — but the YELLOW → ALL_RED clearance itself is
never shortened.

**Manual override arbitration.** `MANUAL_GREEN_REQUEST {direction}`:
refused with **409** if a conflicting manual override is active, if an
EMERGENCY waits on the other axis, or while DEGRADED/FAIL_SAFE. A
granted override expires after `manual_timeout_seconds` (120s) back to
AUTOMATIC (`MANUAL_EXPIRED`). `RETURN_TO_AUTOMATIC` cancels it at once.

**Telemetry rules.** Events are deduplicated by `event_id`
(idempotent); per-vehicle `sequence_no` makes replayed/late steps
no-ops (`EVENT_STALE`); a `VEHICLE_CLEARED` that arrives before its
`VEHICLE_ARRIVED` leaves a tombstone so the late arrival cannot
resurrect the vehicle; queue counts are derived from the vehicle table
and can never go below zero. Malformed payloads are rejected with 400
at `TelemetryEvent.from_payload()`.

## 3. Crash Recovery Protocol

State is persisted continuously: after every state change the actor
saves the engine snapshot (`JunctionEngine.to_dict()` — phase, queues,
processed event IDs, sequence numbers, tombstones, mode, controller
behaviour) to SQLite, and every audit entry is appended to the audit
table in the same moment it is emitted. A restart therefore loses
nothing that was acknowledged.

On startup, `JunctionManager` reloads every junction through
`JunctionEngine.restore()`, which does **not** blindly trust the frozen
state — the dangerous moment is mid-change:

- If the saved phase was YELLOW or ALL_RED (killed mid-transition), or
  a controller command was still awaiting its ACK, recovery forces
  **ALL_RED for one clearance interval**, then grants green to the axis
  that was scheduled next. (A real signal controller also falls back to
  all-red on power cycle; software and hardware make the same safe
  assumption.)
- Persisted `actual` signals are forced to ALL_RED for the same reason.
- A manual override whose deadline passed while the process was down is
  dropped; the junction returns in AUTOMATIC.
- A DEGRADED junction stays DEGRADED and retries immediately.
- A `RECOVERY` audit entry records what was found and what was done.

Verified behaviour: killing the server mid-run and restarting on the
same database restores queues and the full audit history (see the
smoke-test notes in the project history; the protocol is also covered
by unit tests: mid-transition recovery, pending-ACK recovery, and
snapshot round-trip including the dedupe set).

## 4. Assumptions / Questions / Requirement Issues

- **Axes, not directions, hold green.** NORTH+SOUTH move together and
  EAST+WEST move together (stated in the brief's invariant wording);
  per-direction greens are out of scope.
- **One controller per junction**, simulated in-process. The adapter's
  ACK delay/timeout model stands in for network + PLC latency; a
  production deployment would implement the same `transmit()` contract
  over a real protocol (e.g. Modbus/TCP).
- **Event timestamps are client-supplied** (epoch seconds or ISO-8601)
  and are trusted for wait-time computation; server receipt time drives
  phase deadlines. A clock-skewed sensor can distort wait times but
  cannot violate a safety invariant.
- **`POST /api/controller/ack` semantics:** the endpoint *sets the
  simulated controller's behaviour* (ACK/NACK/OFFLINE/DELAYED) rather
  than acknowledging one specific command — this matches its role as a
  simulation control for evaluators. It accepts an optional
  `junction_id`; without one it applies to all junctions.
- **DELAYED ACKs beyond the controller timeout** are treated as
  failures (DEGRADED) even if the ACK eventually lands; the retry of
  the fail-safe pattern is what recovers the junction. This is the
  conservative reading of "delayed ACK" simulation.
- **No authentication** on the API/console — it is an internal factory
  tool in this assessment's scope; adding auth is listed under Next
  Steps.
- **SQLite** was chosen from the allowed databases (PostgreSQL/MySQL/
  SQLite) for zero-setup reproducibility; the store is isolated behind
  `SqliteStore`, so swapping the database touches one class.

## 5. Implementation Status & Next Steps

**Completed** (all covered by the automated test suite or the live
smoke test):

- [x] Idempotent & out-of-order telemetry ingestion
  (`POST /api/telemetry/events`): dedupe by `event_id`, per-vehicle
  sequence checks, clear-before-arrival tombstones, queue floor at 0,
  malformed payloads → 400.
- [x] Deterministic scheduling with the documented scoring formula and
  starvation protection (+1000 boost past 45s, max-green rotation).
- [x] Hard safety invariants: conflicting greens unrepresentable by
  construction + `_assert_safe()` on every transmission; mandatory
  YELLOW → ALL_RED clearance on every axis change.
- [x] Desired vs actual tracking; DEGRADED on NACK/timeout, FAIL_SAFE
  after 3 failed attempts, automatic recovery on ACK.
- [x] Emergency preemption (incl. retargeting an in-progress clearance
  and cancelling manual override) and manual-override arbitration
  (409s, 120s expiry).
- [x] Concurrency control: per-junction actor (serialized queue +
  worker thread); timers interleaved so request floods cannot starve
  phase advancement.
- [x] Crash recovery protocol (SQLite snapshots + `restore()` rules in
  §3), verified by unit tests and a live kill/restart check.
- [x] Controller simulation (`POST /api/controller/ack`: ACK / NACK /
  OFFLINE / DELAYED) and the filterable audit log
  (`GET /api/junctions/:id/history`).
- [x] Dynamic junction creation (`POST /api/junctions`) — nothing in
  the engine, runtime or UI hard-codes Junction A.
- [x] Operational dashboard: live junction view (desired vs actual per
  direction, queues, mode, controller status, divergence warning),
  SSE real-time updates, simulation panel (arrivals/clears incl.
  emergency, manual override, controller behaviours), 1-click
  concurrent stress test, filterable audit table, junction switcher +
  create form, error banner for offline backend / rejected commands,
  command buttons disabled during transitions.
- [x] Automated tests: 33 pytest tests (domain engine on a fake clock
  + full API stack + a live-server SSE test), all passing.

**Next steps** (honest gaps, in priority order):

- Persist the *intake* of telemetry events before processing, so an
  event received microseconds before a crash is replayed on recovery
  (today only processed state is durable).
- Authentication/authorization for the operator API and console.
- Split junctions across processes with a real message broker for a
  plant-wide deployment; replace the simulated adapter with a real PLC
  protocol behind the same `transmit()` contract.
- A historical metrics view (throughput/wait-time charts) on top of the
  audit log.

## 6. AI / Tool Usage

I built this project with the help of Claude (Anthropic), which I used as a coding and documentation assistant. I designed, ran, and tested the system myself, and I can explain, debug, and modify every part of the implementation.

---

*Md Mehedi Hossain — Factory Floor Traffic & Bay Interlock System.
Companion document: [WALKTHROUGH.md](WALKTHROUGH.md) explains the
design in plain language.*
