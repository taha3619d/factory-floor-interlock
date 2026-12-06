"""Domain engine: the factory-junction interlock state machine.

Pure Python, framework-agnostic. No Flask, no sqlite3, no threads, no
sleep(): every public method takes an explicit `now` (epoch seconds) so the
engine is fully deterministic under a fake clock in unit tests. The runtime
layer drives it with a background tick; HTTP handlers only submit intents.

HARD SAFETY INVARIANTS (enforced here, not in the transport layer):
  1. No conflicting greens — NS and EW are never GREEN at the same time.
     Desired signals are *derived* from (phase, green_axis) by
     `_compute_desired()`, which makes a conflicting-green snapshot
     unrepresentable, and `_assert_safe()` double-checks every snapshot
     before it is transmitted to the controller.
  2. Mandatory clearance — GREEN -> YELLOW (yellow_seconds) -> ALL_RED
     (all_red_seconds) -> GREEN. `start_transition()` is the only way green
     changes axis, and it always passes through both clearance phases.
  3. No direct state writes — clients send intents only
     (MANUAL_GREEN_REQUEST / RETURN_TO_AUTOMATIC / telemetry events).
     Unknown command types are rejected; there is no "set signal" API.
  4. Desired vs actual are tracked separately. Actual changes only when the
     controller ACKs. Divergence / NACK / timeout -> DEGRADED, then
     FAIL_SAFE, with desired forced to ALL_RED until the link recovers.
"""
from __future__ import annotations

from app.config import EngineConfig
from app.controller.adapter import (
    RESULT_ACK,
    RESULT_NACK,
    RESULT_SILENCE,
    ControllerAdapter,
)
from app.domain.models import (
    AXES,
    AXIS_DIRECTIONS,
    CMD_MANUAL_GREEN,
    CMD_RETURN_AUTO,
    DIRECTION_AXIS,
    DIRECTIONS,
    EMERGENCY,
    EVENT_ARRIVED,
    GREEN,
    MODE_AUTOMATIC,
    MODE_DEGRADED,
    MODE_FAIL_SAFE,
    MODE_MANUAL,
    PHASE_ALL_RED,
    PHASE_GREEN,
    PHASE_YELLOW,
    PRIORITY_WEIGHT,
    RED,
    YELLOW,
    AuditEntry,
    ConflictError,
    TelemetryEvent,
    ValidationError,
    Vehicle,
    other_axis,
)


def _all_red() -> dict:
    return {d: RED for d in DIRECTIONS}


class JunctionEngine:
    def __init__(
        self,
        junction_id: str,
        config: EngineConfig | None = None,
        controller: ControllerAdapter | None = None,
        audit_sink=None,
    ) -> None:
        self.junction_id = junction_id
        self.config = config or EngineConfig()
        self.controller = controller or ControllerAdapter()
        self._audit_sink = audit_sink
        self.audit_log: list[dict] = []

        # Signal state ---------------------------------------------------
        self.phase: str = PHASE_GREEN
        self.green_axis: str = "NS"          # axis currently holding green
        self.target_axis: str = "NS"         # axis that gets green next
        self.phase_deadline: float = 0.0
        self.green_since: float = 0.0
        # Mode must exist before _compute_desired() reads it.
        self.mode: str = MODE_AUTOMATIC
        self.desired: dict = self._compute_desired()
        self.actual: dict = dict(self.desired)
        self._sent_desired: dict = dict(self.desired)
        self.pending_command: dict | None = None  # {desired, issued_at, ack_at}

        # Mode ------------------------------------------------------------
        # (self.mode itself is initialised above, before _compute_desired())
        self._pre_degraded_mode: str = MODE_AUTOMATIC
        self.manual_axis: str | None = None
        self.manual_deadline: float | None = None
        self.retry_count: int = 0
        self._next_retry_at: float = 0.0

        # Traffic ---------------------------------------------------------
        self.vehicles: dict[str, Vehicle] = {}
        self._processed_event_ids: set[str] = set()
        self._last_seq: dict[str, int] = {}
        self._clear_tombstones: dict[str, int] = {}  # vehicle_id -> clear seq

    # ------------------------------------------------------------------
    # Audit
    # ------------------------------------------------------------------
    def _audit(self, event_type: str, now: float, direction=None, details=None) -> None:
        entry = AuditEntry(
            timestamp=now,
            junction_id=self.junction_id,
            event_type=event_type,
            direction=direction,
            mode=self.mode,
            details=details or {},
        ).to_dict()
        self.audit_log.append(entry)
        if self._audit_sink is not None:
            self._audit_sink(entry)

    # ------------------------------------------------------------------
    # Desired signals & invariant enforcement
    # ------------------------------------------------------------------
    def _compute_desired(self) -> dict:
        """Desired signals are a pure function of (phase, green_axis, mode).

        Because both directions of an axis are always set together and only
        one axis can be non-red at a time, conflicting greens cannot be
        represented. DEGRADED / FAIL_SAFE force ALL_RED.
        """
        if self.mode in (MODE_DEGRADED, MODE_FAIL_SAFE):
            return _all_red()
        signals = _all_red()
        if self.phase == PHASE_GREEN:
            for d in AXIS_DIRECTIONS[self.green_axis]:
                signals[d] = GREEN
        elif self.phase == PHASE_YELLOW:
            for d in AXIS_DIRECTIONS[self.green_axis]:
                signals[d] = YELLOW
        # PHASE_ALL_RED -> everything stays RED
        return signals

    @staticmethod
    def _assert_safe(signals: dict) -> None:
        ns_green = any(signals[d] == GREEN for d in AXIS_DIRECTIONS["NS"])
        ew_green = any(signals[d] == GREEN for d in AXIS_DIRECTIONS["EW"])
        if ns_green and ew_green:
            raise AssertionError("SAFETY VIOLATION: conflicting greens NS+EW")
        ns_yellow = any(signals[d] == YELLOW for d in AXIS_DIRECTIONS["NS"])
        ew_yellow = any(signals[d] == YELLOW for d in AXIS_DIRECTIONS["EW"])
        if (ns_yellow and ew_green) or (ew_yellow and ns_green):
            raise AssertionError("SAFETY VIOLATION: yellow facing green")

    def _refresh_desired(self, now: float, reason: str) -> None:
        """Recompute desired; transmit to the controller if it changed."""
        new_desired = self._compute_desired()
        self._assert_safe(new_desired)
        self.desired = new_desired
        if new_desired != self._sent_desired:
            self._sent_desired = dict(new_desired)
            self._issue_command(now, reason)

    # ------------------------------------------------------------------
    # Controller link
    # ------------------------------------------------------------------
    def _issue_command(self, now: float, reason: str) -> None:
        outcome, ack_at = self.controller.transmit(dict(self.desired), now)
        if outcome == RESULT_NACK:
            self.pending_command = None
            self._audit("CONTROLLER_NACK", now, details={"reason": reason})
            self._register_controller_failure(now, "NACK")
            return
        if outcome == RESULT_SILENCE:
            self.pending_command = {
                "desired": dict(self.desired),
                "issued_at": now,
                "ack_at": None,
            }
            return
        # RESULT_ACK
        if ack_at is not None and ack_at <= now:
            self._apply_ack(now)
        else:
            self.pending_command = {
                "desired": dict(self.desired),
                "issued_at": now,
                "ack_at": ack_at,
            }

    def _apply_ack(self, now: float) -> None:
        was_degraded = self.mode in (MODE_DEGRADED, MODE_FAIL_SAFE)
        self.actual = dict(self.desired)
        self.pending_command = None
        self._audit("CONTROLLER_ACK", now)
        if was_degraded:
            self.retry_count = 0
            self.mode = (
                self._pre_degraded_mode
                if self._pre_degraded_mode in (MODE_AUTOMATIC, MODE_MANUAL)
                else MODE_AUTOMATIC
            )
            self._audit("CONTROLLER_RECOVERED", now, details={"mode": self.mode})
            # Re-issue whatever the (recovered) state machine wants now.
            self._sent_desired = dict(self.actual)
            self._refresh_desired(now, "RECOVERY")

    def _register_controller_failure(self, now: float, reason: str) -> None:
        self.pending_command = None
        if self.mode not in (MODE_DEGRADED, MODE_FAIL_SAFE):
            self._pre_degraded_mode = self.mode
            self.mode = MODE_DEGRADED
            self.retry_count = 1
            self._audit(
                "DEGRADED_ENTERED", now, details={"reason": reason}
            )
        else:
            self.retry_count += 1
        self._next_retry_at = now + self.config.controller_timeout_seconds
        if (
            self.retry_count >= self.config.controller_max_retries
            and self.mode != MODE_FAIL_SAFE
        ):
            self.mode = MODE_FAIL_SAFE
            self._audit("FAIL_SAFE_ENTERED", now, details={"reason": reason})
        # Desired is now forced ALL_RED by _compute_desired().
        self.desired = self._compute_desired()
        self._sent_desired = dict(self.desired)

    def _resolve_pending(self, now: float) -> None:
        pending = self.pending_command
        if pending is None:
            return
        timeout = self.config.controller_timeout_seconds
        ack_at = pending["ack_at"]
        if ack_at is not None and ack_at <= pending["issued_at"] + timeout:
            if now >= ack_at:
                self._apply_ack(now)
            return
        # No ACK will land inside the timeout window.
        if now > pending["issued_at"] + timeout:
            self._audit(
                "CONTROLLER_TIMEOUT",
                now,
                details={"waited_seconds": round(now - pending["issued_at"], 3)},
            )
            self._register_controller_failure(now, "TIMEOUT")

    def _retry_degraded(self, now: float) -> None:
        if self.mode not in (MODE_DEGRADED, MODE_FAIL_SAFE):
            return
        if self.pending_command is not None or now < self._next_retry_at:
            return
        # Retry transmitting the fail-safe ALL_RED snapshot.
        self._sent_desired = {}
        self._issue_command(now, "DEGRADED_RETRY")

    def set_controller_behaviour(
        self, behaviour: str, delay_seconds: float, now: float
    ) -> dict:
        self.controller.set_behaviour(behaviour, delay_seconds)
        self._audit(
            "CONTROLLER_BEHAVIOR_SET",
            now,
            details={"behaviour": behaviour, "delay_seconds": delay_seconds},
        )
        if behaviour in ("ACK", "DELAYED") and self.mode in (
            MODE_DEGRADED,
            MODE_FAIL_SAFE,
        ):
            # Give recovery a chance immediately instead of at the next tick.
            self._next_retry_at = now
            self._retry_degraded(now)
        return self.snapshot(now)

    @property
    def controller_status(self) -> str:
        if self.controller.behaviour == "OFFLINE":
            return "OFFLINE"
        if self.mode in (MODE_DEGRADED, MODE_FAIL_SAFE):
            return "UNRESPONSIVE"
        return self.controller.status

    @property
    def diverged(self) -> bool:
        return self.actual != self.desired

    # ------------------------------------------------------------------
    # Queues & scheduling
    # ------------------------------------------------------------------
    def queue_count(self, direction: str) -> int:
        return sum(1 for v in self.vehicles.values() if v.direction == direction)

    def axis_vehicles(self, axis: str) -> list[Vehicle]:
        dirs = AXIS_DIRECTIONS[axis]
        return [v for v in self.vehicles.values() if v.direction in dirs]

    def longest_wait(self, axis: str, now: float) -> float:
        vehicles = self.axis_vehicles(axis)
        if not vehicles:
            return 0.0
        return max(0.0, now - min(v.arrived_at for v in vehicles))

    def score_axis(self, axis: str, now: float) -> float:
        """Deterministic axis score (see README "Scheduling & State Machine").

            score(axis) = Wq * queue_size(axis)
                        + Wp * sum(priority_weight(v) for v in axis queue)
                        + Ww * longest_wait_seconds(axis)
                        + STARVATION_BOOST   if longest_wait >= threshold

        with Wq=10, Wp=2, Ww=0.5, STARVATION_BOOST=1000 by default.
        """
        cfg = self.config
        vehicles = self.axis_vehicles(axis)
        if not vehicles:
            return 0.0
        wait = self.longest_wait(axis, now)
        score = (
            cfg.score_queue_weight * len(vehicles)
            + cfg.score_priority_weight
            * sum(PRIORITY_WEIGHT[v.vehicle_type] for v in vehicles)
            + cfg.score_wait_weight * wait
        )
        if wait >= cfg.starvation_threshold_seconds:
            score += cfg.starvation_boost
        return score

    def _emergency_axis(self) -> str | None:
        for v in self.vehicles.values():
            if v.vehicle_type == EMERGENCY:
                return DIRECTION_AXIS[v.direction]
        return None

    # ------------------------------------------------------------------
    # Transitions — the ONLY way green changes axis
    # ------------------------------------------------------------------
    def start_transition(self, target_axis: str, now: float, reason: str) -> bool:
        if self.phase != PHASE_GREEN or target_axis == self.green_axis:
            return False
        if self.mode in (MODE_DEGRADED, MODE_FAIL_SAFE):
            return False
        self.phase = PHASE_YELLOW
        self.target_axis = target_axis
        self.phase_deadline = now + self.config.yellow_seconds
        self._audit(
            "PHASE_CHANGE",
            now,
            details={
                "from_phase": PHASE_GREEN,
                "to_phase": PHASE_YELLOW,
                "from_axis": self.green_axis,
                "to_axis": target_axis,
                "reason": reason,
            },
        )
        self._refresh_desired(now, reason)
        return True

    def _advance_phase(self, now: float) -> None:
        for _ in range(4):  # guard against cascading zero-length phases
            if self.phase == PHASE_YELLOW and now >= self.phase_deadline:
                self.phase = PHASE_ALL_RED
                self.phase_deadline = now + self.config.all_red_seconds
                self._audit(
                    "PHASE_CHANGE",
                    now,
                    details={"from_phase": PHASE_YELLOW, "to_phase": PHASE_ALL_RED},
                )
                self._refresh_desired(now, "CLEARANCE")
            elif self.phase == PHASE_ALL_RED and now >= self.phase_deadline:
                self.green_axis = self.target_axis
                self.phase = PHASE_GREEN
                self.green_since = now
                self._audit(
                    "GREEN_GRANTED",
                    now,
                    details={"axis": self.green_axis},
                )
                self._refresh_desired(now, "GREEN_GRANTED")
            else:
                break

    # ------------------------------------------------------------------
    # Scheduler / mode logic (runs on tick)
    # ------------------------------------------------------------------
    def _decide(self, now: float) -> None:
        if self.mode in (MODE_DEGRADED, MODE_FAIL_SAFE):
            return

        emergency_axis = self._emergency_axis()

        # Emergency retargeting while a clearance is already in progress:
        # we are heading to all-red anyway, so grant green to the emergency
        # axis next. Still no shortcut around YELLOW/ALL_RED.
        if self.phase in (PHASE_YELLOW, PHASE_ALL_RED):
            if emergency_axis is not None and emergency_axis != self.target_axis:
                self.target_axis = emergency_axis
                self._audit(
                    "EMERGENCY_PREEMPTION",
                    now,
                    details={"axis": emergency_axis, "action": "retarget"},
                )
            return
        if self.phase != PHASE_GREEN:
            return

        # Emergency preemption beats everything, including manual override
        # and the minimum-green rule (clearance phases still apply).
        if emergency_axis is not None and emergency_axis != self.green_axis:
            if self.mode == MODE_MANUAL:
                self.mode = MODE_AUTOMATIC
                self.manual_axis = None
                self.manual_deadline = None
                self._audit(
                    "MANUAL_OVERRIDDEN_BY_EMERGENCY", now,
                    details={"axis": emergency_axis},
                )
            self._audit(
                "EMERGENCY_PREEMPTION", now, details={"axis": emergency_axis}
            )
            self.start_transition(emergency_axis, now, "EMERGENCY_PREEMPTION")
            return

        if self.mode == MODE_MANUAL:
            if self.manual_axis and self.manual_axis != self.green_axis:
                self.start_transition(self.manual_axis, now, "MANUAL_REQUEST")
            return

        # AUTOMATIC scheduling.
        current = self.green_axis
        challenger = other_axis(current)
        if not self.axis_vehicles(challenger):
            return
        elapsed = now - self.green_since
        cfg = self.config
        if elapsed < cfg.min_green_seconds:
            return
        current_score = self.score_axis(current, now)
        challenger_score = self.score_axis(challenger, now)
        starving = self.longest_wait(challenger, now) >= cfg.starvation_threshold_seconds
        if (
            not self.axis_vehicles(current)
            or elapsed >= cfg.max_green_seconds
            or starving
            or challenger_score > current_score + cfg.switch_margin
        ):
            self._audit(
                "SCHEDULER_DECISION",
                now,
                details={
                    "from_axis": current,
                    "to_axis": challenger,
                    "current_score": round(current_score, 2),
                    "challenger_score": round(challenger_score, 2),
                    "starving": starving,
                },
            )
            self.start_transition(challenger, now, "SCHEDULER")

    def _check_manual_expiry(self, now: float) -> None:
        if (
            self.mode == MODE_MANUAL
            and self.manual_deadline is not None
            and now >= self.manual_deadline
        ):
            self.mode = MODE_AUTOMATIC
            self.manual_axis = None
            self.manual_deadline = None
            self._audit("MANUAL_EXPIRED", now)

    def tick(self, now: float) -> None:
        """Advance timers. Called by the runtime worker; never sleeps."""
        self._resolve_pending(now)
        self._retry_degraded(now)
        self._resolve_pending(now)  # a retry may have produced a pending ACK
        self._check_manual_expiry(now)
        self._advance_phase(now)
        self._decide(now)

    # ------------------------------------------------------------------
    # Telemetry events
    # ------------------------------------------------------------------
    def handle_event(self, event: TelemetryEvent, now: float) -> dict:
        if event.junction_id != self.junction_id:
            raise ValidationError(
                f"event junction_id {event.junction_id!r} does not match "
                f"junction {self.junction_id!r}"
            )
        # Idempotency: the same event_id is never applied twice.
        if event.event_id in self._processed_event_ids:
            self._audit(
                "EVENT_DUPLICATE", now, direction=event.direction,
                details={"event_id": event.event_id},
            )
            return {"status": "duplicate", "event_id": event.event_id}
        self._processed_event_ids.add(event.event_id)

        vehicle_id = event.vehicle_id
        last_seq = self._last_seq.get(vehicle_id)
        if last_seq is not None and event.sequence_no <= last_seq:
            # Out-of-order / replayed step for this vehicle: ignore safely.
            self._audit(
                "EVENT_STALE", now, direction=event.direction,
                details={
                    "event_id": event.event_id,
                    "vehicle_id": vehicle_id,
                    "sequence_no": event.sequence_no,
                    "last_sequence_no": last_seq,
                },
            )
            return {"status": "stale_ignored", "event_id": event.event_id}
        self._last_seq[vehicle_id] = event.sequence_no

        if event.event_type == EVENT_ARRIVED:
            result = self._apply_arrival(event)
        else:
            result = self._apply_clear(event)
        self._audit(
            event.event_type,
            now,
            direction=event.direction,
            details={
                "event_id": event.event_id,
                "vehicle_id": vehicle_id,
                "vehicle_type": event.vehicle_type,
                "result": result,
                "queue_count": self.queue_count(event.direction),
            },
        )
        # React immediately (e.g. emergency preemption) instead of waiting
        # for the next tick.
        self.tick(now)
        return {"status": result, "event_id": event.event_id}

    def _apply_arrival(self, event: TelemetryEvent) -> str:
        vehicle_id = event.vehicle_id
        tombstone_seq = self._clear_tombstones.get(vehicle_id)
        if tombstone_seq is not None and event.sequence_no <= tombstone_seq:
            # The matching VEHICLE_CLEARED was processed first (out-of-order
            # delivery): this vehicle has already left; do not resurrect it.
            return "ignored_already_cleared"
        if vehicle_id in self.vehicles:
            return "already_present"  # never double-count a vehicle
        self.vehicles[vehicle_id] = Vehicle(
            vehicle_id=vehicle_id,
            vehicle_type=event.vehicle_type,
            direction=event.direction,
            arrived_at=event.timestamp,
            sequence_no=event.sequence_no,
        )
        return "accepted"

    def _apply_clear(self, event: TelemetryEvent) -> str:
        vehicle_id = event.vehicle_id
        if vehicle_id in self.vehicles:
            del self.vehicles[vehicle_id]
            return "accepted"
        # Unknown vehicle: queue counts are floored at 0 (never negative).
        # Remember the clear so a late, lower-sequence ARRIVED is ignored.
        self._clear_tombstones[vehicle_id] = event.sequence_no
        return "ignored_unknown_vehicle"

    # ------------------------------------------------------------------
    # Commands (intents only — never raw signal states)
    # ------------------------------------------------------------------
    def handle_command(self, payload: dict, now: float) -> dict:
        if not isinstance(payload, dict) or not payload.get("type"):
            raise ValidationError("command payload must include a 'type'")
        cmd_type = payload["type"]

        if cmd_type == CMD_MANUAL_GREEN:
            return self._manual_green(payload, now)
        if cmd_type == CMD_RETURN_AUTO:
            if self.mode == MODE_MANUAL:
                self.mode = MODE_AUTOMATIC
                self.manual_axis = None
                self.manual_deadline = None
                self._audit("RETURN_TO_AUTOMATIC", now)
                self.tick(now)
            return {"status": "ok", "mode": self.mode}
        # Anything else — including attempts to write raw signal states such
        # as {"type": "SET_SIGNAL", ...} — is rejected by design.
        raise ValidationError(f"unknown command type: {cmd_type!r}")

    def _manual_green(self, payload: dict, now: float) -> dict:
        direction = payload.get("direction")
        if direction not in DIRECTION_AXIS:
            raise ValidationError(
                "MANUAL_GREEN_REQUEST requires a valid 'direction'"
            )
        if self.mode in (MODE_DEGRADED, MODE_FAIL_SAFE):
            raise ConflictError(
                f"junction is {self.mode}; manual requests are refused "
                "until the controller link recovers"
            )
        axis = DIRECTION_AXIS[direction]
        emergency_axis = self._emergency_axis()
        if emergency_axis is not None and emergency_axis != axis:
            raise ConflictError(
                "an EMERGENCY vehicle is waiting on the other axis; "
                "emergency priority beats manual override"
            )
        if self.mode == MODE_MANUAL and self.manual_axis != axis:
            raise ConflictError(
                "a conflicting manual override is already active "
                f"(axis {self.manual_axis}); RETURN_TO_AUTOMATIC first"
            )
        self.mode = MODE_MANUAL
        self.manual_axis = axis
        self.manual_deadline = now + self.config.manual_timeout_seconds
        self._audit(
            "MANUAL_REQUEST", now, direction=direction,
            details={"axis": axis, "expires_at": self.manual_deadline},
        )
        self.tick(now)
        return {
            "status": "ok",
            "mode": self.mode,
            "manual_axis": axis,
            "expires_at": self.manual_deadline,
        }

    # ------------------------------------------------------------------
    # Snapshot / persistence
    # ------------------------------------------------------------------
    def snapshot(self, now: float) -> dict:
        queues = {d: self.queue_count(d) for d in DIRECTION_AXIS}
        detail = {}
        for d in DIRECTION_AXIS:
            detail[d] = [
                {
                    "vehicle_id": v.vehicle_id,
                    "vehicle_type": v.vehicle_type,
                    "wait_seconds": round(max(0.0, now - v.arrived_at), 1),
                }
                for v in sorted(
                    (v for v in self.vehicles.values() if v.direction == d),
                    key=lambda v: v.arrived_at,
                )
            ]
        return {
            "junction_id": self.junction_id,
            "mode": self.mode,
            "phase": self.phase,
            "green_axis": self.green_axis,
            "target_axis": self.target_axis,
            "desired_signals": dict(self.desired),
            "actual_signals": dict(self.actual),
            "diverged": self.diverged,
            "queues": queues,
            "queue_detail": detail,
            "vehicles_waiting": sum(queues.values()),
            "axis_scores": {axis: round(self.score_axis(axis, now), 2) for axis in AXES},
            "controller_status": self.controller_status,
            "controller_behaviour": self.controller.behaviour,
            "pending_controller_command": self.pending_command is not None,
            "manual": {
                "active": self.mode == MODE_MANUAL,
                "axis": self.manual_axis,
                "expires_in_seconds": (
                    round(self.manual_deadline - now, 1)
                    if self.mode == MODE_MANUAL and self.manual_deadline
                    else None
                ),
            },
        }

    def to_dict(self) -> dict:
        return {
            "junction_id": self.junction_id,
            "phase": self.phase,
            "green_axis": self.green_axis,
            "target_axis": self.target_axis,
            "phase_deadline": self.phase_deadline,
            "green_since": self.green_since,
            "desired": dict(self.desired),
            "actual": dict(self.actual),
            "sent_desired": dict(self._sent_desired),
            "pending_command": self.pending_command,
            "mode": self.mode,
            "pre_degraded_mode": self._pre_degraded_mode,
            "manual_axis": self.manual_axis,
            "manual_deadline": self.manual_deadline,
            "retry_count": self.retry_count,
            "next_retry_at": self._next_retry_at,
            "vehicles": [v.to_dict() for v in self.vehicles.values()],
            "processed_event_ids": sorted(self._processed_event_ids),
            "last_seq": dict(self._last_seq),
            "clear_tombstones": dict(self._clear_tombstones),
            "controller": self.controller.to_dict(),
        }

    def _load(self, data: dict) -> None:
        self.phase = data["phase"]
        self.green_axis = data["green_axis"]
        self.target_axis = data["target_axis"]
        self.phase_deadline = float(data["phase_deadline"])
        self.green_since = float(data["green_since"])
        self.desired = dict(data["desired"])
        self.actual = dict(data["actual"])
        self._sent_desired = dict(data.get("sent_desired", data["desired"]))
        self.pending_command = data.get("pending_command")
        self.mode = data["mode"]
        self._pre_degraded_mode = data.get("pre_degraded_mode", MODE_AUTOMATIC)
        self.manual_axis = data.get("manual_axis")
        self.manual_deadline = data.get("manual_deadline")
        self.retry_count = int(data.get("retry_count", 0))
        self._next_retry_at = float(data.get("next_retry_at", 0.0))
        self.vehicles = {
            v["vehicle_id"]: Vehicle.from_dict(v) for v in data.get("vehicles", [])
        }
        self._processed_event_ids = set(data.get("processed_event_ids", []))
        self._last_seq = {
            k: int(v) for k, v in data.get("last_seq", {}).items()
        }
        self._clear_tombstones = {
            k: int(v) for k, v in data.get("clear_tombstones", {}).items()
        }
        self.controller = ControllerAdapter.from_dict(data.get("controller", {}))

    @classmethod
    def restore(
        cls,
        data: dict,
        config: EngineConfig,
        audit_sink,
        now: float,
    ) -> "JunctionEngine":
        """Rebuild an engine from persisted state, applying the crash
        recovery protocol:

        * killed mid-transition (YELLOW / ALL_RED) or with an un-ACKed
          controller command -> recover to ALL_RED for one clearance
          interval, then grant green to the scheduled target axis;
        * actual signals are forced to ALL_RED (physical controllers fall
          back to all-red on power cycle — the safe assumption);
        * an expired manual override is dropped back to AUTOMATIC;
        * a RECOVERY audit entry is written whenever recovery acted.
        """
        engine = cls(data["junction_id"], config=config, audit_sink=audit_sink)
        engine._load(data)
        recovered = False
        reasons = []
        if data["phase"] in (PHASE_YELLOW, PHASE_ALL_RED):
            recovered = True
            reasons.append(f"killed mid-transition (phase={data['phase']})")
        if data.get("pending_command"):
            recovered = True
            reasons.append("unacknowledged controller command at kill time")
        if recovered:
            engine.phase = PHASE_ALL_RED
            engine.phase_deadline = now + config.all_red_seconds
            engine.pending_command = None
            engine.actual = _all_red()
            engine.desired = _all_red()
            engine._sent_desired = _all_red()
            if engine.mode in (MODE_DEGRADED, MODE_FAIL_SAFE):
                engine.mode = MODE_DEGRADED
                engine._next_retry_at = now
            engine._audit(
                "RECOVERY", now,
                details={"reasons": reasons, "action": "ALL_RED clearance, then resume"},
            )
        if (
            engine.mode == MODE_MANUAL
            and engine.manual_deadline is not None
            and now >= engine.manual_deadline
        ):
            engine.mode = MODE_AUTOMATIC
            engine.manual_axis = None
            engine.manual_deadline = None
            engine._audit("MANUAL_EXPIRED", now, details={"during": "recovery"})
        engine.green_since = now  # restart the green timer conservatively
        return engine
