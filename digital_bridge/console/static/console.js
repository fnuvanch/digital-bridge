"use strict";
// All incident text goes through textContent; nothing from the API is parsed as HTML.
const POLL_MS = 5000;
const $ = (id) => document.getElementById(id);

function el(tag, text, attrs) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
  return node;
}

function cell(child, className) {
  const td = el("td");
  if (className) td.className = className;
  td.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  return td;
}

function dash() { return el("span", "-", { class: "muted" }); }

function chip(text, tone) {
  return el("span", text, { class: "chip", "data-tone": tone || "none" });
}

function priorityTone(p) { return p === 1 ? "warning" : p === 2 ? "caution" : "none"; }
function pipelineTone(s) { return s === "failed" ? "warning" : "none"; }

function renderRows(incidents) {
  const rows = $("rows");
  rows.replaceChildren();
  for (const i of incidents) {
    const tr = el("tr");
    tr.appendChild(cell(i.number, "num"));
    tr.appendChild(cell(i.priority == null ? dash() : chip("P" + i.priority, priorityTone(i.priority))));
    tr.appendChild(cell(i.state_label));
    tr.appendChild(cell(i.short_description, "desc"));
    tr.appendChild(cell(i.assignment_group || dash()));
    tr.appendChild(cell(i.correlation_id || dash(), "plant"));
    tr.appendChild(cell(chip(i.pipeline_status, pipelineTone(i.pipeline_status))));
    rows.appendChild(tr);
  }
  $("empty").hidden = incidents.length > 0;
  $("count").textContent = incidents.length ? "(" + incidents.length + ")" : "";
}

function setLamp(id, state) { $(id).dataset.state = state; }

function renderStatus(s) {
  const last = s.last_sync;
  const banner = $("error-banner");
  if (last) {
    $("sync-time").textContent = new Date(last.started_at).toLocaleTimeString();
    $("sync-counts").textContent = last.fetched + " (" + last.inserted + " new, " + last.updated + " updated)";
    setLamp("lamp-sync", last.error ? "warning" : "ok");
    banner.hidden = !last.error;
    banner.textContent = last.error ? "Last sync failed: " + last.error : "";
  } else {
    $("sync-time").textContent = "never";
    $("sync-counts").textContent = "-";
    setLamp("lamp-sync", "idle");
    banner.hidden = true;
  }
  const b = s.breaker || {};
  let text = b.state || "-";
  if (b.state === "OPEN") text += " (retry in " + Math.ceil(b.retry_after_seconds || 0) + "s)";
  $("breaker-state").textContent = text;
  setLamp("lamp-breaker", b.state === "CLOSED" ? "ok" : b.state === "OPEN" ? "warning" : b.state ? "caution" : "idle");
  $("poll-hint").textContent = "Source " + s.source + ", syncing every " + s.poll_interval_seconds + "s, view refreshes every 5s.";
}

async function getJson(url, options) {
  const resp = await fetch(url, options);
  if (!resp.ok) throw new Error(url + " returned " + resp.status);
  return resp.json();
}

async function refresh() {
  try {
    const [status, incidents] = await Promise.all([getJson("/api/status"), getJson("/api/incidents")]);
    renderStatus(status);
    renderRows(incidents);
  } catch (err) {
    const banner = $("error-banner");
    banner.hidden = false;
    banner.textContent = "Console cannot reach the bridge: " + err.message;
  }
}

$("sync-now").addEventListener("click", async () => {
  const button = $("sync-now");
  button.disabled = true;
  try {
    await getJson("/api/sync", { method: "POST" });
  } catch (err) { /* refresh() surfaces the problem */ }
  button.disabled = false;
  refresh();
});

refresh();
setInterval(refresh, POLL_MS);
