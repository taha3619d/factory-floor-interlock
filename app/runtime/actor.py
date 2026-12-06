"""Runtime: the actor model that drives each junction engine.

Every junction gets exactly one :class:`JunctionActor`: a FIFO queue plus a
single worker thread. ALL engine mutations — telemetry events, operator
commands, controller behaviour changes and the periodic ``tick(now)`` —
are submitted to that queue and executed by the worker thread, one at a
time, in arrival order. The engine therefore never needs locks, and two
requests can never interleave inside the state machine (the classic
read-modify-write race is impossible by construction).

The worker also:

* drives time — when the queue is idle it wakes every ``tick_interval``
  seconds and calls ``engine.tick(time.time())`` (timers are advanced by
  the runtime, never by ``sleep()`` inside HTTP handlers);
* persists — after any change it saves the engine snapshot to SQLite;
* publishes — it pushes state snapshots to SSE subscribers whenever the
  visible state changes.

HTTP handlers never touch the engine directly; they ``submit()`` a
function and wait for the worker's result, which becomes the response.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import traceback
from concurrent.futures import Future

from app.domain.engine import JunctionEngine


class JunctionActor:
    def __init__(
        self,
        engine: JunctionEngine,
        store,
        tick_interval: float = 0.2,
    ) -> None:
        self.engine = engine
        self.store = store
        self.junction_id = engine.junction_id
        self._tick_interval = tick_interval
        self._queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"junction-actor-{self.junction_id}",
            daemon=True,
        )
        self._subscribers: set[queue.Queue] = set()
        self._sub_lock = threading.Lock()
        self._last_state_json: str | None = None
        self._last_snapshot_json: str | None = None
        self._last_tick: float = 0.0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        # Persist the starting state so a brand-new junction exists in the
        # store even before the first event arrives.
        self._persist(time.time(), force=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    # ------------------------------------------------------------------
    # Submission API (called from HTTP handler threads)
    # ------------------------------------------------------------------
    def submit(self, fn, timeout: float = 10.0):
        """Run ``fn(engine, now)`` on the worker thread; return its result.

        Domain errors raised by the engine propagate to the caller.
        """
        fut: Future = Future()
        self._queue.put((fn, fut))
        return fut.result(timeout=timeout)

    def handle_event(self, event) -> dict:
        return self.submit(lambda e, now: e.handle_event(event, now))

    def handle_command(self, payload: dict) -> dict:
        return self.submit(lambda e, now: e.handle_command(payload, now))

    def set_controller_behaviour(
        self, behaviour: str, delay_seconds: float = 0.0
    ) -> dict:
        return self.submit(
            lambda e, now: e.set_controller_behaviour(behaviour, delay_seconds, now)
        )

    def snapshot(self) -> dict:
        return self.submit(lambda e, now: e.snapshot(now))

    # ------------------------------------------------------------------
    # SSE subscribers
    # ------------------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._sub_lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._sub_lock:
            self._subscribers.discard(q)

    def _broadcast(self, snapshot: dict) -> None:
        with self._sub_lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(snapshot)
            except queue.Full:
                # A slow consumer misses an intermediate frame rather than
                # blocking the junction worker.
                pass

    # ------------------------------------------------------------------
    # Worker loop
    # ------------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                fn, fut = self._queue.get(timeout=self._tick_interval)
            except queue.Empty:
                self._tick()
                continue
            now = time.time()
            try:
                result = fn(self.engine, now)
            except BaseException as exc:  # domain errors -> the HTTP caller
                fut.set_exception(exc)
            else:
                fut.set_result(result)
            self._after_change(now)
            # Timers must advance even under a flood of requests: if the
            # queue never goes idle, _tick() still runs on schedule.
            if time.time() - self._last_tick >= self._tick_interval:
                self._tick()

    def _tick(self) -> None:
        self._last_tick = time.time()
        now = self._last_tick
        try:
            self.engine.tick(now)
        except Exception:
            # A tick must never kill the worker; surface the failure but
            # keep the junction (and its fail-safe behaviour) alive.
            traceback.print_exc()
        self._after_change(now)

    def _after_change(self, now: float) -> None:
        self._persist(now)
        try:
            snap = self.engine.snapshot(now)
        except Exception:
            traceback.print_exc()
            return
        snap_json = json.dumps(snap, sort_keys=True, default=str)
        if snap_json != self._last_snapshot_json:
            self._last_snapshot_json = snap_json
            self._broadcast(snap)

    def _persist(self, now: float, force: bool = False) -> None:
        state_json = json.dumps(self.engine.to_dict(), sort_keys=True)
        if force or state_json != self._last_state_json:
            self._last_state_json = state_json
            self.store.save_junction(
                self.junction_id, self.engine.to_dict(), now
            )
