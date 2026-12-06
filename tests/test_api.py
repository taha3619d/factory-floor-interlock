"""API tests: Flask test client against a real manager/actor/store stack
with shortened timings, plus one live-server test for the SSE stream."""
from __future__ import annotations

import http.client
import json
import threading
import time

import pytest
from werkzeug.serving import make_server


def telemetry(**over):
    payload = {
        "event_id": "evt-1",
        "junction_id": "A",
        "vehicle_id": "TRUCK-1",
        "vehicle_type": "TRUCK",
        "direction": "EAST",
        "event_type": "VEHICLE_ARRIVED",
        "sequence_no": 1,
        "timestamp": time.time(),
    }
    payload.update(over)
    return payload


def wait_for(predicate, timeout=4.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def get_state(client, junction="A"):
    return client.get(f"/api/junctions/{junction}/state").get_json()


# ----------------------------------------------------------------------
# Telemetry validation & ingestion
# ----------------------------------------------------------------------
def test_malformed_telemetry_returns_400(client):
    resp = client.post("/api/telemetry/events", json={"event_id": "x"})
    assert resp.status_code == 400
    resp = client.post("/api/telemetry/events", data="not json",
                       content_type="application/json")
    assert resp.status_code == 400
    resp = client.post(
        "/api/telemetry/events",
        json=telemetry(direction="SIDEWAYS"),
    )
    assert resp.status_code == 400


def test_telemetry_for_unknown_junction_returns_404(client):
    resp = client.post(
        "/api/telemetry/events", json=telemetry(junction_id="ZZ")
    )
    assert resp.status_code == 404


def test_arrival_updates_state_and_schedules(client):
    resp = client.post("/api/telemetry/events", json=telemetry())
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "accepted"
    state = get_state(client)
    assert state["queues"]["EAST"] == 1
    assert state["vehicles_waiting"] == 1
    # Duplicate delivery is idempotent end-to-end.
    resp = client.post("/api/telemetry/events", json=telemetry())
    assert resp.get_json()["status"] == "duplicate"
    assert get_state(client)["queues"]["EAST"] == 1
    # With fast timings the scheduler rotates green to EW shortly after.
    assert wait_for(lambda: get_state(client)["green_axis"] == "EW")


# ----------------------------------------------------------------------
# Junction management
# ----------------------------------------------------------------------
def test_create_and_list_junctions(client):
    resp = client.post("/api/junctions", json={"junction_id": "B"})
    assert resp.status_code == 201
    assert resp.get_json()["junction_id"] == "B"
    resp = client.post("/api/junctions", json={"junction_id": "B"})
    assert resp.status_code == 409  # duplicate
    resp = client.post("/api/junctions", json={"junction_id": "bad id!"})
    assert resp.status_code == 400
    ids = [j["junction_id"] for j in client.get("/api/junctions").get_json()["junctions"]]
    assert ids == ["A", "B"]
    assert client.get("/api/junctions/NOPE/state").status_code == 404


# ----------------------------------------------------------------------
# Commands: intents only, arbitration conflicts
# ----------------------------------------------------------------------
def test_forged_raw_state_command_returns_400(client):
    resp = client.post(
        "/api/junctions/A/commands",
        json={"type": "SET_SIGNAL", "direction": "EAST", "signal": "GREEN"},
    )
    assert resp.status_code == 400


def test_manual_override_and_conflict_409(client):
    resp = client.post(
        "/api/junctions/A/commands",
        json={"type": "MANUAL_GREEN_REQUEST", "direction": "EAST"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["mode"] == "MANUAL"
    resp = client.post(
        "/api/junctions/A/commands",
        json={"type": "MANUAL_GREEN_REQUEST", "direction": "NORTH"},
    )
    assert resp.status_code == 409
    resp = client.post(
        "/api/junctions/A/commands", json={"type": "RETURN_TO_AUTOMATIC"}
    )
    assert resp.status_code == 200
    assert get_state(client)["mode"] == "AUTOMATIC"


# ----------------------------------------------------------------------
# Controller simulation + degraded mode over HTTP
# ----------------------------------------------------------------------
def test_controller_nack_drives_degraded(client):
    resp = client.post(
        "/api/controller/ack",
        json={"junction_id": "A", "response": "NACK"},
    )
    assert resp.status_code == 200
    client.post("/api/telemetry/events", json=telemetry())
    assert wait_for(lambda: get_state(client)["mode"] == "DEGRADED")
    state = get_state(client)
    assert all(v == "RED" for v in state["desired_signals"].values())
    # Recovery: ACK behaviour restores automatic operation.
    client.post(
        "/api/controller/ack", json={"junction_id": "A", "response": "ACK"}
    )
    assert wait_for(lambda: get_state(client)["mode"] == "AUTOMATIC")


def test_controller_ack_validates_response(client):
    resp = client.post(
        "/api/controller/ack",
        json={"junction_id": "A", "response": "MAYBE"},
    )
    assert resp.status_code == 400


# ----------------------------------------------------------------------
# Audit history + filters
# ----------------------------------------------------------------------
def test_history_records_events_and_filters(client):
    client.post("/api/telemetry/events", json=telemetry())
    client.post(
        "/api/junctions/A/commands", json={"type": "RETURN_TO_AUTOMATIC"}
    )
    data = client.get("/api/junctions/A/history").get_json()
    types = [e["event_type"] for e in data["entries"]]
    assert "VEHICLE_ARRIVED" in types
    filtered = client.get(
        "/api/junctions/A/history",
        query_string={"event_type": "VEHICLE_ARRIVED"},
    ).get_json()
    assert filtered["count"] >= 1
    assert all(
        e["event_type"] == "VEHICLE_ARRIVED" for e in filtered["entries"]
    )
    by_dir = client.get(
        "/api/junctions/A/history", query_string={"direction": "EAST"}
    ).get_json()
    assert all(e["direction"] == "EAST" for e in by_dir["entries"])
    assert client.get("/api/junctions/NOPE/history").status_code == 404


# ----------------------------------------------------------------------
# Frontend + SSE
# ----------------------------------------------------------------------
def test_console_is_served(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Operator Console" in resp.data
    assert client.get("/healthz").status_code == 200


def test_sse_stream_delivers_snapshots(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/junctions/A/events")
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in resp.getheader("Content-Type")
        buf = b""
        deadline = time.time() + 5
        while b"\n\n" not in buf and time.time() < deadline:
            chunk = resp.read1(4096)
            if not chunk:
                break
            buf += chunk
        assert b"data:" in buf
        payload = json.loads(buf.split(b"data:", 1)[1].split(b"\n\n")[0])
        assert payload["junction_id"] == "A"
        assert "desired_signals" in payload
        conn.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
