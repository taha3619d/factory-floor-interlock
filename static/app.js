"use strict";

/* Operator console for the Factory Floor Traffic & Bay Interlock System.
   Live state arrives over Server-Sent Events; every button sends an
   *intent* (telemetry fact or operator command) — the UI can never write
   a raw signal state, by design. */

const DIRECTIONS = ["NORTH", "SOUTH", "EAST", "WEST"];
const EVENT_TYPES = [
  "VEHICLE_ARRIVED", "VEHICLE_CLEARED", "EVENT_DUPLICATE", "EVENT_STALE",
  "PHASE_CHANGE", "GREEN_GRANTED", "SCHEDULER_DECISION",
  "EMERGENCY_PREEMPTION", "MANUAL_REQUEST", "MANUAL_EXPIRED",
  "MANUAL_OVERRIDDEN_BY_EMERGENCY", "RETURN_TO_AUTOMATIC",
  "CONTROLLER_ACK", "CONTROLLER_NACK", "CONTROLLER_TIMEOUT",
  "CONTROLLER_BEHAVIOR_SET", "DEGRADED_ENTERED", "FAIL_SAFE_ENTERED",
  "CONTROLLER_RECOVERED", "RECOVERY",
];

const state = {
  junction: null,
  snapshot: null,
  eventSource: null,
  eventCounter: 0,
  vehicleCounter: 0,
  seqByVehicle: new Map(),   // vehicle_id -> last sequence_no used
  vehicleInfo: new Map(),    // vehicle_id -> {type, direction}
};

const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------------ */
/* API helper + error banner                                           */
/* ------------------------------------------------------------------ */
function showError(message) {
  $("errorText").textContent = message;
  $("errorBanner").classList.remove("hidden");
}
function hideError() {
  $("errorBanner").classList.add("hidden");
}
$("errorClose").addEventListener("click", hideError);

async function api(path, options = {}) {
  let res;
  try {
    res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
  } catch (err) {
    showError(`Backend unreachable (${err.message}). Is the server running?`);
    throw err;
  }
  let data = null;
  try { data = await res.json(); } catch (_) { /* non-JSON */ }
  if (!res.ok) {
    const msg = (data && data.error) || `${res.status} ${res.statusText}`;
    showError(`Request rejected: ${msg}`);
    throw new Error(msg);
  }
  return data;
}

const post = (path, body) =>
  api(path, { method: "POST", body: JSON.stringify(body) });

/* ------------------------------------------------------------------ */
/* Junction arms (built once)                                          */
/* ------------------------------------------------------------------ */
function buildArm(dir) {
  const el = $("arm-" + dir);
  el.innerHTML = `
    <div class="dir-name">${dir}</div>
    <div class="signals">
      <div class="sig-stack" data-kind="actual">
        <div class="light" data-sig="RED"></div>
        <div class="light" data-sig="YELLOW"></div>
        <div class="light" data-sig="GREEN"></div>
        <div class="cap">ACTUAL</div>
      </div>
      <div class="sig-stack small" data-kind="desired">
        <div class="light" data-sig="RED"></div>
        <div class="light" data-sig="YELLOW"></div>
        <div class="light" data-sig="GREEN"></div>
        <div class="cap">DESIRED</div>
      </div>
    </div>
    <div class="queue">queue <strong data-queue>0</strong></div>
    <div class="veh-chips" data-chips></div>`;
}
DIRECTIONS.forEach(buildArm);

function paintStack(armEl, kind, signal) {
  armEl.querySelectorAll(`.sig-stack[data-kind="${kind}"] .light`).forEach((l) => {
    const sig = l.getAttribute("data-sig");
    l.className = "light" + (sig === signal ? ` on-${sig.toLowerCase()}` : "");
  });
}

/* ------------------------------------------------------------------ */
/* Rendering                                                           */
/* ------------------------------------------------------------------ */
function render(snap) {
  state.snapshot = snap;
  $("junctionTitle").textContent = snap.junction_id;

  const modeBadge = $("modeBadge");
  modeBadge.textContent = snap.mode;
  modeBadge.className = "badge mode-" + snap.mode;
  $("phaseText").textContent = snap.phase;
  $("greenAxisText").textContent = snap.green_axis;
  const ctl = $("controllerBadge");
  ctl.textContent = `${snap.controller_status} (${snap.controller_behaviour})`;
  ctl.className = "badge" + (snap.controller_status === "ONLINE" ? " mode-AUTOMATIC" : " mode-DEGRADED");
  $("ctlBehaviour").textContent = snap.controller_behaviour;
  $("divergedBadge").classList.toggle("hidden", !snap.diverged);
  $("manualInfo").textContent = snap.manual.active
    ? `manual override: axis ${snap.manual.axis}, expires in ${snap.manual.expires_in_seconds}s`
    : "";
  $("scoreNS").textContent = snap.axis_scores.NS;
  $("scoreEW").textContent = snap.axis_scores.EW;
  $("totalWaiting").textContent = snap.vehicles_waiting;

  for (const dir of DIRECTIONS) {
    const arm = $("arm-" + dir);
    paintStack(arm, "actual", snap.actual_signals[dir]);
    paintStack(arm, "desired", snap.desired_signals[dir]);
    arm.querySelector("[data-queue]").textContent = snap.queues[dir];
    const chips = arm.querySelector("[data-chips]");
    chips.innerHTML = "";
    for (const v of snap.queue_detail[dir]) {
      const chip = document.createElement("span");
      chip.className = "chip " + v.vehicle_type;
      chip.textContent = `${v.vehicle_id} · ${v.wait_seconds}s`;
      chips.appendChild(chip);
    }
  }

  // Disabled states during transitions / link failures: operator intents
  // are only accepted while the junction is in a stable GREEN phase with
  // no unacknowledged controller command outstanding.
  const busy =
    snap.phase !== "GREEN" ||
    snap.pending_controller_command ||
    snap.mode === "DEGRADED" ||
    snap.mode === "FAIL_SAFE";
  $("manualBtn").disabled = busy;
  $("autoBtn").disabled = busy;
  $("manualBtn").title = busy
    ? "Unavailable during a phase transition or controller outage"
    : "";
  refreshClearSelect(snap);
}

function refreshClearSelect(snap) {
  const sel = $("clearVehicleSelect");
  const previous = sel.value;
  const waiting = [];
  for (const dir of DIRECTIONS) {
    for (const v of snap.queue_detail[dir]) {
      waiting.push({ id: v.vehicle_id, type: v.vehicle_type, direction: dir });
      state.vehicleInfo.set(v.vehicle_id, { type: v.vehicle_type, direction: dir });
    }
  }
  sel.innerHTML = "";
  if (!waiting.length) {
    sel.innerHTML = '<option value="">(none waiting)</option>';
  } else {
    for (const v of waiting) {
      const opt = document.createElement("option");
      opt.value = v.id;
      opt.textContent = `${v.id} (${v.type}, ${v.direction})`;
      sel.appendChild(opt);
    }
    if (waiting.some((v) => v.id === previous)) sel.value = previous;
  }
  $("clearBtn").disabled = !waiting.length;
}

/* ------------------------------------------------------------------ */
/* Telemetry + commands                                                */
/* ------------------------------------------------------------------ */
function nextEventId() {
  return `evt-${Date.now()}-${++state.eventCounter}`;
}

async function sendTelemetry(eventType, direction, vehicleType, vehicleId) {
  const seq = (state.seqByVehicle.get(vehicleId) || 0) + 1;
  state.seqByVehicle.set(vehicleId, seq);
  return post("/api/telemetry/events", {
    event_id: nextEventId(),
    junction_id: state.junction,
    vehicle_id: vehicleId,
    vehicle_type: vehicleType,
    direction,
    event_type: eventType,
    sequence_no: seq,
    timestamp: Date.now() / 1000,
  });
}

async function arrive(direction, vehicleType) {
  const vehicleId = `${vehicleType}-${++state.vehicleCounter}`;
  state.vehicleInfo.set(vehicleId, { type: vehicleType, direction });
  await sendTelemetry("VEHICLE_ARRIVED", direction, vehicleType, vehicleId);
  return vehicleId;
}

$("arriveBtn").addEventListener("click", async () => {
  try { await arrive($("vehDirection").value, $("vehType").value); loadHistory(); }
  catch (_) { /* banner already shown */ }
});

$("emergencyBtn").addEventListener("click", async () => {
  try { await arrive("NORTH", "EMERGENCY"); loadHistory(); }
  catch (_) { /* banner already shown */ }
});

$("clearBtn").addEventListener("click", async () => {
  const vehicleId = $("clearVehicleSelect").value;
  if (!vehicleId) return;
  const info = state.vehicleInfo.get(vehicleId) || { type: "TRUCK", direction: "EAST" };
  try {
    await sendTelemetry("VEHICLE_CLEARED", info.direction, info.type, vehicleId);
    loadHistory();
  } catch (_) { /* banner already shown */ }
});

$("manualBtn").addEventListener("click", async () => {
  try {
    await post(`/api/junctions/${state.junction}/commands`, {
      type: "MANUAL_GREEN_REQUEST",
      direction: $("cmdDirection").value,
    });
    loadHistory();
  } catch (_) { /* banner already shown */ }
});

$("autoBtn").addEventListener("click", async () => {
  try {
    await post(`/api/junctions/${state.junction}/commands`, {
      type: "RETURN_TO_AUTOMATIC",
    });
    loadHistory();
  } catch (_) { /* banner already shown */ }
});

document.querySelectorAll(".ctl-btn").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const behaviour = btn.getAttribute("data-ctl");
    try {
      await post("/api/controller/ack", {
        junction_id: state.junction,
        response: behaviour,
        delay_seconds: parseFloat($("ctlDelay").value) || 0,
      });
      loadHistory();
    } catch (_) { /* banner already shown */ }
  });
});

$("stressBtn").addEventListener("click", async () => {
  hideError();
  const jobs = [
    arrive("EAST", "TRUCK"),
    arrive("NORTH", "EMERGENCY"),
    arrive("WEST", "FORKLIFT"),
    arrive("EAST", "EMPLOYEE_VEHICLE"),
    post(`/api/junctions/${state.junction}/commands`, {
      type: "MANUAL_GREEN_REQUEST",
      direction: "SOUTH",
    }).catch((e) => e), // a 409 here is a legitimate arbitration outcome
  ];
  const results = await Promise.allSettled(jobs);
  const failed = results.filter((r) => r.status === "rejected");
  if (failed.length) {
    showError(`Stress test: ${failed.length} input(s) failed — see banner history.`);
  }
  loadHistory();
});

/* ------------------------------------------------------------------ */
/* Audit history                                                       */
/* ------------------------------------------------------------------ */
const filterType = $("filterType");
for (const t of EVENT_TYPES) {
  const opt = document.createElement("option");
  opt.value = t; opt.textContent = t;
  filterType.appendChild(opt);
}

async function loadHistory() {
  if (!state.junction) return;
  const params = new URLSearchParams({ limit: "100" });
  if (filterType.value) params.set("event_type", filterType.value);
  if ($("filterDirection").value) params.set("direction", $("filterDirection").value);
  if ($("filterMode").value) params.set("mode", $("filterMode").value);
  let data;
  try {
    data = await api(`/api/junctions/${state.junction}/history?${params}`);
  } catch (_) { return; }
  const body = $("historyBody");
  body.innerHTML = "";
  $("historyCount").textContent = `${data.count} entries`;
  if (!data.entries.length) {
    body.innerHTML = '<tr><td colspan="5" class="muted">No entries match.</td></tr>';
    return;
  }
  for (const e of data.entries) {
    const tr = document.createElement("tr");
    const time = new Date(e.timestamp * 1000).toLocaleTimeString();
    tr.innerHTML = `
      <td>${time}</td><td>${e.event_type}</td>
      <td>${e.direction || "—"}</td><td>${e.mode || "—"}</td>
      <td class="details"></td>`;
    tr.querySelector(".details").textContent = JSON.stringify(e.details);
    body.appendChild(tr);
  }
}
$("refreshHistoryBtn").addEventListener("click", loadHistory);
[filterType, $("filterDirection"), $("filterMode")].forEach((el) =>
  el.addEventListener("change", loadHistory)
);
setInterval(loadHistory, 4000);

/* ------------------------------------------------------------------ */
/* Junction switching + creation                                       */
/* ------------------------------------------------------------------ */
async function loadJunctions(selectId) {
  const data = await api("/api/junctions");
  const sel = $("junctionSelect");
  sel.innerHTML = "";
  for (const snap of data.junctions) {
    const opt = document.createElement("option");
    opt.value = snap.junction_id;
    opt.textContent = "Junction " + snap.junction_id;
    sel.appendChild(opt);
  }
  const target = selectId || state.junction || data.junctions[0].junction_id;
  sel.value = target;
  switchJunction(target);
}

function switchJunction(junctionId) {
  state.junction = junctionId;
  $("junctionSelect").value = junctionId;
  if (state.eventSource) state.eventSource.close();
  const es = new EventSource(`/api/junctions/${junctionId}/events`);
  state.eventSource = es;
  es.onopen = () => {
    $("connDot").className = "conn-dot online";
    $("connText").textContent = "live";
    hideError();
  };
  es.onmessage = (msg) => {
    try { render(JSON.parse(msg.data)); } catch (_) { /* ignore */ }
  };
  es.onerror = () => {
    $("connDot").className = "conn-dot offline";
    $("connText").textContent = "disconnected";
    showError("Live stream disconnected — the backend may be offline. The browser will keep retrying.");
  };
  loadHistory();
}

$("junctionSelect").addEventListener("change", (e) => switchJunction(e.target.value));

$("createJunctionForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = $("newJunctionId").value.trim();
  if (!id) return;
  try {
    await post("/api/junctions", { junction_id: id });
    $("newJunctionId").value = "";
    await loadJunctions(id);
  } catch (_) { /* banner already shown */ }
});

/* ------------------------------------------------------------------ */
loadJunctions().catch(() => showError("Could not load junctions — is the backend running?"));
