"""Domain-engine tests: safety invariants, telemetry rules, scheduling,
arbitration, controller failure handling and crash recovery.

Everything runs on a fake clock: engine methods take `now` explicitly, so
a 5-second yellow phase is crossed by passing a bigger number — the suite
is fast and fully deterministic.
"""
from __future__ import annotations

import random

import pytest

from app.domain.engine import JunctionEngine
from app.domain.models import (
    ConflictError,
    TelemetryEvent,
    ValidationError,
)
from tests.conftest import make_engine

T0 = 1_000.0  # arbitrary epoch base for the fake clock


def ev(event_id, vehicle_id, vtype, direction, etype, seq, ts, junction="A"):
    return TelemetryEvent(
        event_id=event_id,
        junction_id=junction,
        vehicle_id=vehicle_id,
        vehicle_type=vtype,
        direction=direction,
        event_type=etype,
        sequence_no=seq,
        timestamp=ts,
    )


def arrive(engine, vid, vtype, direction, seq=1, now=T0, eid=None):
    return engine.handle_event(
        ev(eid or f"e-{vid}-{seq}", vid, vtype, direction,
           "VEHICLE_ARRIVED", seq, now),
        now,
    )


def clear(engine, vid, vtype, direction, seq=2, now=T0, eid=None):
    return engine.handle_event(
        ev(eid or f"c-{vid}-{seq}", vid, vtype, direction,
           "VEHICLE_CLEARED", seq, now),
        now,
    )


def conflicting(desired: dict) -> bool:
    ns = desired["NORTH"] == "GREEN" or desired["SOUTH"] == "GREEN"
    ew = desired["EAST"] == "GREEN" or desired["WEST"] == "GREEN"
    return ns and ew


# ----------------------------------------------------------------------
# Invariant 1: no conflicting greens — ever
# ----------------------------------------------------------------------
def test_initial_state_is_safe_and_ns_green(engine):
    snap = engine.snapshot(T0)
    assert snap["desired_signals"]["NORTH"] == "GREEN"
    assert not conflicting(snap["desired_signals"])
    assert snap["actual_signals"] == snap["desired_signals"]


def test_conflicting_greens_impossible_under_random_load():
    rng = random.Random(42)
    engine = make_engine()
    now = T0
    counter = 0
    for step in range(300):
        counter += 1
        now += rng.choice([0.0, 0.5, 1.0, 3.0, 7.0])
        action = rng.random()
        vid = f"V{rng.randint(1, 12)}"
        direction = rng.choice(["NORTH", "SOUTH", "EAST", "WEST"])
        vtype = rng.choice(
            ["EMERGENCY", "TRUCK", "FORKLIFT", "EMPLOYEE_VEHICLE"]
        )
        if action < 0.55:
            arrive(engine, vid, vtype, direction, seq=counter, now=now,
                   eid=f"e{step}")
        elif action < 0.8:
            clear(engine, vid, vtype, direction, seq=counter, now=now,
                  eid=f"e{step}")
        elif action < 0.9:
            try:
                engine.handle_command(
                    {"type": "MANUAL_GREEN_REQUEST", "direction": direction},
                    now,
                )
            except ConflictError:
                pass
        else:
            engine.tick(now)
        snap = engine.snapshot(now)
        assert not conflicting(snap["desired_signals"]), f"step {step}"
        assert not conflicting(snap["actual_signals"]), f"step {step}"


# ----------------------------------------------------------------------
# Invariant 2: clearance sequence GREEN -> YELLOW -> ALL_RED -> GREEN
# ----------------------------------------------------------------------
def test_clearance_sequence_order(engine):
    # EW demand while NS is green and min-green has elapsed.
    arrive(engine, "T1", "TRUCK", "EAST", now=T0)
    engine.tick(T0 + 9)  # min_green = 8s
    snap = engine.snapshot(T0 + 9)
    assert snap["phase"] == "YELLOW"
    assert snap["desired_signals"]["NORTH"] == "YELLOW"
    assert snap["desired_signals"]["EAST"] == "RED"

    engine.tick(T0 + 9 + 5)  # yellow_seconds elapsed
    snap = engine.snapshot(T0 + 14)
    assert snap["phase"] == "ALL_RED"
    assert all(v == "RED" for v in snap["desired_signals"].values())
    # Green has NOT switched axes yet — no direct GREEN->GREEN.
    assert snap["green_axis"] == "NS"

    engine.tick(T0 + 14 + 2)  # all_red_seconds elapsed
    snap = engine.snapshot(T0 + 16)
    assert snap["phase"] == "GREEN"
    assert snap["green_axis"] == "EW"
    assert snap["desired_signals"]["EAST"] == "GREEN"
    assert snap["desired_signals"]["NORTH"] == "RED"


# ----------------------------------------------------------------------
# Telemetry: idempotency, ordering, queue floor
# ----------------------------------------------------------------------
def test_duplicate_event_id_is_idempotent(engine):
    event = ev("dup-1", "T1", "TRUCK", "EAST", "VEHICLE_ARRIVED", 1, T0)
    first = engine.handle_event(event, T0)
    second = engine.handle_event(event, T0)
    assert first["status"] == "accepted"
    assert second["status"] == "duplicate"
    assert engine.queue_count("EAST") == 1


def test_out_of_order_clear_before_arrival_uses_tombstone(engine):
    # CLEARED (seq 2) is delivered before ARRIVED (seq 1).
    result = clear(engine, "T9", "TRUCK", "WEST", seq=2, now=T0)
    assert result["status"] == "accepted" or result["status"] == "ignored_unknown_vehicle"
    result = arrive(engine, "T9", "TRUCK", "WEST", seq=1, now=T0 + 1)
    assert result["status"] in ("ignored_already_cleared", "stale_ignored")
    assert engine.queue_count("WEST") == 0


def test_stale_sequence_is_ignored(engine):
    arrive(engine, "T2", "FORKLIFT", "NORTH", seq=5, now=T0)
    result = arrive(engine, "T2", "FORKLIFT", "NORTH", seq=3, now=T0 + 1,
                    eid="e-old")
    assert result["status"] == "stale_ignored"
    assert engine.queue_count("NORTH") == 1


def test_queue_never_goes_below_zero(engine):
    clear(engine, "GHOST", "TRUCK", "SOUTH", seq=1, now=T0)
    clear(engine, "GHOST", "TRUCK", "SOUTH", seq=2, now=T0)
    assert engine.queue_count("SOUTH") == 0
    snap = engine.snapshot(T0)
    assert all(c >= 0 for c in snap["queues"].values())


def test_malformed_payload_rejected():
    with pytest.raises(ValidationError):
        TelemetryEvent.from_payload({"event_id": "x"})  # missing fields
    with pytest.raises(ValidationError):
        TelemetryEvent.from_payload(
            {
                "event_id": "x", "junction_id": "A", "vehicle_id": "V",
                "vehicle_type": "TRUCK", "direction": "UP",
                "event_type": "VEHICLE_ARRIVED", "sequence_no": 1,
                "timestamp": 1.0,
            }
        )


# ----------------------------------------------------------------------
# Scheduling & starvation protection
# ----------------------------------------------------------------------
def test_starvation_boost_forces_rotation():
    engine = make_engine(starvation_threshold_seconds=45.0,
                         min_green_seconds=8.0)
    # One employee vehicle keeps NS "busy" the whole time.
    arrive(engine, "E1", "EMPLOYEE_VEHICLE", "NORTH", now=T0)
    # One employee vehicle waits on EW from the start.
    arrive(engine, "E2", "EMPLOYEE_VEHICLE", "EAST", now=T0)
    engine.tick(T0 + 20)
    assert engine.green_axis == "NS"  # EW score alone is not enough yet
    engine.tick(T0 + 50)  # EW wait = 50s > 45s threshold -> +1000 boost
    assert engine.phase == "YELLOW"
    assert engine.target_axis == "EW"
    assert engine.score_axis("EW", T0 + 50) >= 1000.0


def test_scheduler_switches_to_busier_axis(engine):
    arrive(engine, "T1", "TRUCK", "EAST", now=T0)
    arrive(engine, "T2", "TRUCK", "WEST", now=T0)
    engine.tick(T0 + 9)  # after min green
    assert engine.phase == "YELLOW"
    assert engine.target_axis == "EW"


# ----------------------------------------------------------------------
# Emergency preemption
# ----------------------------------------------------------------------
def test_emergency_preempts_immediately_but_keeps_clearance(engine):
    arrive(engine, "AMB-1", "EMERGENCY", "EAST", now=T0 + 1)  # < min green
    # Preemption starts at once despite min-green...
    assert engine.phase == "YELLOW"
    assert engine.target_axis == "EW"
    # ...but the clearance phases still run in full.
    engine.tick(T0 + 1 + 5)
    assert engine.phase == "ALL_RED"
    engine.tick(T0 + 1 + 5 + 2)
    snap = engine.snapshot(T0 + 8)
    assert snap["green_axis"] == "EW"
    assert snap["desired_signals"]["EAST"] == "GREEN"


def test_emergency_cancels_manual_override(engine):
    engine.handle_command(
        {"type": "MANUAL_GREEN_REQUEST", "direction": "NORTH"}, T0
    )
    assert engine.mode == "MANUAL"
    arrive(engine, "AMB-2", "EMERGENCY", "WEST", now=T0 + 1)
    assert engine.mode == "AUTOMATIC"  # manual overridden by emergency
    assert engine.target_axis == "EW"


# ----------------------------------------------------------------------
# Manual override arbitration
# ----------------------------------------------------------------------
def test_conflicting_manual_requests_conflict_409(engine):
    engine.handle_command(
        {"type": "MANUAL_GREEN_REQUEST", "direction": "EAST"}, T0
    )
    with pytest.raises(ConflictError) as exc:
        engine.handle_command(
            {"type": "MANUAL_GREEN_REQUEST", "direction": "NORTH"}, T0 + 1
        )
    assert exc.value.http_status == 409


def test_manual_override_expires(engine):
    engine = make_engine(manual_timeout_seconds=120.0)
    engine.handle_command(
        {"type": "MANUAL_GREEN_REQUEST", "direction": "EAST"}, T0
    )
    assert engine.mode == "MANUAL"
    engine.tick(T0 + 121)
    assert engine.mode == "AUTOMATIC"


def test_manual_refused_while_emergency_waits_on_other_axis(engine):
    arrive(engine, "AMB-3", "EMERGENCY", "EAST", now=T0)
    with pytest.raises(ConflictError):
        engine.handle_command(
            {"type": "MANUAL_GREEN_REQUEST", "direction": "NORTH"}, T0
        )


def test_forged_raw_state_command_rejected(engine):
    with pytest.raises(ValidationError) as exc:
        engine.handle_command(
            {"type": "SET_SIGNAL", "direction": "EAST", "signal": "GREEN"},
            T0,
        )
    assert exc.value.http_status == 400


# ----------------------------------------------------------------------
# Controller failure: NACK / timeout -> DEGRADED -> FAIL_SAFE -> recovery
# ----------------------------------------------------------------------
def _force_transition(engine, now):
    arrive(engine, f"T-{now}", "TRUCK", "EAST", now=now, eid=f"force-{now}")
    engine.tick(now + 9)


def test_nack_enters_degraded_with_all_red_desired(engine):
    engine.set_controller_behaviour("NACK", 0.0, T0)
    _force_transition(engine, T0)
    snap = engine.snapshot(T0 + 9)
    assert snap["mode"] == "DEGRADED"
    assert all(v == "RED" for v in snap["desired_signals"].values())


def test_offline_timeout_enters_degraded_then_recovers(engine):
    engine.set_controller_behaviour("OFFLINE", 0.0, T0)
    _force_transition(engine, T0)  # command issued, silence...
    engine.tick(T0 + 9 + 3.1)      # ...past controller_timeout_seconds
    assert engine.mode in ("DEGRADED", "FAIL_SAFE")
    # Controller comes back: the all-red retry is ACKed and mode restores.
    engine.set_controller_behaviour("ACK", 0.0, T0 + 13)
    engine.tick(T0 + 13.5)
    assert engine.mode == "AUTOMATIC"


def test_delayed_ack_within_timeout_is_applied(engine):
    engine.set_controller_behaviour("DELAYED", 1.0, T0)
    _force_transition(engine, T0)
    engine.tick(T0 + 9 + 1.0)  # ACK lands at +1s, inside the 3s timeout
    snap = engine.snapshot(T0 + 10)
    assert snap["mode"] == "AUTOMATIC"
    assert snap["actual_signals"] == snap["desired_signals"]


# ----------------------------------------------------------------------
# Crash recovery
# ----------------------------------------------------------------------
def test_crash_recovery_mid_transition_goes_all_red_then_resumes():
    audit: list = []
    engine = make_engine(audit=audit)
    arrive(engine, "T1", "TRUCK", "EAST", now=T0)
    engine.tick(T0 + 9)  # enter YELLOW (mid-transition)
    assert engine.phase == "YELLOW"
    saved = engine.to_dict()

    revived = JunctionEngine.restore(
        saved, engine.config, audit.append, now=T0 + 10
    )
    snap = revived.snapshot(T0 + 10)
    assert snap["phase"] == "ALL_RED"
    assert all(v == "RED" for v in snap["actual_signals"].values())
    assert any(e["event_type"] == "RECOVERY" for e in audit)
    # The waiting truck survived the crash (state came from the snapshot).
    assert revived.queue_count("EAST") == 1
    # After one clearance interval, green goes to the scheduled target.
    revived.tick(T0 + 10 + 2)
    snap = revived.snapshot(T0 + 12)
    assert snap["green_axis"] == "EW"
    assert snap["desired_signals"]["EAST"] == "GREEN"


def test_crash_recovery_with_pending_ack():
    audit: list = []
    engine = make_engine(audit=audit)
    engine.set_controller_behaviour("DELAYED", 30.0, T0)  # ACK far away
    _force_transition(engine, T0)
    assert engine.pending_command is not None
    saved = engine.to_dict()

    revived = JunctionEngine.restore(
        saved, engine.config, audit.append, now=T0 + 11
    )
    snap = revived.snapshot(T0 + 11)
    assert snap["phase"] == "ALL_RED"
    assert all(v == "RED" for v in snap["actual_signals"].values())
    assert any(e["event_type"] == "RECOVERY" for e in audit)


def test_snapshot_roundtrip_preserves_queues_and_dedupe(engine):
    arrive(engine, "T1", "TRUCK", "EAST", now=T0)
    arrive(engine, "F1", "FORKLIFT", "NORTH", now=T0)
    saved = engine.to_dict()
    revived = JunctionEngine.restore(saved, engine.config, None, now=T0 + 1)
    assert revived.queue_count("EAST") == 1
    assert revived.queue_count("NORTH") == 1
    # Dedupe set survived: replaying the same event_id is a duplicate.
    result = revived.handle_event(
        ev("e-T1-1", "T1", "TRUCK", "EAST", "VEHICLE_ARRIVED", 1, T0), T0 + 2
    )
    assert result["status"] == "duplicate"
    assert revived.queue_count("EAST") == 1
