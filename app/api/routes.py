"""Transport layer: the REST API blueprint.

This module contains no traffic rules. It parses/validates HTTP input,
hands intents to the correct junction actor (which serialises them onto
the engine), and renders the result as JSON. Domain errors carry their
own HTTP status (400/409/404) and are converted by the error handler
registered in :mod:`app.api.flask_app`.
"""
from __future__ import annotations

import json
import queue

from flask import Blueprint, Response, current_app, jsonify, request

from app.controller.adapter import BEHAVIOURS
from app.domain.models import TelemetryEvent, ValidationError

bp = Blueprint("api", __name__, url_prefix="/api")


def _manager():
    return current_app.extensions["junction_manager"]


def _json_body() -> dict:
    body = request.get_json(silent=True)
    if body is None:
        raise ValidationError("request body must be a JSON object")
    if not isinstance(body, dict):
        raise ValidationError("request body must be a JSON object")
    return body


# ----------------------------------------------------------------------
# Telemetry
# ----------------------------------------------------------------------
@bp.post("/telemetry/events")
def ingest_telemetry():
    payload = _json_body()
    event = TelemetryEvent.from_payload(payload)  # ValidationError -> 400
    actor = _manager().get_actor(event.junction_id)  # NotFoundError -> 404
    result = actor.handle_event(event)
    return jsonify({**result, "junction_id": event.junction_id}), 200


# ----------------------------------------------------------------------
# Junctions
# ----------------------------------------------------------------------
@bp.post("/junctions")
def create_junction():
    body = _json_body()
    junction_id = body.get("junction_id") or body.get("id")
    actor = _manager().create_junction(junction_id)
    return jsonify(actor.snapshot()), 201


@bp.get("/junctions")
def list_junctions():
    return jsonify({"junctions": _manager().list_snapshots()}), 200


@bp.get("/junctions/<junction_id>/state")
def junction_state(junction_id: str):
    actor = _manager().get_actor(junction_id)
    return jsonify(actor.snapshot()), 200


@bp.post("/junctions/<junction_id>/commands")
def junction_command(junction_id: str):
    actor = _manager().get_actor(junction_id)
    payload = _json_body()
    # The engine accepts intents only (MANUAL_GREEN_REQUEST /
    # RETURN_TO_AUTOMATIC); forged raw-state commands raise
    # ValidationError there and surface here as HTTP 400.
    result = actor.handle_command(payload)
    return jsonify({**result, "state": actor.snapshot()}), 200


# ----------------------------------------------------------------------
# Controller simulation
# ----------------------------------------------------------------------
@bp.post("/controller/ack")
def controller_ack():
    """Switch the simulated controller's behaviour.

    Body: {"response": "ACK"|"NACK"|"OFFLINE"|"DELAYED",
           "delay_seconds": 2.0,            (for DELAYED)
           "junction_id": "A"}              (optional; default: all)
    """
    body = _json_body()
    behaviour = body.get("response") or body.get("behaviour")
    if behaviour not in BEHAVIOURS:
        raise ValidationError(
            f"response must be one of {', '.join(BEHAVIOURS)}"
        )
    try:
        delay = float(body.get("delay_seconds", 0) or 0)
    except (TypeError, ValueError):
        raise ValidationError("delay_seconds must be a number")
    manager = _manager()
    if body.get("junction_id"):
        actors = [manager.get_actor(str(body["junction_id"]))]
    else:
        actors = manager.all_actors()
    snapshots = [
        actor.set_controller_behaviour(behaviour, delay) for actor in actors
    ]
    return jsonify({"behaviour": behaviour, "junctions": snapshots}), 200


# ----------------------------------------------------------------------
# Audit history
# ----------------------------------------------------------------------
@bp.get("/junctions/<junction_id>/history")
def junction_history(junction_id: str):
    manager = _manager()
    manager.get_actor(junction_id)  # 404 for unknown junctions
    limit_raw = request.args.get("limit", "200")
    try:
        limit = int(limit_raw)
    except ValueError:
        raise ValidationError("limit must be an integer")
    entries = manager.store.query_audit(
        junction_id,
        event_type=request.args.get("event_type") or None,
        direction=request.args.get("direction") or None,
        mode=request.args.get("mode") or None,
        limit=limit,
    )
    return (
        jsonify(
            {"junction_id": junction_id, "count": len(entries), "entries": entries}
        ),
        200,
    )


# ----------------------------------------------------------------------
# Live state stream (Server-Sent Events)
# ----------------------------------------------------------------------
@bp.get("/junctions/<junction_id>/events")
def junction_events(junction_id: str):
    actor = _manager().get_actor(junction_id)
    subscription = actor.subscribe()

    def stream():
        try:
            yield f"data: {json.dumps(actor.snapshot())}\n\n"
            while True:
                try:
                    snap = subscription.get(timeout=15)
                except queue.Empty:
                    yield ": ping\n\n"  # keep-alive
                    continue
                yield f"data: {json.dumps(snap)}\n\n"
        finally:
            actor.unsubscribe(subscription)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
