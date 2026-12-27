// dashboard.js — Dashboard tab (batch echo, service status, recent audit)
// Extracted from index.html; loaded as a plain script (shared global scope, no modules).
// ─────────────────────────────────────────────────────────────────
// Dashboard
// ─────────────────────────────────────────────────────────────────

// What needs attention, by source; every source replaces only its own part.
const _dashAlerts = { security: [], nodes: [], relay: [], echo: {} };

function renderDashAlerts() {
  const box = document.getElementById("dash-alerts");
  // A node that both the monitoring and a manual test report is shown once.
  const known  = new Set(_dashAlerts.nodes.map(a => a.key));
  const manual = Object.values(_dashAlerts.echo).filter(a => !known.has(a.key));
  box.replaceChildren(...[..._dashAlerts.nodes, ...manual, ..._dashAlerts.relay, ..._dashAlerts.security].map(a => {
    const row = document.createElement("div");
    row.className = "dash-alert";
    row.innerHTML = `<div><b>${escapeHtml(a.title)}</b>${escapeHtml(a.text)}</div>
      <button class="btn">${escapeHtml(i18n(a.ae ? "conntest.button" : "dashboard.open"))}</button>`;
    row.querySelector("button").onclick = () => (a.ae ? openConnTest(a.ae) : showTab(a.tab || "relay"));
    return row;
  }));
}

function _dashNodeAlert(name, ae, text) {
  return { key: _aeKey(ae), title: i18n("dashboard.alert_node", { name: name || ae.ae_title }), text,
           ae: { ae_title: ae.ae_title, host: ae.host, port: ae.port } };
}

/** The outcome of "Test all": a node that does not answer needs attention. */
function dashEchoResult(ae, ok, message) {
  if (ok) delete _dashAlerts.echo[_aeKey(ae)];
  else _dashAlerts.echo[_aeKey(ae)] = _dashNodeAlert(ae.name, ae, `${now()} ${message || ""}`);
  renderDashAlerts();
}

/** Relay and quarantine tiles, and the relay's problems. */
async function refreshDashRelay() {
  let list = [];
  try {
    const data = await (await fetch("/api/relay/pipelines")).json();
    if (!data.ok) return;
    list = data.pipelines;
  } catch { return; }
  const on     = list.filter(p => p.enabled);
  const active = on.filter(p => p.status?.listening).length;
  const held   = p => p.status?.queues?.quarantine || 0;
  const total  = list.reduce((n, p) => n + held(p), 0);
  const relay  = document.getElementById("dash-relay-status");
  relay.textContent = list.length ? i18n("dashboard.relay_active", { n: active, total: list.length })
                                  : i18n("dashboard.relay_none");
  relay.className = !on.length ? "" : active === on.length ? "ok" : "err";
  const quarantine = document.getElementById("dash-quarantine");
  quarantine.textContent = i18n("dashboard.objects", { n: total });
  quarantine.className = total ? "err" : "ok";

  const alerts = [];
  list.forEach(p => {
    const st = p.status || {};
    if (p.enabled && st.listen_error) {
      alerts.push({ title: i18n("dashboard.alert_listen", { name: p.name }), text: st.listen_error });
    }
    if (st.stats?.send_failures_in_a_row) {
      alerts.push({ title: i18n("dashboard.alert_send", { name: p.name }),
        text: `${i18n("dashboard.alert_waiting", { n: st.queues?.outgoing || 0 })} ${st.stats.last_send_error || ""}` });
    }
    if (held(p)) {
      alerts.push({ title: i18n("dashboard.alert_quarantine", { n: held(p), name: p.name }),
                    text: i18n("dashboard.alert_quarantine_text") });
    }
  });
  _dashAlerts.relay = alerts;
  renderDashAlerts();
}

/** Settings that leave the program open, for those who can change them. */
function dashSecurityAlerts(names) {
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  const all = [...names];
  if (isAdminUser() && location.protocol === "http:" && !local) all.push("no_https");
  _dashAlerts.security = all.map(name => ({
    tab: "settings", title: i18n(`dashboard.alert_${name}`), text: i18n(`dashboard.alert_${name}_text`) }));
  renderDashAlerts();
}

async function loadDashboard() {
  try {
    const res  = await fetch("/api/dashboard");
    const data = await res.json();
    if (!data.ok) return;
    dashSecurityAlerts(data.security || []);

    // Services
    const scpEl  = document.getElementById("dash-scp-status");
    const hl7El  = document.getElementById("dash-hl7-status");
    scpEl.className   = data.scp_running ? "ok" : "";
    scpEl.textContent = data.scp_running
      ? `${i18n("common.running")} (${data.scp_ae || ""})`
      : i18n("common.stopped");
    hl7El.className   = data.hl7_running ? "ok" : "";
    hl7El.textContent = i18n(data.hl7_running ? "common.running" : "common.stopped");

    // AE table — combine system presets (from server) with user presets
    const tbody = document.getElementById("dash-ae-tbody");
    tbody.innerHTML = "";
    const noPresets = document.getElementById("dash-no-presets");
    const wrap      = document.getElementById("dash-ae-wrap");

    const sysAEs  = data.remote_aes      || [];
    const userAEs = userSettings.remote_aes || [];
    const allAEs  = [
      ...sysAEs.map(ae  => ({ ...ae,  _src: "sys" })),
      ...userAEs.map(ae => ({ ...ae,  _src: "usr" })),
    ];

    if (allAEs.length === 0) {
      noPresets.style.display = "";
      wrap.style.display      = "none";
    } else {
      noPresets.style.display = "none";
      wrap.style.display      = "";
      allAEs.forEach(ae => {
        const rowId   = `dash-ae-row-${ae._src}-${ae.ae_title}`;
        const badgeId = `dash-ae-badge-${ae._src}-${ae.ae_title}`;
        const msgId   = `dash-ae-msg-${ae._src}-${ae.ae_title}`;
        const srcBadge = ae._src === "usr"
          ? `<span style="font-size:10px;color:#888;margin-left:4px">(mine)</span>` : "";
        const tr = document.createElement("tr");
        tr.id    = rowId;
        tr.dataset.aeTitle = ae.ae_title;
        tr.dataset.host    = ae.host;
        tr.dataset.port    = ae.port;
        tr.dataset.src     = ae._src;
        tr.dataset.name    = ae.name || "";
        tr.innerHTML = `
          <td>${escapeHtml(ae.name || "")}${srcBadge}</td>
          <td>${escapeHtml(ae.ae_title)}</td>
          <td>${escapeHtml(ae.host)}</td>
          <td>${escapeHtml(ae.port)}</td>
          <td><span class="badge-pending" id="${badgeId}">–</span></td>
          <td id="${msgId}" style="font-size:12px; color:#888"></td>
          <td class="dash-mon" style="white-space:nowrap"></td>
          <td><button class="btn" style="padding:2px 8px; font-size:11px">${escapeHtml(i18n("conntest.button"))}</button></td>`;
        tr.querySelector("button").onclick = () =>
          openConnTest({ ae_title: ae.ae_title, host: ae.host, port: ae.port });
        tbody.appendChild(tr);
      });
    }

    refreshMonitoring();

    // DICOMweb health section
    const sysDW  = data.dicomweb_presets      || appConfig.dicomweb_presets   || [];
    const userDW = userSettings.dicomweb_presets || [];
    const allDW  = [
      ...sysDW.map(p  => ({ ...p, _src: "sys" })),
      ...userDW.map(p => ({ ...p, _src: "usr" })),
    ];
    const dwCard  = document.getElementById("dash-dw-card");
    const dwTbody = document.getElementById("dash-dw-tbody");
    dwTbody.innerHTML = "";
    if (allDW.length === 0) {
      dwCard.style.display = "none";
    } else {
      dwCard.style.display = "";
      allDW.forEach((p, i) => {
        const srcBadge = p._src === "usr"
          ? `<span style="font-size:10px;color:#888;margin-left:4px">(mine)</span>` : "";
        const tr = document.createElement("tr");
        tr.id = `dash-dw-row-${i}`;
        tr.dataset.dwIndex = i;
        tr.innerHTML = `
          <td>${escapeHtml(p.name || "")}${srcBadge}</td>
          <td style="font-size:11px;word-break:break-all">${escapeHtml(p.base_url || "")}</td>
          <td><span class="badge-pending" id="dash-dw-badge-${i}">–</span></td>
          <td id="dash-dw-msg-${i}" style="font-size:12px; color:#888"></td>`;
        dwTbody.appendChild(tr);
      });
    }

    // Recent audit
    // The audit trail is admin-only (the server returns nothing for others)
    document.getElementById("dash-audit-card").style.display =
      (_currentUser && _currentUser.role !== "admin") ? "none" : "";
    const auditTbody = document.getElementById("dash-audit-tbody");
    auditTbody.innerHTML = "";
    (data.recent_audit || []).forEach(entry => {
      const tr  = document.createElement("tr");
      const ts  = (entry.ts || "").replace("T", " ").substring(0, 19);
      const res = entry.result || "";
      tr.innerHTML = `
        <td style="white-space:nowrap;font-size:11px">${escapeHtml(ts)}</td>
        <td>${escapeHtml(entry.user || "–")}</td>
        <td style="font-size:11px">${escapeHtml(entry.ip || "")}</td>
        <td>${escapeHtml(entry.event || "")}</td>
        <td><span class="${res === "ok" ? "badge-ok" : "badge-err"}">${escapeHtml(res)}</span></td>`;
      auditTbody.appendChild(tr);
    });
  } catch (e) {
    console.error("Dashboard load error:", e);
  }
}

async function doBatchEcho() {
  const btn = document.getElementById("batch-echo-btn");
  btn.disabled = true;
  btn.textContent = "Testing…";
  // Clear existing results
  document.querySelectorAll("[id^='dash-ae-badge-']").forEach(el => {
    el.className   = "badge-pending";
    el.textContent = "…";
  });
  // Test system presets via server batch
  try {
    await fetch("/api/dicom/echo/batch", { method: "POST" });
  } finally {
    // btn re-enabled when batch_echo_done fires (or we do it here for user-only case)
  }
  // Test user presets directly from the frontend (one at a time)
  const userAEs = userSettings.remote_aes || [];
  for (const ae of userAEs) {
    const badge = document.getElementById(`dash-ae-badge-usr-${ae.ae_title}`);
    const msg   = document.getElementById(`dash-ae-msg-usr-${ae.ae_title}`);
    if (badge) { badge.className = "badge-pending"; badge.textContent = "…"; }
    try {
      const res  = await fetch("/api/dicom/echo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ae_title: ae.ae_title, host: ae.host, port: ae.port }),
      });
      const d = await res.json();
      if (badge) { badge.className = d.ok ? "badge-ok" : "badge-err"; badge.textContent = d.ok ? "OK" : "Fail"; }
      if (msg)   msg.textContent = d.message || "";
      _setAEHealth(ae, d.ok ? "ok" : "err");
      dashEchoResult(ae, d.ok, d.message);
    } catch {
      if (badge) { badge.className = "badge-err"; badge.textContent = "Err"; }
    }
  }
}

// SocketIO handlers for batch echo results (system presets only)
socket.on("batch_echo_result", data => {
  // Try both sys- prefixed ID (new) and legacy un-prefixed (fallback)
  const badge = document.getElementById(`dash-ae-badge-sys-${data.ae_title}`)
             || document.getElementById(`dash-ae-badge-${data.ae_title}`);
  const msg   = document.getElementById(`dash-ae-msg-sys-${data.ae_title}`)
             || document.getElementById(`dash-ae-msg-${data.ae_title}`);
  if (badge) {
    badge.className   = data.ok ? "badge-ok" : "badge-err";
    badge.textContent = data.ok ? "OK" : "Fail";
  }
  if (msg) msg.textContent = data.message || "";
  const ae = (appConfig.remote_aes || []).find(a => a.ae_title === data.ae_title);
  if (ae) {
    _setAEHealth(ae, data.ok ? "ok" : "err");
    dashEchoResult(ae, data.ok, data.message);
  }
});

socket.on("batch_echo_done", () => {
  const btn = document.getElementById("batch-echo-btn");
  if (btn) {
    btn.disabled = false;
    btn.textContent = i18n("dashboard.test_all") || "Test All AEs";
  }
});

async function doBatchDWTest() {
  const btn = document.getElementById("batch-dw-btn");
  btn.disabled = true;
  btn.textContent = "Testing…";
  document.querySelectorAll("[id^='dash-dw-badge-']").forEach(el => {
    el.className = "badge-pending"; el.textContent = "…";
  });
  const sysDW  = appConfig.dicomweb_presets    || [];
  const userDW = userSettings.dicomweb_presets || [];
  const allDW  = [...sysDW, ...userDW];
  for (let i = 0; i < allDW.length; i++) {
    const p     = allDW[i];
    const badge = document.getElementById(`dash-dw-badge-${i}`);
    const msg   = document.getElementById(`dash-dw-msg-${i}`);
    try {
      const res = await fetch("/api/dicomweb/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          base_url: p.base_url, auth_type: p.auth_type || "none",
          username: p.username || "", password: p.password || "", token: p.token || "",
        }),
      });
      const d = await res.json();
      if (badge) { badge.className = d.ok ? "badge-ok" : "badge-err"; badge.textContent = d.ok ? "OK" : "Fail"; }
      if (msg)   msg.textContent = d.message || (d.ok ? "" : d.error || "Failed");
    } catch (e) {
      if (badge) { badge.className = "badge-err"; badge.textContent = "Err"; }
      if (msg)   msg.textContent = String(e);
    }
  }
  btn.disabled = false;
  btn.textContent = i18n("dashboard.test_all_dw") || "Test All DICOMweb";
}

