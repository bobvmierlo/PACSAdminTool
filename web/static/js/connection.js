// connection.js — Connection test per node, and monitoring of the nodes.
// Plain script (shared global scope, no modules).

// ─────────────────────────────────────────────────────────────────
// Connection test
// ─────────────────────────────────────────────────────────────────

let _ctRun = 0;            // the newest run; an older one stops polling
let _ctResult = null;      // what the report is made of

const _CT_BADGE = { ok: "badge-ok", error: "badge-err", warn: "badge-warn" };

/** Text for a step's outcome: specific to the step, or the general one. */
function _ctText(step, server, localAe, callingAe) {
  const values = { ae: server.ae_title, local: localAe, calling: callingAe };
  const own = `conntest.${step.id}_${step.code}`;
  const text = i18n(own, values);
  return text !== own ? text : i18n(`conntest.any_${step.code}`, values);
}

function openConnTest(ae) {
  if (!ae) return;
  document.getElementById("ct-node").textContent = `${ae.ae_title}@${ae.host}:${ae.port}`;
  document.getElementById("ct-modal").classList.add("open");
  runConnTest(ae);
}

function closeConnTest() {
  _ctRun++;
  document.getElementById("ct-modal").classList.remove("open");
}

async function runConnTest(ae) {
  const run = ++_ctRun;
  const again = document.getElementById("ct-again");
  const save  = document.getElementById("ct-save");
  again.onclick = () => runConnTest(ae);
  again.disabled = true;
  save.disabled = true;
  _ctResult = null;
  document.getElementById("ct-verdict").textContent = "";
  document.getElementById("ct-steps").innerHTML = "";
  try {
    const res = await fetch("/api/dicom/conntest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(ae),
    });
    const start = await res.json();
    if (!start.ok) throw new Error(start.error || start.message || res.statusText);
    if (run !== _ctRun) return;
    _ctRender(start, []);
    for (;;) {
      await new Promise(r => setTimeout(r, 400));
      const data = await (await fetch(`/api/jobs/${start.job_id}`)).json();
      if (run !== _ctRun) return;
      if (!data.ok) throw new Error(data.error);
      _ctRender(start, data.job.steps || []);
      if (data.job.state === "running") continue;
      if (data.job.state === "error") throw new Error(data.job.message);
      _ctResult = { ...start, steps: data.job.steps, at: new Date() };
      save.disabled = false;
      const bad  = data.job.steps.filter(s => s.status === "error").length;
      const warn = data.job.steps.filter(s => s.status === "warn").length;
      document.getElementById("ct-verdict").textContent = _ctVerdict(bad, warn);
      break;
    }
  } catch (e) {
    if (run === _ctRun) document.getElementById("ct-verdict").textContent = String(e.message || e);
  } finally {
    if (run === _ctRun) again.disabled = false;
  }
}

function _ctVerdict(bad, warn) {
  if (bad)  return i18n("conntest.verdict_bad",  { n: bad });
  if (warn) return i18n("conntest.verdict_warn", { n: warn });
  return i18n("conntest.verdict_ok");
}

function _ctRender(start, steps) {
  const next = start.all_steps[steps.length];
  document.getElementById("ct-steps").innerHTML = start.all_steps.map(id => {
    const step = steps.find(s => s.id === id);
    const name = escapeHtml(i18n(`conntest.step_${id}`));
    if (!step) {
      return `<tr><td>${name}</td><td><span class="badge-pending">${id === next ? "…" : "–"}</span></td><td></td><td></td></tr>`;
    }
    const lists = !step.accepted ? "" :
      `<div><b>${escapeHtml(i18n("conntest.offered"))}</b> ${escapeHtml(step.accepted.join(", ") || "–")}</div>
       <div><b>${escapeHtml(i18n("conntest.not_offered"))}</b> ${escapeHtml(step.refused.join(", ") || "–")}</div>`;
    const detail = step.detail
      ? `<div style="color:#888; font-size:11px; word-break:break-word">${escapeHtml(step.detail)}</div>` : "";
    return `<tr><td>${name}</td>
      <td><span class="${_CT_BADGE[step.status] || "badge-pending"}">${escapeHtml(i18n(`conntest.status_${step.status}`))}</span></td>
      <td>${escapeHtml(_ctText(step, start.server, start.local_ae, start.calling_ae))}${lists}${detail}</td>
      <td style="white-space:nowrap; color:#888">${step.ms === null ? "" : `${step.ms} ms`}</td></tr>`;
  }).join("");
}

/** A plain-text report to mail to a colleague or the vendor. */
function saveConnReport() {
  const r = _ctResult;
  if (!r) return;
  const field = (key, value) => `${i18n(`conntest.${key}`).padEnd(22)} ${value}`;
  const lines = [
    i18n("conntest.report_title"), "=".repeat(60),
    field("report_date", r.at.toLocaleString()),
    field("report_node", `${r.server.ae_title}  ${r.server.host}:${r.server.port}`),
    field("report_calling", r.calling_ae),
    field("report_local", r.local_ae),
    field("report_tls", i18n(r.tls ? "common.yes" : "common.no")),
    "",
  ];
  for (const s of r.steps) {
    lines.push(`[${i18n(`conntest.status_${s.status}`)}] ${i18n(`conntest.step_${s.id}`)}${s.ms === null ? "" : `  (${s.ms} ms)`}`);
    lines.push(`    ${_ctText(s, r.server, r.local_ae, r.calling_ae)}`);
    if (s.detail) lines.push(`    ${s.detail}`);
    if (s.accepted) {
      lines.push(`    ${i18n("conntest.offered")} ${s.accepted.join(", ") || "-"}`);
      lines.push(`    ${i18n("conntest.not_offered")} ${s.refused.join(", ") || "-"}`);
    }
    lines.push("");
  }
  lines.push(i18n("conntest.report_note"));
  const stamp = r.at.toISOString().slice(0, 16).replace(/[-:]/g, "").replace("T", "-");
  downloadText(`dicom-test_${r.server.ae_title}_${stamp}.txt`, lines.join("\r\n"));
}

// ─────────────────────────────────────────────────────────────────
// Monitoring: dashboard
// ─────────────────────────────────────────────────────────────────

const _MON_BARS = 30;
let _monTimer = null;

function _monBars(history) {
  const bars = history.slice(-_MON_BARS).map(([ts, ok, ms]) => {
    const when = new Date(ts).toLocaleString();
    const title = `${when}: ${ok ? `${ms} ms` : i18n("monitor.no_answer")}`;
    return `<span class="mon-bar ${ok ? "" : "mon-bad"}" title="${escapeHtml(title)}"></span>`;
  }).join("");
  const up = history.filter(h => h[1]).length;
  const pct = Math.floor(up / history.length * 1000) / 10;
  return `<span class="mon-bars">${bars}</span> <span style="color:#888; font-size:11px">${pct}%</span>`;
}

/** Fill the monitoring column of the dashboard; keeps itself up to date. */
async function refreshMonitoring() {
  clearTimeout(_monTimer);
  if (!document.getElementById("tab-dashboard").classList.contains("active")) return;
  _monTimer = setTimeout(refreshMonitoring, 30000);
  refreshDashRelay();
  let m;
  try {
    const res = await fetch("/api/monitor/status");
    m = await res.json();
  } catch { return; }
  if (!m.ok) return;
  const line = document.getElementById("dash-monitor-line");
  let text = i18n("monitor.off");
  if (m.enabled) {
    text = i18n(m.last_round ? "monitor.on" : "monitor.starting", {
      n: m.interval_minutes,
      time: m.last_round ? new Date(m.last_round).toLocaleTimeString() : "",
    });
    if (!m.webhook) text += " " + i18n("monitor.no_webhook");
    if (m.delivery.last_error) {
      text += ` ⚠ ${i18n("monitor.undelivered", { n: m.pending })} ${m.delivery.last_error}`;
    }
  }
  line.textContent = text;
  _dashAlerts.nodes = [];
  document.querySelectorAll("#dash-ae-tbody tr[data-src='sys']").forEach(tr => {
    const cell = tr.querySelector(".dash-mon");
    const node = m.enabled && m.nodes.find(n => n.name === tr.dataset.name);
    cell.innerHTML = "";
    if (!node || !node.history.length) return;
    cell.innerHTML = _monBars(node.history);
    cell.title = node.status === "ok" ? "" : node.message;
    if (node.status !== "ok") {
      cell.innerHTML += `<div style="color:#dc2626; font-size:11px">${escapeHtml(
        i18n("monitor.down_since", { time: new Date(node.since).toLocaleString() }))}</div>`;
      const ae = { ae_title: tr.dataset.aeTitle, host: tr.dataset.host, port: Number(tr.dataset.port) };
      _dashAlerts.nodes.push(_dashNodeAlert(node.name, ae,
        `${i18n("dashboard.alert_since", { time: new Date(node.since).toLocaleString() })} ${node.message || ""}`));
    }
  });
  renderDashAlerts();
}

// ─────────────────────────────────────────────────────────────────
// Monitoring: settings
// ─────────────────────────────────────────────────────────────────

function renderMonitorSettings() {
  const m = appConfig.monitoring || {};
  document.getElementById("mon-enabled").checked  = !!m.enabled;
  document.getElementById("mon-relay").checked    = m.relay !== false;
  document.getElementById("mon-interval").value   = m.interval_minutes || 5;
  document.getElementById("mon-failures").value   = m.failures_before_alert || 3;
  document.getElementById("mon-url").value        = m.webhook_url || "";
  document.getElementById("mon-format").value     = m.webhook_format || "auto";
  renderMonitorNodes();
}

/** One checkbox per system preset; ticked means watched. */
function renderMonitorNodes() {
  const box = document.getElementById("mon-nodes");
  const excluded = (appConfig.monitoring || {}).excluded || [];
  const names = (appConfig.remote_aes || []).map(ae => ae.name).filter(Boolean);
  box.innerHTML = names.length ? names.map(name => `
    <label style="display:inline-flex; align-items:center; gap:6px; margin-right:16px; cursor:pointer">
      <input type="checkbox" class="mon-node" value="${escapeHtml(name)}" ${excluded.includes(name) ? "" : "checked"}>
      ${escapeHtml(name)}</label>`).join("") : escapeHtml(i18n("dashboard.no_presets"));
}

/** The monitoring section as entered, or null (with a message) if invalid. */
function readMonitorSettings() {
  const interval = Number(document.getElementById("mon-interval").value);
  const failures = Number(document.getElementById("mon-failures").value);
  if (!Number.isInteger(interval) || interval < 1 || interval > 1440 ||
      !Number.isInteger(failures) || failures < 1 || failures > 100) {
    toast(i18n("monitor.invalid"), "err");
    return null;
  }
  return {
    enabled: document.getElementById("mon-enabled").checked,
    relay:   document.getElementById("mon-relay").checked,
    interval_minutes: interval,
    failures_before_alert: failures,
    excluded: [...document.querySelectorAll(".mon-node:not(:checked)")].map(c => c.value),
    webhook_url: document.getElementById("mon-url").value.trim(),
    webhook_format: document.getElementById("mon-format").value,
  };
}

async function testMonitorWebhook() {
  const status = document.getElementById("mon-test-status");
  status.textContent = "…";
  try {
    const res = await fetch("/api/monitor/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        webhook_url: document.getElementById("mon-url").value.trim(),
        webhook_format: document.getElementById("mon-format").value,
      }),
    });
    const d = await res.json();
    status.textContent = d.ok ? i18n("monitor.test_sent") : (d.error || d.message);
  } catch (e) {
    status.textContent = String(e);
  }
}
