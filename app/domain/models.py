"""Domain vocabulary: constants, value objects and domain errors.

This module is deliberately framework-agnostic (no Flask, no sqlite3) so the
whole domain can be unit-tested without HTTP or a database.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# --- Directions & axes ---------------------------------------------------
NORTH, SOUTH, EAST, WEST = "NORTH", "SOUTH", "EAST", "WEST"
DIRECTIONS = (NORTH, SOUTH, EAST, WEST)

AXIS_NS = "NS"   # NORTH + SOUTH
AXIS_EW = "EW"   # EAST + WEST
AXES = (AXIS_NS, AXIS_EW)

DIRECTION_AXIS = {NORTH: AXIS_NS, SOUTH: AXIS_NS, EAST: AXIS_EW, WEST: AXIS_EW}
AXIS_DIRECTIONS = {AXIS_NS: (NORTH, SOUTH), AXIS_EW: (EAST, WEST)}


def other_axis(axis: str) -> str:
    return AXIS_EW if axis == AXIS_NS else AXIS_NS


# --- Signal states --------------------------------------------------------
RED, GREEN, YELLOW = "RED", "GREEN", "YELLOW"
SIGNALS = (RED, GREEN, YELLOW)

# --- Phases of the clearance cycle ---------------------------------------
PHASE_GREEN = "GREEN"        # one axis holds green
PHASE_YELLOW = "YELLOW"      # green axis is clearing (yellow)
PHASE_ALL_RED = "ALL_RED"    # mandatory all-red clearance interval

# --- Operating modes -------------------------------------------------------
MODE_AUTOMATIC = "AUTOMATIC"
MODE_MANUAL = "MANUAL"
MODE_DEGRADED = "DEGRADED"    # controller divergence/timeout; all-red desired
MODE_FAIL_SAFE = "FAIL_SAFE"  # retries exhausted; all-red until controller recovers

# --- Vehicle types & priorities -------------------------------------------
EMERGENCY = "EMERGENCY"
TRUCK = "TRUCK"
FORKLIFT = "FORKLIFT"
EMPLOYEE_VEHICLE = "EMPLOYEE_VEHICLE"
VEHICLE_TYPES = (EMERGENCY, TRUCK, FORKLIFT, EMPLOYEE_VEHICLE)

# Higher = served sooner. Used by the scheduler scoring function.
PRIORITY_WEIGHT = {
    EMERGENCY: 50,
    TRUCK: 10,
    FORKLIFT: 5,
    EMPLOYEE_VEHICLE: 1,
}

# --- Telemetry event types --------------------------------------------------
EVENT_ARRIVED = "VEHICLE_ARRIVED"
EVENT_CLEARED = "VEHICLE_CLEARED"
TELEMETRY_EVENTS = (EVENT_ARRIVED, EVENT_CLEARED)

# --- Commands (clients send intents, never raw signal states) ---------------
CMD_MANUAL_GREEN = "MANUAL_GREEN_REQUEST"
CMD_RETURN_AUTO = "RETURN_TO_AUTOMATIC"
COMMANDS = (CMD_MANUAL_GREEN, CMD_RETURN_AUTO)


class DomainError(Exception):
    """Base class for domain errors. `http_status` is a transport hint only."""

    http_status = 400


class ValidationError(DomainError):
    http_status = 400


class ConflictError(DomainError):
    http_status = 409


class NotFoundError(DomainError):
    http_status = 404


@dataclass
class Vehicle:
    vehicle_id: str
    vehicle_type: str
    direction: str
    arrived_at: float          # epoch seconds (event timestamp)
    sequence_no: int

    def to_dict(self) -> dict:
        return {
            "vehicle_id": self.vehicle_id,
            "vehicle_type": self.vehicle_type,
            "direction": self.direction,
            "arrived_at": self.arrived_at,
            "sequence_no": self.sequence_no,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Vehicle":
        return cls(
            vehicle_id=d["vehicle_id"],
            vehicle_type=d["vehicle_type"],
            direction=d["direction"],
            arrived_at=float(d["arrived_at"]),
            sequence_no=int(d["sequence_no"]),
        )


@dataclass
class TelemetryEvent:
    event_id: str
    junction_id: str
    vehicle_id: str
    vehicle_type: str
    direction: str
    event_type: str            # VEHICLE_ARRIVED | VEHICLE_CLEARED
    sequence_no: int
    timestamp: float           # epoch seconds

    @classmethod
    def from_payload(cls, payload: dict) -> "TelemetryEvent":
        """Validate a raw telemetry payload. Raises ValidationError (-> 400)."""
        if not isinstance(payload, dict):
            raise ValidationError("payload must be a JSON object")
        required = (
            "event_id", "junction_id", "vehicle_id", "vehicle_type",
            "direction", "event_type", "sequence_no", "timestamp",
        )
        missing = [k for k in required if payload.get(k) in (None, "")]
        if missing:
            raise ValidationError(f"missing required fields: {', '.join(missing)}")
        if payload["direction"] not in DIRECTIONS:
            raise ValidationError(f"invalid direction: {payload['direction']!r}")
        if payload["vehicle_type"] not in VEHICLE_TYPES:
            raise ValidationError(f"invalid vehicle_type: {payload['vehicle_type']!r}")
        if payload["event_type"] not in TELEMETRY_EVENTS:
            raise ValidationError(f"invalid event_type: {payload['event_type']!r}")
        try:
            sequence_no = int(payload["sequence_no"])
        except (TypeError, ValueError):
            raise ValidationError("sequence_no must be an integer")
        ts = payload["timestamp"]
        if isinstance(ts, str):
            ts = _parse_iso8601(ts)
        try:
            timestamp = float(ts)
        except (TypeError, ValueError):
            raise ValidationError("timestamp must be epoch seconds or ISO-8601")
        return cls(
            event_id=str(payload["event_id"]),
            junction_id=str(payload["junction_id"]),
            vehicle_id=str(payload["vehicle_id"]),
            vehicle_type=payload["vehicle_type"],
            direction=payload["direction"],
            event_type=payload["event_type"],
            sequence_no=sequence_no,
            timestamp=timestamp,
        )


def _parse_iso8601(text: str) -> float:
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError(f"unparseable timestamp: {text!r}")
    if dt.tzinfo is None:
        from datetime import timezone

        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class AuditEntry:
    timestamp: float
    junction_id: str
    event_type: str
    direction: str | None = None
    mode: str | None = None
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "junction_id": self.junction_id,
            "event_type": self.event_type,
            "direction": self.direction,
            "mode": self.mode,
            "details": self.details,
        }
