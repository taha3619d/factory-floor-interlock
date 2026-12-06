# API Reference — Factory Floor Traffic & Bay Interlock System

Base URL: `http://127.0.0.1:5000` · All request/response bodies are JSON.
Errors are returned as `{"error": "<message>"}` with the matching HTTP
status (400 validation, 409 conflict, 404 unknown junction).

## Endpoints

| Method | Path | Description |
|---|---|---|
| POST | `/api/telemetry/events` | Ingest a `VEHICLE_ARRIVED` / `VEHICLE_CLEARED` event (idempotent by `event_id`) |
| POST | `/api/junctions` | Create a junction dynamically, e.g. `{"junction_id": "B"}` → 201 + state snapshot |
| GET | `/api/junctions` | List all junctions with their live state snapshots |
| GET | `/api/junctions/:id/state` | Live state: `desired_signals`, `actual_signals`, `queues`, `queue_detail`, `mode`, `phase`, `axis_scores`, `controller_status`, `diverged`, manual-override info |
| POST | `/api/junctions/:id/commands` | Operator intents only: `MANUAL_GREEN_REQUEST` / `RETURN_TO_AUTOMATIC` |
| POST | `/api/controller/ack` | Simulate the physical controller: `ACK` / `NACK` / `OFFLINE` / `DELAYED` |
| GET | `/api/junctions/:id/history` | Audit log (newest first), filterable by `event_type`, `direction`, `mode`, `limit` |
| GET | `/api/junctions/:id/events` | Server-Sent Events stream of state snapshots (`: ping` keep-alives) |
| GET | `/` | Operator console (static frontend) |
| GET | `/healthz` | Liveness probe + junction list |

## Payloads

### POST /api/telemetry/events
```json
{
  "event_id": "evt-1001",
  "junction_id": "A",
  "vehicle_id": "TRUCK-7",
  "vehicle_type": "TRUCK",
  "direction": "EAST",
  "event_type": "VEHICLE_ARRIVED",
  "sequence_no": 1,
  "timestamp": 1764931200.0
}
```
- `vehicle_type`: `EMERGENCY` | `TRUCK` | `FORKLIFT` | `EMPLOYEE_VEHICLE`
- `direction`: `NORTH` | `SOUTH` | `EAST` | `WEST`
- `timestamp`: epoch seconds (float) or ISO-8601 string
- Responses: `{"status": "accepted" | "duplicate" | "stale_ignored" |
  "already_present" | "ignored_unknown_vehicle" |
  "ignored_already_cleared", "event_id": "...", "junction_id": "A"}`
- Malformed payloads → 400; unknown junction → 404.

### POST /api/junctions/:id/commands
```json
{ "type": "MANUAL_GREEN_REQUEST", "direction": "EAST" }
{ "type": "RETURN_TO_AUTOMATIC" }
```
Any other `type` — including attempts to write raw signal states such as
`SET_SIGNAL` — is rejected with 400. A conflicting manual override, a
manual request during an emergency on the other axis, or a manual request
while DEGRADED/FAIL_SAFE → 409.

### POST /api/controller/ack
```json
{ "junction_id": "A", "response": "DELAYED", "delay_seconds": 2.0 }
```
`junction_id` is optional; omit it to set the behaviour on all junctions.
`response` is one of `ACK`, `NACK`, `OFFLINE`, `DELAYED`.

### GET /api/junctions/:id/history
Query parameters: `event_type`, `direction`, `mode`, `limit`
(default 200, max 1000). Returns
`{"junction_id", "count", "entries": [{timestamp, junction_id,
event_type, direction, mode, details}]}` newest first.
