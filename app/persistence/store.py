"""Persistence layer: SQLite storage for junction state and the audit log.

Two kinds of data are stored:

* ``junctions`` — one row per junction holding the full engine snapshot
  produced by ``JunctionEngine.to_dict()`` (JSON). Saving after every state
  change means a process restart loses nothing: queues, processed event
  IDs, sequence numbers, mode and controller behaviour all survive.
* ``audit_log`` — an append-only table. Rows are only ever INSERTed, never
  updated or deleted, so the history can be trusted in an investigation.
  The engine writes here through its ``audit_sink`` callback (see
  :meth:`SqliteStore.make_audit_sink`), which keeps the engine itself
  completely database-free.

A single connection guarded by a lock is used: the junction worker threads
are the only writers, and SQLite serialises access anyway.
"""
from __future__ import annotations

import json
import sqlite3
import threading

_SCHEMA = """
CREATE TABLE IF NOT EXISTS junctions (
    junction_id TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    junction_id TEXT NOT NULL,
    timestamp   REAL NOT NULL,
    event_type  TEXT NOT NULL,
    direction   TEXT,
    mode        TEXT,
    details     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_junction_time
    ON audit_log (junction_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_audit_type
    ON audit_log (junction_id, event_type);
"""


class SqliteStore:
    """Thread-safe SQLite store for engine snapshots + audit entries."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------------
    # Junction snapshots
    # ------------------------------------------------------------------
    def save_junction(self, junction_id: str, state: dict, now: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO junctions (junction_id, state, updated_at)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(junction_id) DO UPDATE SET"
                "   state = excluded.state, updated_at = excluded.updated_at",
                (junction_id, json.dumps(state), now),
            )
            self._conn.commit()

    def load_junction(self, junction_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM junctions WHERE junction_id = ?",
                (junction_id,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["state"])

    def list_junction_ids(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT junction_id FROM junctions ORDER BY junction_id"
            ).fetchall()
        return [r["junction_id"] for r in rows]

    # ------------------------------------------------------------------
    # Audit log (append-only)
    # ------------------------------------------------------------------
    def append_audit(self, entry: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log"
                " (junction_id, timestamp, event_type, direction, mode, details)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    entry["junction_id"],
                    float(entry["timestamp"]),
                    entry["event_type"],
                    entry.get("direction"),
                    entry.get("mode"),
                    json.dumps(entry.get("details") or {}),
                ),
            )
            self._conn.commit()

    def make_audit_sink(self):
        """Return a callable suitable for ``JunctionEngine(audit_sink=...)``.

        The engine calls it with one audit-entry dict per event; the store
        appends the entry to the audit table. This single callback is the
        entire coupling between the domain engine and the database.
        """

        def _sink(entry: dict) -> None:
            self.append_audit(entry)

        return _sink

    def query_audit(
        self,
        junction_id: str,
        event_type: str | None = None,
        direction: str | None = None,
        mode: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """Newest-first audit entries for a junction, with optional filters."""
        clauses = ["junction_id = ?"]
        params: list = [junction_id]
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if direction:
            clauses.append("direction = ?")
            params.append(direction)
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        limit = max(1, min(int(limit), 1000))
        sql = (
            "SELECT timestamp, junction_id, event_type, direction, mode, details"
            " FROM audit_log WHERE " + " AND ".join(clauses)
            + " ORDER BY id DESC LIMIT ?"
        )
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [
            {
                "timestamp": r["timestamp"],
                "junction_id": r["junction_id"],
                "event_type": r["event_type"],
                "direction": r["direction"],
                "mode": r["mode"],
                "details": json.loads(r["details"]),
            }
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
