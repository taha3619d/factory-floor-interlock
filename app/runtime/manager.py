"""Runtime: the junction manager — owns the store and all actors.

On startup the manager restores every junction found in SQLite through
``JunctionEngine.restore()`` (which applies the crash-recovery protocol:
mid-transition or un-ACKed state comes back as ALL_RED with a RECOVERY
audit entry). If the database is empty it creates a default junction "A"
so the console works out of the box.

Junctions are created dynamically at runtime; the engine and UI never
hard-code a junction id.
"""
from __future__ import annotations

import re
import threading
import time

from app.config import EngineConfig
from app.domain.engine import JunctionEngine
from app.domain.models import ConflictError, NotFoundError, ValidationError
from app.persistence.store import SqliteStore
from app.runtime.actor import JunctionActor

_JUNCTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
DEFAULT_JUNCTION_ID = "A"


class JunctionManager:
    def __init__(
        self,
        config: EngineConfig | None = None,
        db_path: str = "factory_interlock.db",
        tick_interval: float = 0.2,
    ) -> None:
        self.config = config or EngineConfig.from_env()
        self.store = SqliteStore(db_path)
        self._tick_interval = tick_interval
        self._actors: dict[str, JunctionActor] = {}
        self._lock = threading.Lock()
        for junction_id in self.store.list_junction_ids():
            self._actors[junction_id] = self._start_actor(junction_id)
        if not self._actors:
            self.create_junction(DEFAULT_JUNCTION_ID)

    # ------------------------------------------------------------------
    # Actor construction (fresh or restored)
    # ------------------------------------------------------------------
    def _start_actor(self, junction_id: str) -> JunctionActor:
        sink = self.store.make_audit_sink()
        data = self.store.load_junction(junction_id)
        if data is not None:
            engine = JunctionEngine.restore(
                data, self.config, sink, time.time()
            )
        else:
            engine = JunctionEngine(
                junction_id, config=self.config, audit_sink=sink
            )
        actor = JunctionActor(engine, self.store, self._tick_interval)
        actor.start()
        return actor

    # ------------------------------------------------------------------
    # Public API used by the transport layer
    # ------------------------------------------------------------------
    def create_junction(self, junction_id: str) -> JunctionActor:
        if not isinstance(junction_id, str) or not _JUNCTION_ID_RE.match(
            junction_id or ""
        ):
            raise ValidationError(
                "junction_id must be 1-32 chars of letters, digits, '-' or '_'"
            )
        with self._lock:
            if junction_id in self._actors:
                raise ConflictError(f"junction {junction_id!r} already exists")
            actor = self._start_actor(junction_id)
            self._actors[junction_id] = actor
            return actor

    def get_actor(self, junction_id: str) -> JunctionActor:
        actor = self._actors.get(junction_id)
        if actor is None:
            raise NotFoundError(f"unknown junction: {junction_id!r}")
        return actor

    def junction_ids(self) -> list[str]:
        return sorted(self._actors)

    def list_snapshots(self) -> list[dict]:
        return [self._actors[j].snapshot() for j in self.junction_ids()]

    def all_actors(self) -> list[JunctionActor]:
        return [self._actors[j] for j in self.junction_ids()]

    def shutdown(self) -> None:
        for actor in self._actors.values():
            actor.stop()
        self.store.close()
