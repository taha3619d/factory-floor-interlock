# Walkthrough — Factory Floor Traffic & Bay Interlock System

A plain-language guide for Md Mehedi Hossain, so you can understand this
system well enough to explain it, defend it, and modify it in a technical
review. Read it once, then follow the 15-minute study checklist at the end.

---

## 1. The system in one paragraph (say it like this)

> "I built a traffic-light controller for a factory floor. Forklifts, trucks,
> AGVs and emergency vehicles all share the same corridors, and where two
> corridors cross you get a junction — if both directions get a green light
> at the same time, vehicles crash. So my system is the brain for that
> junction. Vehicles report 'I arrived' and 'I cleared' through a REST API,
> the system keeps a queue for each direction, and a scheduler decides which
> direction gets green next, based on queue size, vehicle priority and how
> long each side has been waiting. The safety rules are hard rules, not
> preferences: the two crossing directions can never be green together,
> every change of green goes through yellow and then all-red first, and if
> the physical signal controller stops answering, everything goes to red.
> The whole state is saved in a database, so if the program crashes and
> restarts, it recovers safely instead of guessing."

Words you should know before the review:

- **Axis** — a pair of opposite directions that move together. NORTH+SOUTH
  is one axis (called NS), EAST+WEST is the other (EW). The junction is
  really a fight between two axes, not four directions.
- **Interlock** — a safety lock: one thing is physically/logically prevented
  from happening while another is active. Here: EW green is "interlocked"
  against NS green.
- **Invariant** — a rule that must be true at every moment, no exceptions.
- **PLC** — Programmable Logic Controller, the industrial box that actually
  switches the physical lights. Our controller adapter simulates one.
- **Epoch seconds** — time written as one number (seconds since 1970). The
  engine does all its timing with these numbers.

---

## 2. The four layers — what each one does, and why they are separate

The code is split into four layers. Each layer has one job, and each layer
only talks to the layer below it. The point of the split: the safety logic
can be tested and trusted on its own, without a web server or a database
getting in the way.

### Layer 1 — Transport: the REST API (`app/api/`)

This is the Flask part: the endpoints live in `app/api/routes.py`, the
`create_app()` factory that wires everything together lives in
`app/api/flask_app.py`, and `run.py` at the project root is what you
actually start. It receives HTTP requests (JSON in, JSON out),
checks the basic shape of the request, and hands the work inward. It
contains **no traffic rules at all**. If Flask were replaced with another
framework tomorrow, this is the only layer that would change.

Key endpoints: `POST /api/telemetry/events` (vehicles arriving/clearing),
`POST /api/junctions/:id/commands` (operator intents like
`MANUAL_GREEN_REQUEST`), `POST /api/junctions` (create a junction),
`GET /api/junctions/:id/state`, `GET /api/junctions/:id/history`,
`POST /api/controller/ack` (simulate the physical controller answering,
refusing, or going silent), and a Server-Sent Events stream
(`GET /api/junctions/:id/events`) that pushes live state to the operator
console. (Server-Sent Events = a one-way live feed from server to browser,
simpler than WebSockets.)

Payload validation lives at the border of the domain, in
`TelemetryEvent.from_payload()` in `app/domain/models.py` — a malformed
event (missing field, bad direction, bad vehicle type) raises
`ValidationError`, which the API turns into HTTP 400.

### Layer 2 — Domain engine (`app/domain/engine.py`, `app/domain/models.py`)

This is the brain: the `JunctionEngine` class. It is **pure Python** — no
Flask imports, no database imports, no threads, and no `sleep()`. Every
method takes the current time as an argument (`now`), which sounds like a
small thing but is the most important design decision in the project (see
the Q&A — it is why the tests are fast and deterministic).

The engine owns: the signal state machine (which axis is green, and the
GREEN → YELLOW → ALL_RED → GREEN cycle), the vehicle queues, the scheduler
that picks the next green, the manual-override rules, the emergency
preemption rules, and the failure handling when the controller misbehaves.
All timing numbers come from `EngineConfig` in `app/config.py` (yellow 5s,
all-red 2s, minimum green 8s, manual timeout 120s, and so on) — nothing is
hard-coded inside the engine, so tests can inject tiny durations.

`app/domain/models.py` is the vocabulary: direction/axis constants,
vehicle types and their priority weights (EMERGENCY 50, TRUCK 10,
FORKLIFT 5, EMPLOYEE_VEHICLE 1), and the error types (`ValidationError` →
400, `ConflictError` → 409).

### Layer 3 — Persistence (`app/persistence/`)

SQLite storage, implemented as the `SqliteStore` class in
`app/persistence/store.py`. It saves two things: (a) a snapshot of each junction's
full engine state (the engine produces it with `to_dict()`), and (b) the
audit log — an append-only record of everything that happened
(arrivals, decisions, phase changes, failures, recoveries). "Append-only"
means rows are only ever inserted, never edited or deleted, so the history
can be trusted in an investigation. Because state lives in SQLite and not
just in memory, a restart does not lose the queues or the history.

The engine never talks to SQLite directly. When the engine is created it
is handed an `audit_sink` — a simple callback function. The engine calls
it for every audit entry; the runtime wires that callback to the
persistence layer. That one small trick is what keeps the engine
database-free and unit-testable.

### Layer 4 — Controller adapter (`app/controller/adapter.py`)

This simulates the physical PLC/signal box. The engine never changes the
"actual" lights itself. It calls `ControllerAdapter.transmit(desired, now)`
— "here is the signal pattern I want" — and the adapter answers like a
real controller would:

- `ACK` — "done, lights changed" (immediately),
- `DELAYED` — "done, but only after a delay",
- `NACK` — "refused",
- `OFFLINE` — silence, no answer ever comes.

The behaviour can be switched at runtime through `POST /api/controller/ack`,
which is how you demo (and test) what happens when the hardware link fails.
In a real deployment this one class is what you would rewrite to speak a
real PLC protocol; everything above it stays the same.

### The runtime glue (`app/runtime/`)

Not a "layer" exactly, but important: this is where each junction gets its
own message queue and worker thread (the actor model — section 5). The
actor itself is the `JunctionActor` class in `app/runtime/actor.py`; the
`JunctionManager` in `app/runtime/manager.py` owns one actor per junction,
restores junctions from SQLite on startup, and creates new ones on
request. This is also where a background timer sends the engine its
`tick(now)` calls, and where state changes are pushed out to the SSE
stream and saved to SQLite. The web page
(the operator console in `static/`) is served by the same Flask app.

---

## 3. One full scenario, end to end

Setup: Junction A. The NS axis (NORTH+SOUTH) has been green for a while.
No vehicles are waiting anywhere. The physical controller is healthy
(behaviour = ACK).

**Step 1 — A truck arrives on the EAST side.**
A sensor (or the simulation panel in the UI) sends:

```
POST /api/telemetry/events
{ "event_id": "evt-101", "junction_id": "A", "vehicle_id": "TRUCK-7",
  "vehicle_type": "TRUCK", "direction": "EAST",
  "event_type": "VEHICLE_ARRIVED", "sequence_no": 1, "timestamp": ... }
```

The API validates it (`TelemetryEvent.from_payload()`), puts it on
Junction A's queue, and the junction's worker hands it to
`JunctionEngine.handle_event()`. The engine records the truck in its
vehicle table (`_apply_arrival()`), writes a `VEHICLE_ARRIVED` audit
entry, and immediately runs a decision cycle (`tick(now)`).

**Step 2 — The scheduler scores both axes.**
`_decide()` calls `score_axis()` for each axis:

```
score(axis) = 10 × (number of vehicles waiting on the axis)
            +  2 × (sum of priority weights of those vehicles)
            +  0.5 × (seconds the longest-waiting vehicle has waited)
            +  1000 bonus if that wait is over 45 seconds (starvation guard)
```

NS has nobody waiting → score 0. EW has one truck → 10×1 + 2×10 + ~0 = 30.
NS has already had its minimum green (8s), its queue is empty, and 30
beats 0 by more than the switch margin (5) — so the scheduler chooses EW.
It writes a `SCHEDULER_DECISION` audit entry showing both scores, so the
decision is explainable later. Note what did *not* happen: the light did
not just flip. Changing green is a process, not an assignment.

**Step 3 — Clearance: YELLOW, then ALL_RED.**
`start_transition("EW", ...)` is the only door out of green. It sets the
phase to YELLOW and a deadline 5 seconds ahead. The engine recomputes the
desired lights (`_refresh_desired()` → `_compute_desired()`): NS = YELLOW,
EW = RED. Before anything is sent, `_assert_safe()` checks the pattern.
Then `_issue_command()` transmits it to the controller adapter; the
adapter says ACK, so `_apply_ack()` copies desired into **actual** — only
now do the "real" lights change.

As the runtime keeps ticking, `_advance_phase()` moves the machine
forward when deadlines pass: after 5s of yellow → phase ALL_RED (every
direction red, 2 seconds — this gap is what lets a vehicle that entered
late clear the junction box). After 2s → phase GREEN, `green_axis`
becomes EW, and a `GREEN_GRANTED` audit entry is written. Desired is
recomputed (EW = GREEN, NS = RED), transmitted, ACKed, and applied to
actual.

**Step 4 — The truck crosses and leaves.**
The truck drives through and a `VEHICLE_CLEARED` event arrives.
`_apply_clear()` removes it from the vehicle table; the EW queue drops to
0. If a forklift is now waiting on NORTH, the same cycle repeats in the
other direction. If nothing is waiting anywhere, the junction simply
stays green on EW — there is no pointless rotation.

Total elapsed for the switch: 5s yellow + 2s all-red. That delay is not
inefficiency — it is the safety margin, and it is exactly what a real
traffic interlock does.

---

## 4. How each hard safety invariant is enforced in code

### Invariant 1 — NS and EW are never GREEN at the same time

Enforced **by construction** in `JunctionEngine._compute_desired()`
(`app/domain/engine.py`). The engine never stores four independent light
values that code can poke at. Instead, the desired lights are *calculated*
from just two facts — the current phase and which axis owns it — and the
calculation can only ever make one axis non-red. There is literally no
variable a bug could set to produce "NS green and EW green". As a second
line of defence, `_assert_safe()` runs on every new desired pattern
inside `_refresh_desired()` and raises an error if both axes are green
(or if one axis is yellow while the other is green). So the rule is
checked on every single signal change, forever.

### Invariant 2 — Every green change goes GREEN → YELLOW (5s) → ALL_RED (2s) → GREEN

`JunctionEngine.start_transition()` is the only function that can start
changing which axis is green, and all it does is enter the YELLOW phase
with a deadline. `JunctionEngine._advance_phase()` is the only function
that moves phases forward, and it can only move YELLOW → ALL_RED → GREEN,
in that order, when each deadline (`yellow_seconds`, then
`all_red_seconds`, both from `EngineConfig` in `app/config.py`) has
passed. No code path — not the scheduler, not manual override, not even
emergency preemption — can skip a phase. An emergency makes the system
*start* the clearance immediately (it ignores the minimum-green wait),
but the clearance itself still takes the full yellow + all-red time.

### Invariant 3 — Clients send intentions, never raw signal states

There is no "set the light to GREEN" endpoint, on purpose.
`JunctionEngine.handle_command()` understands exactly two commands:
`MANUAL_GREEN_REQUEST` (with a direction) and `RETURN_TO_AUTOMATIC`.
Anything else — including a forged `{"type": "SET_SIGNAL", ...}` — raises
`ValidationError` and the API returns 400. The engine then *decides*
whether and how the request happens, following all the other rules.
Same idea on the telemetry side: clients report facts ("a vehicle
arrived"), never instructions ("give me green").

Supporting rules in the same area, also in `handle_event()` and friends:

- **No double-counting:** every event carries an `event_id`; the engine
  keeps `_processed_event_ids` and a repeated ID returns `duplicate`
  without touching the queues (this is called *idempotency* — doing the
  same message twice has the same effect as doing it once).
- **Out-of-order safety:** each vehicle has a sequence number; an event
  with a sequence number at or below the last one seen is ignored as
  stale (`EVENT_STALE`). If a "cleared" message somehow arrives before
  its "arrived" message, `_apply_clear()` leaves a *tombstone* (a small
  "already gone" note) so the late arrival is ignored instead of
  resurrecting a vehicle that already left.
- **Queues never go negative:** queue counts are counted from the actual
  vehicle table, and clearing a vehicle that isn't there changes nothing
  — so the count physically cannot drop below zero.

### Invariant 4 — Desired ≠ actual; on controller failure, everything goes red

The engine keeps two separate signal patterns: `desired` (what the brain
wants) and `actual` (what the controller has confirmed is lit). `actual`
changes in exactly one place — `_apply_ack()` — i.e. only when the
controller acknowledges a transmitted pattern. If the controller answers
NACK, or stays silent past `controller_timeout_seconds` (3s, detected in
`_resolve_pending()`), `_register_controller_failure()` fires: the mode
becomes **DEGRADED**, and `_compute_desired()` now returns all-red no
matter what the phase machine says — red is forced at the same single
point where all desired patterns come from. The engine keeps retrying
the all-red pattern (`_retry_degraded()`); if failures reach
`controller_max_retries` (3), the mode escalates to **FAIL_SAFE**. When
the controller finally ACKs, `_apply_ack()` restores the previous mode,
writes `CONTROLLER_RECOVERED` in the audit log, and normal operation
resumes. The snapshot (`snapshot()`) exposes `desired_signals`,
`actual_signals` and a `diverged` flag, so the operator console can show
"we asked for X, the box is showing Y" instead of hiding the mismatch.

**Manual-override arbitration** (the rules around invariant 3's main
command), in `JunctionEngine._manual_green()`:

- An emergency waiting on the other axis → the manual request is refused
  with `ConflictError` (HTTP 409). Emergency always beats manual.
- A manual override for the *other* axis while one is already active →
  also 409. One operator intent at a time.
- A manual override is refused entirely while the junction is DEGRADED or
  FAIL_SAFE — you don't hand control to a human through a broken link.
- Every manual override carries an expiry (`manual_deadline` = now +
  120s). `_check_manual_expiry()` returns the junction to AUTOMATIC when
  it passes, so a forgotten override can't pin a junction forever.
- And if an emergency arrives *during* a manual override, `_decide()`
  cancels the manual mode on the spot (`MANUAL_OVERRIDDEN_BY_EMERGENCY`)
  and preempts.

---

## 5. The concurrency story, in simple words

"Concurrency" just means: several things happening at the same time —
two vehicles arriving in the same millisecond, an operator clicking a
button while the timer fires. The classic bug is two requests editing
the same state at the same time and corrupting it (both read "queue = 2",
both write "queue = 3", one vehicle is lost).

This system avoids that whole class of bug with the **actor model**.
Picture each junction as a single clerk with a mailbox:

- Every request for that junction — telemetry event, operator command,
  timer tick — is dropped into the junction's one queue (its mailbox),
  in `app/runtime/actor.py` (the `JunctionActor` class;
  `app/runtime/manager.py` owns the actors, one per junction).
- One single worker thread per junction takes messages out **one at a
  time**, in order, and hands each to the engine.
- Because only one message is ever being processed, the engine itself
  needs no locks and no defensive code — inside the engine, the world is
  single-threaded and calm.
- The HTTP handler doesn't touch the engine directly; it puts its message
  in the queue and waits for the worker's answer, which becomes the HTTP
  response.

Two junctions (A and B) have separate clerks, so they run in parallel and
can never corrupt each other. The "Concurrent Stress Test" button in the
console fires 4–5 mixed events at the same instant to prove this: they
land in the queue, get processed one by one, and the counts come out
exactly right.

One more detail worth knowing: the worker doesn't only tick when the
mailbox is empty. In `app/runtime/actor.py` it checks after every message
whether a tick is due and runs one then, too — so a flood of requests can
never starve the phase timers. (That was a real bug caught by a test:
poll the state fast enough and, in the first version, the lights never
changed.)

One honest detail: the engine's methods take `now` as an argument instead
of reading the clock themselves. The runtime's worker passes real time;
tests pass fake time. Same code, two clocks.

---

## 6. Crash recovery, in simple words

The program saves its homework as it goes. After changes, the junction's
full state (phase, queues, which events were already processed, sequence
numbers, controller behaviour — everything in `JunctionEngine.to_dict()`)
is stored in SQLite, and every audit entry is appended to the audit
table.

If the process is killed — power cut, crash, someone closes the terminal
— then on the next start the persistence layer (`SqliteStore` in
`app/persistence/store.py`, driven by the `JunctionManager` in
`app/runtime/manager.py`) loads the saved state and
`JunctionEngine.restore()` rebuilds the engine. But it doesn't blindly
trust the frozen state, because the dangerous moment is *mid-change*:

- If the saved phase was YELLOW or ALL_RED (we died in the middle of
  switching), or a controller command was still waiting for its ACK,
  recovery assumes the worst: it forces everything to ALL_RED for one
  clearance interval, and only then grants green to the axis that was
  scheduled next. When a real signal box loses power it also falls back
  to red, so the software and the hardware make the same safe assumption.
- If a manual override had already expired while the program was down,
  it is dropped and the junction comes back in AUTOMATIC.
- A `RECOVERY` audit entry is written explaining what was found and what
  was done, so the incident is visible in the history afterwards.

In short: **when in doubt, go red, wait one clearance, then resume** —
and the queues and history survive because they were in the database,
not only in memory.

---

## 7. Ten likely review questions — and strong, honest answers

**Q1. How do you guarantee the two axes are never green together?**
"Two ways. First, by construction: the desired lights aren't stored as
four independent values — they're computed by `_compute_desired()` from
the phase and the owning axis, and that function can only make one axis
non-red, so a conflicting pattern can't even be represented. Second, by
checking: `_assert_safe()` validates every pattern before it's sent to
the controller and raises if it ever saw one. There's a test that hammers
the engine with random events and asserts the invariant after every step."

**Q2. Why keep 'desired' and 'actual' signals separate? Isn't that over-engineering?**
"It's the difference between what I asked for and what is really lit. A
real controller can be slow, refuse, or be unplugged. If I only stored
one copy, I'd be believing my own commands. Actual only changes when the
controller ACKs, so when they disagree the system *knows* it's diverged —
that's what triggers DEGRADED mode and the all-red fail-safe."

**Q3. What exactly happens if the controller goes offline mid-transition?**
"The pending command's ACK never comes. After the 3-second controller
timeout, the junction enters DEGRADED: desired is forced to all-red, and
the engine retries. After 3 failed attempts it's FAIL_SAFE. The phase
machine freezes — nothing moves until the link recovers. When an ACK
finally lands, the previous mode is restored and the recovery is written
to the audit log. You can demo it live with the OFFLINE button in the
console."

**Q4. An emergency vehicle arrives. Walk me through it.**
"The arrival is processed immediately, not at the next tick. If the
emergency's axis isn't green, preemption starts at once — it skips the
minimum-green rule and cancels any manual override — but it still goes
through the full yellow (5s) and all-red (2s) clearance. If a clearance
is already in progress toward the wrong axis, it just retargets which
axis gets green at the end. Emergency changes *how fast we start*, never
*which safety steps we take*."

**Q5. How do you stop one direction from starving forever?**
"Three terms in the score push back against starvation: the score grows
with waiting time (0.5 per second of the longest wait), and past 45
seconds the axis gets a +1000 starvation bonus, which beats any ordinary
queue. There's also a maximum green of 60 seconds after which rotation is
forced if anyone is waiting. The starvation case has its own test."

**Q6. The same event gets delivered twice, or events arrive out of order. What breaks?**
"Nothing, by design. Duplicate `event_id`s are recognised and ignored —
idempotent processing. Per vehicle, sequence numbers mean a replayed or
late step is dropped as stale. And if a 'cleared' beats its 'arrived',
we leave a tombstone so the late arrival doesn't resurrect the vehicle.
Queue counts are derived from the vehicle table, so they can't go
negative or drift from reality."

**Q7. Two operators send conflicting manual-green requests at the same time. Who wins?**
"They can't actually race — the actor queue serialises them, so one is
genuinely first. The first one wins and the junction goes MANUAL for
that axis with a 120-second expiry. The second one, if it's for the
other axis, gets HTTP 409 Conflict. If an emergency shows up, both lose:
emergency preempts manual, always. And if nobody cancels the override,
it expires back to AUTOMATIC on its own."

**Q8. Why the actor model instead of just putting locks around the engine?**
"Locks make every future change dangerous — you have to remember to hold
the right lock in every new code path, and the failure mode is a rare,
irreproducible corruption. With one queue and one worker per junction,
ordering is total and obvious: messages are processed in arrival order,
one at a time. The cost is throughput per junction, but a junction makes
a handful of decisions per second; correctness is worth far more here
than speed."

**Q9. Your tests run in milliseconds, but your yellow phase is 5 seconds. How?**
"Because the engine never reads the clock or sleeps. Every method takes
`now` as a parameter. Tests pass a fake clock — 'it's now t=100, now
t=106' — and the 5-second phase completes instantly. Timings are also
config, so tests can inject yellow = 0.1s. The state machine you test is
byte-for-byte the state machine that runs in production; only the clock
differs."

**Q10. What's the weakest part of this design? What would you do next?**
"Honest answer: it's a single process. The actor-per-junction model is
safe but lives in one machine's memory, with SQLite as the store — fine
for one factory, not for a plant-wide system. Next steps would be:
persist the event intake itself (so events arriving *during* a crash
aren't lost), split junctions across services with a real message
broker, add authentication to the API, and replace the simulated adapter
with a real PLC protocol like Modbus — the adapter boundary was designed
so that last change touches exactly one class."

---

## 8. Your 15-minute self-study checklist

Read in this order — each step builds on the previous one. Don't skip
ahead; the engine won't make sense before the vocabulary.

1. **(2 min)** `README.md` — the architecture section and the API table.
   Get the map of the whole system first.
2. **(2 min)** `app/domain/models.py` — just the constants: directions,
   axes, vehicle types, `PRIORITY_WEIGHT`, the two command names, the
   three error classes. This is the vocabulary everything else uses.
3. **(1 min)** `app/config.py` — the `EngineConfig` numbers. Memorise
   five: yellow 5, all-red 2, min green 8, starvation 45s/+1000, manual
   timeout 120.
4. **(2 min)** `app/domain/engine.py` → `_compute_desired()` and
   `_assert_safe()`. This is invariant 1. Say out loud why conflicting
   greens are impossible.
5. **(2 min)** Same file → `start_transition()` and `_advance_phase()`.
   Trace GREEN → YELLOW → ALL_RED → GREEN with your finger. This is
   invariant 2.
6. **(2 min)** Same file → `score_axis()` and `_decide()`. Compute one
   score by hand (one truck waiting 10 seconds: 10 + 20 + 5 = 35). Then
   find the emergency-preemption branch at the top of `_decide()`.
7. **(2 min)** Same file → `handle_event()` (dedupe + sequence checks)
   and `handle_command()` / `_manual_green()` (the arbitration rules,
   the 409s). This is invariant 3 and its supporting rules.
8. **(1 min)** Same file → `_issue_command()`, `_apply_ack()`,
   `_register_controller_failure()`, then `restore()` at the bottom.
   This is invariant 4 and crash recovery.
9. **(1 min)** `app/controller/adapter.py` — the whole file is short.
   Understand `transmit()` and the four behaviours.
10. **(1 min)** Skim `app/runtime/actor.py` (the `JunctionActor` queue +
    worker, and `app/runtime/manager.py`, which owns the actors) and
    `app/persistence/store.py` (the `SqliteStore` class) — you only
    need two ideas: "one queue + one worker per junction" and "state and
    audit live in SQLite". Then open the operator console, run the
    Concurrent Stress Test, and watch the audit table fill up.

Final self-test before the review: close everything and explain the
truck scenario from section 3 out loud, start to finish, without looking.
If you can do that, you understand the system.
