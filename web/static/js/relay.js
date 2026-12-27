// relay.js — Anonymisation Relay tab: pipelines, lookup, quarantine, key list,
// pixel blackout rules (incl. drawing tool).
// Loaded as a plain script (shared global scope, no modules).

let _relay = { pipelines: [], defaults: null, isAdmin: false, editing: null, timer: null };
let _relayDraw = { item: null, natural: { w: 0, h: 0 }, existing: [], regions: [], drag: null };

/** i18n with an English fallback (i18n() returns the key when missing). */
function rt(key, fallback, kwargs) {
  let v = i18n("relay." + key, kwargs);
  if (v === "relay." + key) {
    v = fallback;
    if (kwargs) for (const [k, val] of Object.entries(kwargs)) v = v.split(`{${k}}`).join(val);
  }
  return v;
}

async function _relayFetch(url, opts = {}) {
  const res = await fetch(url, opts);
  let data = {};
  try { data = await res.json(); } catch { /* non-JSON */ }
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || data.message || res.statusText);
  }
  return data;
}

function _relayEsc(v) { return escapeHtml(v == null ? "" : String(v)); }

function _relayTime(iso) {
  if (!iso) return "";
  try { return new Date(iso).toLocaleString(); } catch { return iso; }
}

// ── Init / polling ─────────────────────────────────────────────────

async function relayInit() {
  await relayLoadPipelines();
  relayLoadQuarantine();
  relayLoadStudies();
  relayLoadRules();
  if (_relay.isAdmin) relayLoadRegistry();
  if (!_relay.timer) {
    _relay.timer = setInterval(() => {
      const panel = document.getElementById("tab-relay");
      if (!panel || !panel.classList.contains("active") || document.hidden) return;
      relayLoadPipelines(true);
      relayLoadQuarantine(true);
    }, 5000);
  }
}

async function relayLoadPipelines(quiet = false) {
  const box = document.getElementById("relay-pipelines");
  try {
    const data = await _relayFetch("/api/relay/pipelines");
    _relay.pipelines = data.pipelines || [];
    _relay.defaults = data.defaults;
    _relay.isAdmin = !!data.is_admin;
    document.querySelectorAll("#tab-relay .relay-admin, #relay-draw-modal .relay-admin").forEach(el => {
      el.style.display = _relay.isAdmin ? "" : "none";
    });
    const ret = document.getElementById("relay-retention");
    if (ret && document.activeElement !== ret) ret.value = (data.settings || {}).quarantine_retention_days || 14;
    const before = ["relay-studies-pipeline", "relay-reg-pipeline"].map(id => document.getElementById(id).value);
    _relayFillPipelineSelects();
    _relayRenderPipelines();
    const after = ["relay-studies-pipeline", "relay-reg-pipeline"].map(id => document.getElementById(id).value);
    // Refresh the dependent lists when their pipeline changed or got new data.
    const sig = id => {
      const p = _relay.pipelines.find(x => x.id === id) || {};
      const t = p.totals || {};
      return `${id}|${t.studies}|${t.instances_received}|${t.instances_sent}|${t.patients}`;
    };
    const sigs = after.map(sig);
    const prev = _relay.sigs || [];
    if (before[0] !== after[0] || sigs[0] !== prev[0]) relayLoadStudies();
    if (_relay.isAdmin && (before[1] !== after[1] || sigs[1] !== prev[1])) relayLoadRegistry();
    _relay.sigs = sigs;
  } catch (e) {
    if (!quiet) box.innerHTML = `<div style="color:#dc2626">${_relayEsc(e.message)}</div>`;
  }
}

function _relayFillPipelineSelects() {
  document.querySelectorAll(".relay-pipeline-select").forEach(sel => {
    const keep = sel.value;
    const onlyMode = sel.dataset.mode;
    const list = _relay.pipelines.filter(p => !onlyMode || p.mode === onlyMode);
    let html = sel.dataset.all ? `<option value="">${_relayEsc(rt("all_pipelines", "All pipelines"))}</option>` : "";
    html += list.map(p => `<option value="${_relayEsc(p.id)}">${_relayEsc(p.name)}</option>`).join("");
    if (!list.length && !sel.dataset.all) html = `<option value="">${_relayEsc(rt("no_pipelines_short", "(no pipelines)"))}</option>`;
    if (sel.innerHTML !== html) sel.innerHTML = html;
    if ([...sel.options].some(o => o.value === keep)) sel.value = keep;
  });
}

function _relayDestLabel(p) {
  const d = p.destination || {};
  if (d.mode === "preset") return _relayEsc(d.preset || "?");
  return _relayEsc(rt("dest_sender_short", "back to sender"));
}

function _relayRenderPipelines() {
  const box = document.getElementById("relay-pipelines");
  if (!_relay.pipelines.length) {
    box.innerHTML = `<p style="font-size:13px; color:#888">${_relayEsc(rt("no_pipelines",
      "No pipelines yet. An administrator can add one with “+ New pipeline”."))}</p>`;
    return;
  }
  const rows = _relay.pipelines.map(p => {
    const st = p.status || {};
    const s = st.stats || {};
    const q = st.queues || {};
    const t = p.totals || {};
    let dot, state;
    if (!p.enabled) { dot = "#9ca3af"; state = rt("disabled", "disabled"); }
    else if (st.listening) { dot = "#16a34a"; state = rt("listening", "listening"); }
    else { dot = "#dc2626"; state = st.listen_error ? rt("not_listening", "not listening") : rt("starting", "starting"); }
    const err = st.listen_error || (s.last_error_at && s.last_error ? `${_relayTime(s.last_error_at)}: ${s.last_error}` : "");
    const mode = p.mode === "anonymize" ? rt("mode_anon_short", "anonymise") : rt("mode_pseudo_short", "pseudonymise");
    const retry = st.retry_in ? ` · ${_relayEsc(rt("retry_in", "retry in {s}s", { s: st.retry_in }))}` : "";
    return `<tr>
      <td><b>${_relayEsc(p.name)}</b><div style="color:#888">${_relayEsc(mode)}${p.mode === "pseudonymize" && p.pseudonym.prefix ? " · " + _relayEsc(p.pseudonym.prefix) + "…" : ""}</div></td>
      <td class="nowrap"><span class="relay-dot" style="background:${dot}"></span>${_relayEsc(state)}
        <div style="font-family:monospace">${_relayEsc(p.ae_title)} : ${_relayEsc(p.port)}</div></td>
      <td>${_relayDestLabel(p)}</td>
      <td class="nowrap">${_relayEsc(rt("queue_line", "in {i} · out {o} · quarantine {q}",
          { i: q.incoming || 0, o: q.outgoing || 0, q: q.quarantine || 0 }))}${retry}</td>
      <td class="nowrap">${_relayEsc(rt("totals_line", "{s} studies · {n} sent", { s: t.studies || 0, n: t.instances_sent || 0 }))}
        <div style="color:#888">${s.last_sent ? _relayEsc(rt("last_sent", "last sent {t}", { t: _relayTime(s.last_sent) })) : ""}</div></td>
      <td style="color:#b45309; max-width:280px">${_relayEsc(err)}</td>
      <td class="nowrap">${_relay.isAdmin ? `
        <button class="btn" style="font-size:12px; padding:3px 10px" onclick="relayEdit('${_relayEsc(p.id)}')">${_relayEsc(rt("edit", "Edit"))}</button>
        <button class="btn" style="font-size:12px; padding:3px 10px" onclick="relayToggle('${_relayEsc(p.id)}')">${_relayEsc(p.enabled ? rt("disable", "Disable") : rt("enable", "Enable"))}</button>` : ""}</td>
    </tr>`;
  }).join("");
  box.innerHTML = `<table class="relay-table"><thead><tr>
    <th>${_relayEsc(rt("col_pipeline", "Pipeline"))}</th><th>${_relayEsc(rt("col_listen", "Send to (AE : port)"))}</th>
    <th>${_relayEsc(rt("col_destination", "Result goes to"))}</th><th>${_relayEsc(rt("col_queues", "Queues"))}</th>
    <th>${_relayEsc(rt("col_totals", "Totals"))}</th><th>${_relayEsc(rt("col_last_error", "Last problem"))}</th><th></th>
  </tr></thead><tbody>${rows}</tbody></table>`;
}

// ── Pipeline editor ────────────────────────────────────────────────

function _csv(v) { return (v || []).join(", "); }
function _uncsv(v) { return String(v || "").split(",").map(s => s.trim()).filter(Boolean); }

function relayEdit(id) {
  const p = id ? _relay.pipelines.find(x => x.id === id) : null;
  const d = JSON.parse(JSON.stringify(p || _relay.defaults || {}));
  if (!p) {
    // Suggest a free port above the local receiver's.
    const used = new Set(_relay.pipelines.map(x => Number(x.port)));
    let port = Number(((appConfig || {}).local_ae || {}).port || 11112) + 10;
    while (used.has(port)) port++;
    d.port = port;
    d.enabled = true;
  }
  _relay.editing = p ? p.id : null;
  const $ = id => document.getElementById(id);
  $("re-id").value = d.id || "";
  $("re-name").value = d.name || "";
  $("re-ae").value = d.ae_title || "";
  $("re-port").value = d.port || "";
  $("re-enabled").checked = !!d.enabled;
  $("re-allowed-aes").value = _csv(d.allowed_calling_aes);
  $("re-allowed-hosts").value = _csv(d.allowed_hosts);
  $("re-dest-mode").value = (d.destination || {}).mode || "sender";
  const presetSel = $("re-dest-preset");
  presetSel.innerHTML = ((appConfig || {}).remote_aes || []).map(ae =>
    `<option value="${_relayEsc(ae.name)}">${_relayEsc(ae.name)} (${_relayEsc(ae.ae_title)}@${_relayEsc(ae.host)}:${_relayEsc(ae.port)})</option>`).join("");
  presetSel.value = (d.destination || {}).preset || "";
  $("re-calling").value = d.calling_ae || "";
  $("re-mode").value = d.mode || "pseudonymize";
  $("re-prefix").value = (d.pseudonym || {}).prefix || "";
  $("re-digits").value = (d.pseudonym || {}).digits || 4;
  $("re-unknown").value = (d.pseudonym || {}).unknown_patient || "assign";
  $("re-anon-scope").value = (d.pseudonym || {}).anonymize_scope || "patient";
  $("re-accession").value = d.accession || "hash";
  $("re-lookup").value = d.lookup || "users";
  $("re-dates").value = d.dates || "remove";
  $("re-shift").value = d.date_shift_max_days || 365;
  const r = d.retain || {};
  $("re-r-safe").checked = !!r.safe_private;
  $("re-r-pat").checked = !!r.patient_characteristics;
  $("re-r-dev").checked = !!r.device_identity;
  $("re-r-inst").checked = !!r.institution_identity;
  $("re-r-uids").checked = !!r.uids;
  $("re-desc").checked = !!d.keep_descriptions;
  $("re-keep-tags").value = _csv(d.keep_tags);
  $("re-remove-tags").value = _csv(d.remove_tags);
  const f = d.filter || {};
  $("re-modalities").value = _csv(f.modalities);
  $("re-sr").value = f.sr || "drop";
  $("re-condition").value = f.condition || "";
  const px = d.pixel || {};
  $("re-px-enabled").checked = px.enabled !== false;
  $("re-px-unmatched").value = px.unmatched || "quarantine";
  const t = d.trial || {};
  $("re-t-pid").value = t.protocol_id || "";
  $("re-t-pname").value = t.protocol_name || "";
  $("re-t-sponsor").value = t.sponsor || "";
  $("re-t-sid").value = t.site_id || "";
  $("re-t-sname").value = t.site_name || "";
  $("relay-edit-delete").style.display = p ? "" : "none";
  $("relay-edit-title").textContent = p ? rt("edit_title_named", "Pipeline: {n}", { n: p.name }) : rt("new_title", "New relay pipeline");
  $("relay-edit-error").textContent = "";
  relayEditSync();
  $("relay-edit-modal").classList.add("open");
}

function relayEditSync() {
  const $ = id => document.getElementById(id);
  const pseudo = $("re-mode").value === "pseudonymize";
  document.querySelectorAll(".re-pseudo-only").forEach(el => el.style.display = pseudo ? "" : "none");
  document.querySelectorAll(".re-anon-only").forEach(el => el.style.display = pseudo ? "none" : "");
  $("re-dest-preset-wrap").style.display = $("re-dest-mode").value === "preset" ? "" : "none";
  $("re-shift-wrap").style.display = $("re-dates").value === "shift" ? "" : "none";
}

function relayCloseEdit() { document.getElementById("relay-edit-modal").classList.remove("open"); }

function _relayCollectEdit() {
  const $ = id => document.getElementById(id);
  return {
    id: $("re-id").value || undefined,
    name: $("re-name").value.trim(),
    enabled: $("re-enabled").checked,
    ae_title: $("re-ae").value.trim(),
    port: parseInt($("re-port").value, 10),
    allowed_calling_aes: _uncsv($("re-allowed-aes").value),
    allowed_hosts: _uncsv($("re-allowed-hosts").value),
    destination: { mode: $("re-dest-mode").value, preset: $("re-dest-preset").value || "" },
    calling_ae: $("re-calling").value.trim(),
    mode: $("re-mode").value,
    pseudonym: {
      prefix: $("re-prefix").value,
      digits: parseInt($("re-digits").value, 10) || 4,
      unknown_patient: $("re-unknown").value,
      anonymize_scope: $("re-anon-scope").value,
    },
    accession: $("re-accession").value,
    lookup: $("re-lookup").value,
    dates: $("re-dates").value,
    date_shift_max_days: parseInt($("re-shift").value, 10) || 365,
    retain: {
      safe_private: $("re-r-safe").checked,
      patient_characteristics: $("re-r-pat").checked,
      device_identity: $("re-r-dev").checked,
      institution_identity: $("re-r-inst").checked,
      uids: $("re-r-uids").checked,
    },
    keep_descriptions: $("re-desc").checked,
    keep_tags: _uncsv($("re-keep-tags").value),
    remove_tags: _uncsv($("re-remove-tags").value),
    filter: {
      modalities: _uncsv($("re-modalities").value).map(m => m.toUpperCase()),
      sr: $("re-sr").value,
      condition: $("re-condition").value.trim(),
    },
    pixel: {
      enabled: $("re-px-enabled").checked,
      unmatched: $("re-px-unmatched").value,
    },
    trial: {
      protocol_id: $("re-t-pid").value.trim(), protocol_name: $("re-t-pname").value.trim(),
      sponsor: $("re-t-sponsor").value.trim(), site_id: $("re-t-sid").value.trim(),
      site_name: $("re-t-sname").value.trim(),
    },
  };
}

async function relaySavePipeline() {
  const body = _relayCollectEdit();
  const errBox = document.getElementById("relay-edit-error");
  errBox.textContent = "";
  const prev = body.id ? _relay.pipelines.find(x => x.id === body.id) : null;
  if (prev && body.mode === "pseudonymize" && ((prev.totals || {}).patients || 0) > 0 &&
      (prev.pseudonym.prefix !== body.pseudonym.prefix || Number(prev.pseudonym.digits) !== body.pseudonym.digits)) {
    const ok = await _dialog({
      title: rt("format_change_title", "Study number format changed"),
      message: rt("format_change_msg", "{n} patient(s) already have a study number in the old format; they keep it. Only new patients get the new format. Continue?", { n: prev.totals.patients }),
      buttons: [{ text: i18n("common.cancel"), value: false }, { text: i18n("common.save"), value: true, className: "primary" }],
    });
    if (!ok) return;
  }
  if (body.retain.uids || body.dates === "keep" || body.keep_descriptions || body.pixel.unmatched === "forward") {
    // Keep the user aware of choices that weaken de-identification.
    const risky = [];
    if (body.retain.uids) risky.push(rt("w_uids", "original UIDs are kept"));
    if (body.dates === "keep") risky.push(rt("w_dates", "real dates are kept"));
    if (body.keep_descriptions) risky.push(rt("w_desc", "descriptions may contain names"));
    if (body.pixel.unmatched === "forward") risky.push(rt("w_px", "images with possible burned-in data are sent without blackout"));
    const ok = await _dialog({
      title: rt("confirm_risky_title", "Weaker de-identification"),
      message: rt("confirm_risky", "This pipeline is configured so that: {list}. Save anyway?", { list: risky.join("; ") }),
      buttons: [{ text: i18n("common.cancel"), value: false }, { text: i18n("common.save"), value: true, className: "primary" }],
    });
    if (!ok) return;
  }
  try {
    const data = await _relayFetch("/api/relay/pipelines", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    relayCloseEdit();
    if (data.warning) toast(data.warning, "err", 8000);
    else toast(rt("saved", "Pipeline saved"), "ok");
    await relayLoadPipelines();
  } catch (e) {
    errBox.textContent = e.message;
  }
}

async function relayToggle(id) {
  const p = _relay.pipelines.find(x => x.id === id);
  if (!p) return;
  const body = JSON.parse(JSON.stringify(p));
  delete body.status; delete body.totals;
  body.enabled = !p.enabled;
  try {
    await _relayFetch("/api/relay/pipelines", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    await relayLoadPipelines();
  } catch (e) { toast(e.message, "err"); }
}

async function relayDeletePipeline() {
  const id = document.getElementById("re-id").value;
  if (!id) return;
  const ok = await _dialog({
    title: rt("delete_title", "Delete pipeline"),
    message: rt("delete_confirm", "Stop and delete this pipeline? Its key list stays in the key store, so study numbers can still be looked up."),
    buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("delete", "Delete"), value: true, className: "danger" }],
  });
  if (!ok) return;
  try {
    await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(id)}`, { method: "DELETE" });
    relayCloseEdit();
    await relayLoadPipelines();
  } catch (e) { toast(e.message, "err"); }
}

async function relaySaveSettings() {
  try {
    await _relayFetch("/api/relay/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ quarantine_retention_days: parseInt(document.getElementById("relay-retention").value, 10) }),
    });
    toast(rt("settings_saved", "Relay settings saved"), "ok");
  } catch (e) { toast(e.message, "err"); }
}

// ── Lookup ─────────────────────────────────────────────────────────

function relayLookupValue(v) {
  document.getElementById("relay-lookup-q").value = v;
  document.getElementById("relay-lookup-pipeline").value = document.getElementById("relay-studies-pipeline").value;
  document.getElementById("relay-lookup-q").scrollIntoView({ behavior: "smooth", block: "center" });
  relayLookup();
}

async function relayLookup() {
  const q = document.getElementById("relay-lookup-q").value.trim();
  const pid = document.getElementById("relay-lookup-pipeline").value;
  const box = document.getElementById("relay-lookup-result");
  if (!q) return;
  box.textContent = rt("searching", "Searching…");
  try {
    const data = await _relayFetch(`/api/relay/lookup?q=${encodeURIComponent(q)}&pipeline=${encodeURIComponent(pid)}`);
    const pats = data.patients || [], studies = data.studies || [];
    if (!pats.length && !studies.length) {
      box.innerHTML = `<p style="font-size:13px; color:#888">${_relayEsc(rt("no_match",
        "No match. Lookups need the exact value; anonymised pipelines keep no key list."))}</p>`;
      return;
    }
    let html = "";
    if (pats.length) {
      html += `<table class="relay-table"><thead><tr><th>${_relayEsc(rt("col_pipeline", "Pipeline"))}</th>
        <th>${_relayEsc(rt("study_number", "Study number"))}</th><th>${_relayEsc(rt("original_id", "Original patient ID"))}</th>
        <th>${_relayEsc(rt("col_name", "Name"))}</th><th>${_relayEsc(rt("col_birth", "Birth date"))}</th>
        <th>${_relayEsc(rt("col_since", "Registered"))}</th></tr></thead><tbody>` +
        pats.map(p => `<tr><td>${_relayEsc(p.pipeline_name)}</td><td><b>${_relayEsc(p.pseudo_id)}</b></td>
          <td><b>${_relayEsc(p.original_id)}</b></td><td>${_relayEsc(p.original_name)}</td>
          <td>${_relayEsc(p.birth_date)}</td><td>${_relayEsc(_relayTime(p.created))} (${_relayEsc(p.source)})</td></tr>`).join("") +
        "</tbody></table>";
    }
    if (studies.length) {
      html += `<table class="relay-table" style="margin-top:10px"><thead><tr><th>${_relayEsc(rt("col_pipeline", "Pipeline"))}</th>
        <th>${_relayEsc(rt("study_number", "Study number"))}</th><th>${_relayEsc(rt("col_orig_acc", "Original accession"))}</th>
        <th>${_relayEsc(rt("col_new_acc", "New accession"))}</th><th>${_relayEsc(rt("col_study_date", "Study date"))}</th>
        <th>${_relayEsc(rt("col_description", "Description"))}</th><th>${_relayEsc(rt("col_modalities", "Modalities"))}</th>
        <th>${_relayEsc(rt("col_instances", "Sent / received"))}</th><th>${_relayEsc(rt("col_uids", "Study UID (original → new)"))}</th></tr></thead><tbody>` +
        studies.map(s => `<tr><td>${_relayEsc(s.pipeline_name)}</td><td>${_relayEsc(s.pseudo_patient_id)}</td>
          <td>${_relayEsc(s.original_accession || "—")}</td><td>${_relayEsc(s.pseudo_accession)}</td>
          <td>${_relayEsc(s.study_date || "")}</td><td>${_relayEsc(s.study_description || "")}</td><td>${_relayEsc(s.modalities)}</td>
          <td>${_relayEsc(s.sent)} / ${_relayEsc(s.received)}</td>
          <td style="font-family:monospace; font-size:11px">${_relayEsc(s.original_study_uid || "—")}<br>→ ${_relayEsc(s.pseudo_study_uid)}</td></tr>`).join("") +
        "</tbody></table>";
    }
    box.innerHTML = html;
  } catch (e) {
    box.innerHTML = `<div style="color:#dc2626">${_relayEsc(e.message)}</div>`;
  }
}

// ── Quarantine ─────────────────────────────────────────────────────

let _relayQuarantine = [];

async function relayLoadQuarantine(quiet = false) {
  const pid = document.getElementById("relay-q-pipeline").value;
  const box = document.getElementById("relay-quarantine");
  try {
    const data = await _relayFetch(`/api/relay/quarantine?pipeline=${encodeURIComponent(pid)}`);
    _relayQuarantine = data.items || [];
    const cnt = document.getElementById("relay-q-count");
    cnt.textContent = data.total || 0;
    cnt.className = data.total ? "badge-err" : "badge-pending";
    if (!_relayQuarantine.length) {
      box.innerHTML = `<p style="font-size:13px; color:#888">${_relayEsc(rt("quarantine_empty", "Nothing in quarantine."))}</p>`;
      return;
    }
    box.innerHTML = `<table class="relay-table"><thead><tr>
      <th>${_relayEsc(rt("col_when", "When"))}</th><th>${_relayEsc(rt("col_pipeline", "Pipeline"))}</th>
      <th>${_relayEsc(rt("col_reason", "Reason"))}</th><th>${_relayEsc(rt("col_device", "Image"))}</th>
      <th>${_relayEsc(rt("col_from", "From"))}</th><th></th></tr></thead><tbody>` +
      _relayQuarantine.map((q, i) => {
        const pixelStage = q.stage === "pixel" || q.stage === "pixel_error";
        const dims = q.Rows ? ` ${q.Columns}×${q.Rows}` : "";
        return `<tr>
          <td class="nowrap">${_relayEsc(_relayTime(q.quarantined))}</td>
          <td>${_relayEsc(q.pipeline_name)}</td>
          <td><b>${_relayEsc(_relayStage(q))}</b><div style="color:#888">${_relayEsc(q.reason)}</div></td>
          <td>${_relayEsc([q.Modality, q.Manufacturer, q.ManufacturerModelName].filter(Boolean).join(" · "))}${_relayEsc(dims)}
            <div style="color:#888">${_relayEsc(q.SeriesDescription || "")}</div></td>
          <td class="nowrap">${_relayEsc(q.calling_ae || "")}</td>
          <td class="nowrap">
            ${q.stage === "patient" && _relay.isAdmin ? `<button class="btn primary" style="font-size:12px; padding:3px 10px" onclick="relayRegisterFromQuarantine(${i})">${_relayEsc(rt("register_release", "Register & release"))}</button>` : ""}
            ${pixelStage ? `<button class="btn primary" style="font-size:12px; padding:3px 10px" onclick="relayOpenDrawForItem(${i})">${_relayEsc(rt("view_draw", "View / add rule"))}</button>` : ""}
            <button class="btn" style="font-size:12px; padding:3px 10px" onclick="relayRelease(${i}, false)">${_relayEsc(rt("release", "Release (re-check)"))}</button>
            ${_relay.isAdmin ? `<button class="btn danger" style="font-size:12px; padding:3px 10px" onclick="relayDeleteQuarantined(${i})">${_relayEsc(rt("delete", "Delete"))}</button>` : ""}
          </td></tr>`;
      }).join("") + "</tbody></table>";
  } catch (e) {
    if (!quiet) box.innerHTML = `<div style="color:#dc2626">${_relayEsc(e.message)}</div>`;
  }
}

function _relayStage(q) {
  return rt("stage_" + q.stage, q.stage_label || q.stage);
}

function _relayOutcomeText(outcome) {
  return ({
    queued: rt("out_queued", "Released — being sent"),
    quarantined: rt("out_quarantined", "Still not safe to send — back in quarantine"),
    dropped: rt("out_dropped", "Skipped by the pipeline's filter"),
  })[outcome] || outcome;
}

async function relayRelease(i, force) {
  const q = _relayQuarantine[i];
  if (!q) return;
  return _relayReleaseItem(q, force);
}

async function _relayReleaseItem(q, force) {
  if (force) {
    const ok = await _dialog({
      title: rt("force_title", "Send without blackout"),
      message: rt("force_confirm", "The image is sent with its pixels unchanged. Only do this when you have checked that it holds no patient data. This is recorded in the audit log."),
      buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("force_btn", "Send unchanged"), value: true, className: "danger" }],
    });
    if (!ok) return null;
  }
  try {
    const data = await _relayFetch(`/api/relay/quarantine/${encodeURIComponent(q.pipeline_id)}/${encodeURIComponent(q.id)}/release`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ force_pixels: !!force }),
    });
    toast(_relayOutcomeText(data.outcome), data.outcome === "queued" ? "ok" : "warn", 6000);
    relayLoadQuarantine();
    relayLoadPipelines(true);
    return data.outcome;
  } catch (e) { toast(e.message, "err"); return null; }
}

async function relayReleaseAll() {
  const pid = document.getElementById("relay-q-pipeline").value;
  try {
    const data = await _relayFetch("/api/relay/quarantine/release-all", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pipeline: pid }),
    });
    const o = data.outcomes || {};
    toast(rt("release_all_done", "Released: {q} · still in quarantine: {k} · skipped: {d}",
      { q: o.queued || 0, k: o.quarantined || 0, d: o.dropped || 0 }), "ok", 7000);
    relayLoadQuarantine();
  } catch (e) { toast(e.message, "err"); }
}

async function relayRegisterFromQuarantine(i) {
  const q = _relayQuarantine[i];
  if (!q) return;
  const base = `/api/relay/quarantine/${encodeURIComponent(q.pipeline_id)}/${encodeURIComponent(q.id)}`;
  try {
    const info = await _relayFetch(base + "/patient");
    const value = await _dialog({
      title: rt("register_title", "Register patient"),
      message: rt("register_msg", "Patient {id} ({name}) is not in the key list of {p}. Enter a study number, or leave it empty to assign the next one. All quarantined studies of this patient are released afterwards.",
        { id: info.patient_id, name: info.patient_name || "?", p: q.pipeline_name }),
      input: { placeholder: rt("register_placeholder", "empty = next number"), defaultValue: "" },
      buttons: [{ text: i18n("common.cancel"), value: null }, { text: rt("register_release", "Register & release"), value: "__input__", className: "primary" }],
    });
    if (value === null || value === undefined) return;
    const data = await _relayFetch(base + "/register", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pseudo_id: String(value).trim() }),
    });
    const o = data.outcomes || {};
    toast(rt("register_done", "Registered as {p} · released: {q} · still in quarantine: {k}",
      { p: data.pseudo_id, q: o.queued || 0, k: o.quarantined || 0 }), "ok", 8000);
    relayLoadQuarantine();
    relayLoadRegistry();
  } catch (e) { toast(e.message, "err", 8000); }
}

async function relayDeleteQuarantined(i) {
  const q = _relayQuarantine[i];
  if (!q) return;
  const ok = await _dialog({
    title: rt("delete_q_title", "Delete from quarantine"),
    message: rt("delete_q_confirm", "Delete this instance? It will not be sent."),
    buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("delete", "Delete"), value: true, className: "danger" }],
  });
  if (!ok) return;
  try {
    await _relayFetch(`/api/relay/quarantine/${encodeURIComponent(q.pipeline_id)}/${encodeURIComponent(q.id)}`, { method: "DELETE" });
    relayLoadQuarantine();
  } catch (e) { toast(e.message, "err"); }
}

// ── Recent studies ─────────────────────────────────────────────────

async function relayLoadStudies() {
  const pid = document.getElementById("relay-studies-pipeline").value;
  const box = document.getElementById("relay-studies");
  if (!pid) { box.innerHTML = ""; return; }
  try {
    const data = await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(pid)}/studies`);
    const rows = data.studies || [];
    if (!rows.length) {
      box.innerHTML = `<p style="font-size:13px; color:#888">${_relayEsc(rt("no_studies", "No studies processed yet."))}</p>`;
      return;
    }
    box.innerHTML = `<table class="relay-table"><thead><tr><th>${_relayEsc(rt("col_last", "Last activity"))}</th>
      <th>${_relayEsc(rt("study_number", "Study number"))}</th><th>${_relayEsc(rt("col_new_acc", "New accession"))}</th>
      <th>${_relayEsc(rt("col_modalities", "Modalities"))}</th><th>${_relayEsc(rt("col_instances", "Sent / received"))}</th>
      <th>${_relayEsc(rt("col_new_uid", "New study UID"))}</th></tr></thead><tbody>` +
      rows.map(s => {
        const done = s.sent >= s.received;
        return `<tr><td class="nowrap">${_relayEsc(_relayTime(s.last_seen))}</td>
          <td><a href="#" data-v="${_relayEsc(s.pseudo_patient_id)}" onclick="relayLookupValue(this.dataset.v);return false"
                 title="${_relayEsc(rt("lookup", "Look up original patient"))}"><b>${_relayEsc(s.pseudo_patient_id)}</b></a></td>
          <td>${_relayEsc(s.pseudo_accession)}</td>
          <td>${_relayEsc(s.modalities)}</td>
          <td><span class="${done ? "badge-ok" : "badge-pending"}">${_relayEsc(s.sent)} / ${_relayEsc(s.received)}</span></td>
          <td style="font-family:monospace; font-size:11px">${_relayEsc(s.pseudo_study_uid)}</td></tr>`;
      }).join("") + "</tbody></table>";
  } catch (e) {
    box.innerHTML = `<div style="color:#dc2626">${_relayEsc(e.message)}</div>`;
  }
}

// ── Key list (registry) ────────────────────────────────────────────

let _relayReg = { offset: 0, rows: [], total: 0, pid: "", search: "", editing: null };
const _RELAY_REG_PAGE = 100;

async function relayLoadRegistry(offset) {
  const pid = document.getElementById("relay-reg-pipeline").value;
  const box = document.getElementById("relay-registry");
  const pager = document.getElementById("relay-reg-pager");
  if (!pid) {
    box.innerHTML = `<p style="font-size:13px; color:#888">${_relayEsc(rt("no_pseudo_pipelines", "No pseudonymisation pipelines."))}</p>`;
    pager.innerHTML = "";
    return;
  }
  const search = document.getElementById("relay-reg-search").value.trim();
  // A new pipeline or filter starts at the first page.
  if (offset === undefined) offset = (pid === _relayReg.pid && search === _relayReg.search) ? _relayReg.offset : 0;
  try {
    const data = await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(pid)}/patients?search=${encodeURIComponent(search)}&offset=${offset}`);
    const rows = data.patients || [];
    _relayReg = { ..._relayReg, offset, rows, total: data.total, pid, search };
    box.innerHTML = rows.length ? `<table class="relay-table"><thead><tr><th>${_relayEsc(rt("study_number", "Study number"))}</th>
        <th>${_relayEsc(rt("original_id", "Original patient ID"))}</th><th>${_relayEsc(rt("col_name", "Name"))}</th>
        <th>${_relayEsc(rt("col_birth", "Birth date"))}</th><th>${_relayEsc(rt("col_studies", "Studies"))}</th>
        <th>${_relayEsc(rt("col_since", "Registered"))}</th><th></th></tr></thead><tbody>` +
        rows.map((p, i) => `<tr><td><b>${_relayEsc(p.pseudo_id)}</b></td><td>${_relayEsc(p.original_id)}</td>
          <td>${_relayEsc(p.original_name)}</td><td>${_relayEsc(p.birth_date)}</td><td>${_relayEsc(p.studies)}</td>
          <td>${_relayEsc(_relayTime(p.created))} (${_relayEsc(p.source)})</td>
          <td class="nowrap"><button class="btn" style="font-size:12px; padding:3px 10px" onclick="relayRegEdit(${i})">${_relayEsc(rt("edit", "Edit"))}</button></td></tr>`).join("") +
        "</tbody></table>" : `<p style="font-size:13px; color:#888">${_relayEsc(rt("registry_empty", "No patients in the key list."))}</p>`;
    const from = data.total ? offset + 1 : 0, to = offset + rows.length;
    pager.innerHTML = `<span>${_relayEsc(rt("registry_range", "{a}–{b} of {n}", { a: from, b: to, n: data.total }))}</span>` +
      (offset > 0 ? `<button class="btn" style="font-size:12px; padding:2px 10px" onclick="relayLoadRegistry(${Math.max(0, offset - _RELAY_REG_PAGE)})">‹ ${_relayEsc(rt("prev", "Previous"))}</button>` : "") +
      (to < data.total ? `<button class="btn" style="font-size:12px; padding:2px 10px" onclick="relayLoadRegistry(${offset + _RELAY_REG_PAGE})">${_relayEsc(rt("next", "Next"))} ›</button>` : "");
  } catch (e) {
    box.innerHTML = `<div style="color:#dc2626">${_relayEsc(e.message)}</div>`;
    pager.innerHTML = "";
  }
}

function relayRegEdit(i) {
  const p = _relayReg.rows[i];
  if (!p) return;
  _relayReg.editing = p;
  document.getElementById("relay-reg-e-orig").value = p.original_id;
  document.getElementById("relay-reg-e-pseudo").value = p.pseudo_id;
  document.getElementById("relay-reg-e-name").value = p.original_name || "";
  document.getElementById("relay-reg-e-error").textContent = "";
  document.getElementById("relay-reg-e-warn").textContent = p.studies
    ? rt("reg_sent_warn", "{n} study/studies were already sent under {p}. Changes only affect lookups and future studies; what was sent keeps the old values.", { n: p.studies, p: p.pseudo_id })
    : "";
  document.getElementById("relay-reg-modal").classList.add("open");
}

function relayRegClose() { document.getElementById("relay-reg-modal").classList.remove("open"); }

async function relayRegSave() {
  const p = _relayReg.editing;
  if (!p) return;
  const body = {
    original_id: p.original_id,
    new_original_id: document.getElementById("relay-reg-e-orig").value.trim(),
    pseudo_id: document.getElementById("relay-reg-e-pseudo").value.trim(),
    name: document.getElementById("relay-reg-e-name").value.trim(),
  };
  if (p.studies && body.pseudo_id !== p.pseudo_id) {
    const ok = await _dialog({
      title: rt("reg_change_title", "Change study number"),
      message: rt("reg_change_msg", "Studies already sent as {old} stay {old} in the PACS. New studies of this patient will get {new}. Continue?", { old: p.pseudo_id, new: body.pseudo_id }),
      buttons: [{ text: i18n("common.cancel"), value: false }, { text: i18n("common.save"), value: true, className: "primary" }],
    });
    if (!ok) return;
  }
  try {
    await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(_relayReg.pid)}/patients/update`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    relayRegClose();
    toast(rt("reg_saved", "Key list entry saved"), "ok");
    relayLoadRegistry();
  } catch (e) {
    document.getElementById("relay-reg-e-error").textContent = e.message;
  }
}

async function relayRegDelete() {
  const p = _relayReg.editing;
  if (!p) return;
  const msg = p.studies
    ? rt("reg_delete_sent", "{n} study/studies were already sent as {p}. After deleting, this patient can no longer be traced back through {p}, and a new study of this patient gets a new number. Delete anyway?", { n: p.studies, p: p.pseudo_id })
    : rt("reg_delete_msg", "Delete {p} ({o}) from the key list?", { p: p.pseudo_id, o: p.original_id });
  const ok = await _dialog({
    title: rt("reg_delete_title", "Delete from key list"), message: msg,
    buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("delete", "Delete"), value: true, className: "danger" }],
  });
  if (!ok) return;
  try {
    await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(_relayReg.pid)}/patients/delete`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ original_id: p.original_id }),
    });
    relayRegClose();
    toast(rt("reg_deleted", "Removed from the key list"), "ok");
    relayLoadRegistry();
  } catch (e) {
    document.getElementById("relay-reg-e-error").textContent = e.message;
  }
}

async function relayRegisterPatient() {
  const pid = document.getElementById("relay-reg-pipeline").value;
  const orig = document.getElementById("relay-reg-orig").value.trim();
  const pseudo = document.getElementById("relay-reg-pseudo").value.trim();
  const name = document.getElementById("relay-reg-name").value.trim();
  if (!pid || !orig) { toast(rt("reg_need_id", "Enter the original patient ID."), "warn"); return; }
  try {
    const data = await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(pid)}/patients`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ original_id: orig, pseudo_id: pseudo, name }),
    });
    toast(rt("registered", "Registered as {p}", { p: data.pseudo_id }), "ok");
    ["relay-reg-orig", "relay-reg-pseudo", "relay-reg-name"].forEach(id => document.getElementById(id).value = "");
    relayLoadRegistry();
  } catch (e) { toast(e.message, "err"); }
}

async function relayImportRegistry(input) {
  const pid = document.getElementById("relay-reg-pipeline").value;
  const file = input.files[0];
  input.value = "";
  if (!pid || !file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const data = await _relayFetch(`/api/relay/pipelines/${encodeURIComponent(pid)}/patients/import`, { method: "POST", body: fd });
    let msg = rt("import_done", "Imported: {a} new, {e} already present", { a: data.added, e: data.existing });
    if (data.errors && data.errors.length) msg += " — " + data.errors.slice(0, 5).join("; ");
    toast(msg, data.errors && data.errors.length ? "warn" : "ok", 9000);
    relayLoadRegistry();
  } catch (e) { toast(e.message, "err"); }
}

function relayExportRegistry() {
  const pid = document.getElementById("relay-reg-pipeline").value;
  if (pid) window.location = `/api/relay/pipelines/${encodeURIComponent(pid)}/patients/export`;
}

// ── Blackout rules ─────────────────────────────────────────────────
// One rules file holds the standard (RSNA CTP) rules and the site's own
// rules. The UI edits the list; every change saves the whole list.

let _relayRules = { rules: [], data: null, editing: null, mode: "builder", hit: null };

const _RR_ATTRS = ["Modality", "Manufacturer", "ManufacturerModelName", "Rows", "Columns",
  "SeriesDescription", "ImageType", "BurnedInAnnotation", "StationName", "SOPClassUID",
  "PhotometricInterpretation", "BodyPartExamined"];
const _RR_METHODS = ["equals", "equalsIgnoreCase", "contains", "containsIgnoreCase",
  "startsWith", "startsWithIgnoreCase", "endsWith", "endsWithIgnoreCase", "matches",
  "isLessThan", "isGreaterThan", "isBlank", "exists"];
const _RR_NOARG = new Set(["isBlank", "exists"]);

async function relayLoadRules() {
  try {
    const data = await _relayFetch("/api/relay/pixel-rules");
    _relayRules.data = data;
    _relayRules.rules = data.rules || [];
    const off = _relayRules.rules.filter(r => !r.enabled).length;
    const mod = data.modified ? new Date(data.modified * 1000).toLocaleString() : "";
    document.getElementById("relay-rules-file").innerHTML =
      `${_relayEsc(rt("rules_file_line", "{n} rules ({off} switched off) · {s} of {t} standard rules unchanged",
        { n: _relayRules.rules.length, off, s: _relayRules.rules.filter(r => r.standard).length, t: data.standard_total }))}` +
      `<br>${_relayEsc(rt("rules_stored", "Stored in"))} <code>${_relayEsc(data.path)}</code>${mod ? " · " + _relayEsc(mod) : ""}`;
    const rb = document.getElementById("relay-rules-restore-missing");
    rb.textContent = rt("rules_restore_missing", "Restore missing standard rules ({n})", { n: data.standard_missing });
    rb.disabled = !data.standard_missing;
    const sel = document.getElementById("relay-rules-cat");
    const keep = sel.value;
    sel.innerHTML = `<option value="">${_relayEsc(rt("rules_all_categories", "All categories"))}</option>` +
      `<option value="__off">${_relayEsc(rt("rules_only_off", "Switched off"))}</option>` +
      `<option value="__own">${_relayEsc(rt("rules_only_own", "Own / changed rules"))}</option>` +
      (data.categories || []).map(c => `<option value="${_relayEsc(c)}">${_relayEsc(c)}</option>`).join("");
    if ([...sel.options].some(o => o.value === keep)) sel.value = keep;
    document.getElementById("rr-categories").innerHTML =
      (data.categories || []).map(c => `<option value="${_relayEsc(c)}">`).join("");
    relayRenderRules();
  } catch (e) {
    document.getElementById("relay-rules-table").innerHTML = `<div style="color:#dc2626">${_relayEsc(e.message)}</div>`;
  }
}

function relayRenderRules() {
  const box = document.getElementById("relay-rules-table");
  const q = document.getElementById("relay-rules-search").value.trim().toLowerCase();
  const cat = document.getElementById("relay-rules-cat").value;
  const admin = _relay.isAdmin;
  const rows = _relayRules.rules.map((r, i) => ({ r, i })).filter(({ r }) => {
    if (cat === "__off" && r.enabled) return false;
    if (cat === "__own" && r.standard) return false;
    if (cat && !cat.startsWith("__") && r.category !== cat) return false;
    if (q && !(`${r.name} ${r.condition} ${r.category} ${r.note}`.toLowerCase().includes(q))) return false;
    return true;
  });
  if (!rows.length) {
    box.innerHTML = `<p style="font-size:13px; color:#888">${_relayEsc(rt("rules_none", "No rules match this filter."))}</p>`;
    return;
  }
  const last = _relayRules.rules.length - 1;
  box.innerHTML = `<table class="relay-table"><thead><tr><th>#</th>
    <th title="${_relayEsc(rt("rule_enabled", "Rule is active"))}">${_relayEsc(rt("rules_col_on", "On"))}</th>
    <th>${_relayEsc(rt("rule_name", "Rule name"))}</th><th>${_relayEsc(rt("rules_col_condition", "Applies when"))}</th>
    <th>${_relayEsc(rt("rules_col_regions", "Regions"))}</th><th></th></tr></thead><tbody>` +
    rows.map(({ r, i }) => `<tr class="${r.enabled ? "" : "relay-rule-off"} ${_relayRules.hit === i ? "relay-rule-hit" : ""}" id="relay-rule-row-${i}">
      <td class="nowrap">${i + 1}</td>
      <td><input type="checkbox" style="width:auto" ${r.enabled ? "checked" : ""} ${admin ? "" : "disabled"} onchange="relayRuleToggle(${i}, this.checked)"></td>
      <td><b>${_relayEsc(r.name)}</b>
        ${r.category ? `<span class="relay-badge">${_relayEsc(r.category)}</span>` : ""}
        ${r.standard ? `<span class="relay-badge std" title="${_relayEsc(rt("rules_std_title", "Unchanged rule from the RSNA CTP library"))}">CTP</span>` : ""}
        ${r.note ? `<div style="color:#888; font-size:11px">${_relayEsc(r.note)}</div>` : ""}</td>
      <td class="relay-cond">${_relayEsc(r.condition)}</td>
      <td class="nowrap" style="font-family:monospace; font-size:11px">${r.regions.map(g => `(${g.join(",")})`).join("<br>")}</td>
      <td class="nowrap">
        <button class="btn relay-iconbtn" onclick="relayRuleEdit(${i})">${_relayEsc(admin ? rt("edit", "Edit") : rt("view", "View"))}</button>
        ${admin ? `<button class="btn relay-iconbtn" title="${_relayEsc(rt("rules_up", "Move up (checked earlier)"))}" ${i === 0 ? "disabled" : ""} onclick="relayRuleMove(${i}, -1)">↑</button>
        <button class="btn relay-iconbtn" title="${_relayEsc(rt("rules_down", "Move down"))}" ${i === last ? "disabled" : ""} onclick="relayRuleMove(${i}, 1)">↓</button>` : ""}
      </td></tr>`).join("") + "</tbody></table>";
}

function _relayRulePayload(r) {
  return { name: r.name, category: r.category || "", enabled: !!r.enabled, note: r.note || "",
           condition: r.condition, regions: r.regions };
}

async function _relaySaveRuleList(rules, okMsg) {
  const st = document.getElementById("relay-rules-status");
  try {
    await _relayFetch("/api/relay/pixel-rules", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rules: rules.map(_relayRulePayload) }),
    });
    if (okMsg) toast(okMsg, "ok");
    st.textContent = "";
    await relayLoadRules();
    return true;
  } catch (e) {
    toast(e.message, "err", 9000);
    await relayLoadRules();
    return false;
  }
}

function relayRuleToggle(i, on) {
  const rules = _relayRules.rules.map(r => ({ ...r }));
  rules[i].enabled = on;
  _relaySaveRuleList(rules, on ? rt("rule_switched_on", "Rule switched on") : rt("rule_switched_off", "Rule switched off"));
}

function relayRuleMove(i, d) {
  const rules = _relayRules.rules.map(r => ({ ...r }));
  const j = i + d;
  if (j < 0 || j >= rules.length) return;
  [rules[i], rules[j]] = [rules[j], rules[i]];
  _relaySaveRuleList(rules, null);
}

async function relayRulesRestore(mode) {
  document.querySelectorAll(".relay-menu").forEach(m => m.removeAttribute("open"));
  if (mode === "missing") {
    const names = (_relayRules.data || {}).standard_missing_names || [];
    if (!names.length) return;
    const ok = await _dialog({
      title: rt("rules_restore_title", "Restore standard rules"),
      message: rt("rules_restore_msg", "These standard rules are not in the list in their original form (deleted, or changed by you). They are added at the bottom:\n\n{list}", { list: names.map(n => "• " + n).join("\n") }),
      buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("rules_restore_btn", "Add"), value: true, className: "primary" }],
    });
    if (!ok) return;
  }
  if (mode === "reset") {
    const ok = await _dialog({
      title: rt("rules_reset_title", "Reset blackout rules"),
      message: rt("rules_reset_msg", "Replace ALL rules — including your own and your changes — with the standard RSNA CTP rules? Download the rules file first if you may need them again."),
      buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("rules_reset_btn", "Reset"), value: true, className: "danger" }],
    });
    if (!ok) return;
  }
  try {
    const data = await _relayFetch("/api/relay/pixel-rules/restore", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mode }),
    });
    toast(rt("rules_restored", "{n} standard rule(s) added", { n: data.added }), "ok");
    relayLoadRules();
  } catch (e) { toast(e.message, "err"); }
}

async function relayRulesImport(input) {
  const file = input.files[0];
  input.value = "";
  document.querySelectorAll(".relay-menu").forEach(m => m.removeAttribute("open"));
  if (!file) return;
  const mode = await _dialog({
    title: rt("rules_import_title", "Import pixel script"),
    message: rt("rules_import_msg", "Add the rules from {f} that are not in the list yet (they go on top), or replace all rules with the file?", { f: file.name }),
    buttons: [{ text: i18n("common.cancel"), value: null },
              { text: rt("rules_import_replace", "Replace all"), value: "replace", className: "danger" },
              { text: rt("rules_import_merge", "Add new rules"), value: "merge", className: "primary" }],
  });
  if (!mode) return;
  const fd = new FormData();
  fd.append("file", file);
  fd.append("mode", mode);
  try {
    const data = await _relayFetch("/api/relay/pixel-rules/import", { method: "POST", body: fd });
    toast(rt("rules_imported", "{a} rule(s) added ({n} in the file)", { a: data.added, n: data.in_file }), "ok", 7000);
    relayLoadRules();
  } catch (e) { toast(e.message, "err", 9000); }
}

function relayRulesTextOpen() {
  document.querySelectorAll(".relay-menu").forEach(m => m.removeAttribute("open"));
  const ta = document.getElementById("relay-rules-text-area");
  ta.value = (_relayRules.data || {}).text || "";
  ta.readOnly = !_relay.isAdmin;
  document.getElementById("relay-rules-text-error").textContent = "";
  document.getElementById("relay-rules-text-modal").classList.add("open");
}

function relayRulesTextClose() { document.getElementById("relay-rules-text-modal").classList.remove("open"); }

async function relayRulesTextSave() {
  try {
    const data = await _relayFetch("/api/relay/pixel-rules", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: document.getElementById("relay-rules-text-area").value }),
    });
    relayRulesTextClose();
    toast(rt("rules_saved_n", "Saved — {n} rule(s)", { n: data.count }), "ok");
    relayLoadRules();
  } catch (e) {
    document.getElementById("relay-rules-text-error").textContent = e.message;
  }
}

// ── Rule editor ────────────────────────────────────────────────────

function relayRuleEdit(i) {
  const r = i === null ? { name: "", category: "Site", enabled: true, note: "", condition: "", regions: [] }
                       : JSON.parse(JSON.stringify(_relayRules.rules[i]));
  _relayRules.editing = { index: i, rule: r };
  document.getElementById("rr-name").value = r.name;
  document.getElementById("rr-category").value = r.category || "";
  document.getElementById("rr-enabled").checked = r.enabled !== false;
  document.getElementById("rr-note").value = r.note || "";
  document.getElementById("rr-condition").value = r.condition || "";
  document.getElementById("rr-error").textContent = "";
  document.getElementById("rr-sample-result").textContent = "";
  document.getElementById("rr-delete").style.display = (i !== null && _relay.isAdmin) ? "" : "none";
  document.getElementById("relay-rule-title").textContent = i === null
    ? rt("rule_new_title", "New blackout rule")
    : rt("rule_edit_title_n", "Blackout rule #{n}", { n: i + 1 });
  _relayRenderRegions(r.regions);
  // Simple mode when the condition is a plain AND of single tests.
  const terms = _relayParseTerms(r.condition || "");
  if (terms) { _relayRenderTerms(terms.length ? terms : [{ attr: "Modality", method: "equals", value: "" }]); relayRuleMode("builder", true); }
  else relayRuleMode("text", true);
  document.querySelectorAll("#relay-rule-modal input, #relay-rule-modal textarea, #relay-rule-modal select")
    .forEach(el => { if (el.id !== "rr-sample-file") el.disabled = !_relay.isAdmin; });
  document.getElementById("relay-rule-modal").classList.add("open");
}

function relayRuleClose() { document.getElementById("relay-rule-modal").classList.remove("open"); }

function _relayParseTerms(src) {
  src = src.trim();
  if (!src) return [];
  const parts = src.split(/\s*\*\s*/);
  const out = [];
  for (const p of parts) {
    const m = p.match(/^([A-Za-z][A-Za-z0-9_]*|\[[0-9A-Fa-f]{4},[0-9A-Fa-f]{4}\])\s*\.\s*([A-Za-z]+)\s*\(\s*(?:"((?:[^"\\]|\\.)*)")?\s*\)$/);
    if (!m || !_RR_METHODS.includes(m[2])) return null;
    out.push({ attr: m[1], method: m[2], value: (m[3] || "").replace(/\\(.)/g, "$1") });
  }
  return out;
}

function _relayTermsToCondition() {
  const rows = [...document.querySelectorAll("#rr-builder-rows .rr-term")];
  return rows.map(row => {
    const attrSel = row.querySelector(".rr-attr").value;
    const attr = attrSel === "__other" ? row.querySelector(".rr-attr-other").value.trim() : attrSel;
    const method = row.querySelector(".rr-method").value;
    const value = row.querySelector(".rr-value").value.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
    if (!attr) return "";
    return _RR_NOARG.has(method) ? `${attr}.${method}()` : `${attr}.${method}("${value}")`;
  }).filter(Boolean).join(" * ");
}

function _relayRenderTerms(terms) {
  const box = document.getElementById("rr-builder-rows");
  box.innerHTML = "";
  terms.forEach(t => relayRuleAddTerm(t));
}

function relayRuleAddTerm(t) {
  t = t || { attr: "Manufacturer", method: "containsIgnoreCase", value: "" };
  const known = _RR_ATTRS.includes(t.attr);
  const row = document.createElement("div");
  row.className = "rr-term relay-inline";
  row.style.cssText = "display:flex; gap:6px; margin-bottom:4px; flex-wrap:wrap; align-items:center";
  const label = m => rt("m_" + m, m);
  row.innerHTML = `
    <select class="rr-attr" style="width:auto">${_RR_ATTRS.map(a => `<option value="${a}" ${a === t.attr ? "selected" : ""}>${a}</option>`).join("")}
      <option value="__other" ${known ? "" : "selected"}>${_relayEsc(rt("rule_other_attr", "other keyword or [gggg,eeee]…"))}</option></select>
    <input class="rr-attr-other" style="width:170px; ${known ? "display:none" : ""}" value="${known ? "" : _relayEsc(t.attr)}" placeholder="[0018,1030]">
    <select class="rr-method" style="width:auto">${_RR_METHODS.map(m => `<option value="${m}" ${m === t.method ? "selected" : ""}>${_relayEsc(label(m))}</option>`).join("")}</select>
    <input class="rr-value" style="width:200px" value="${_relayEsc(t.value)}">
    <button class="btn relay-iconbtn" title="${_relayEsc(rt("remove", "Remove"))}">×</button>`;
  const sync = () => {
    row.querySelector(".rr-attr-other").style.display = row.querySelector(".rr-attr").value === "__other" ? "" : "none";
    row.querySelector(".rr-value").style.display = _RR_NOARG.has(row.querySelector(".rr-method").value) ? "none" : "";
    document.getElementById("rr-condition").value = _relayTermsToCondition();
    relayRuleValidateSoon();
  };
  row.querySelectorAll("select, input").forEach(el => el.addEventListener("input", sync));
  row.querySelector("button").addEventListener("click", () => { row.remove(); sync(); });
  document.getElementById("rr-builder-rows").appendChild(row);
  sync();
}

function relayRuleMode(mode, quiet) {
  if (mode === "builder") {
    const terms = _relayParseTerms(document.getElementById("rr-condition").value);
    if (terms === null) {
      if (!quiet) toast(rt("rule_too_complex", "This condition uses OR, NOT or brackets; edit it in text mode."), "warn", 6000);
      mode = "text";
    } else if (!quiet) {
      _relayRenderTerms(terms.length ? terms : [{ attr: "Modality", method: "equals", value: "" }]);
    }
  }
  _relayRules.mode = mode;
  document.getElementById("rr-builder").style.display = mode === "builder" ? "" : "none";
  document.getElementById("rr-condition").style.display = mode === "text" ? "" : "none";
  document.getElementById("rr-mode-builder").classList.toggle("primary", mode === "builder");
  document.getElementById("rr-mode-text").classList.toggle("primary", mode === "text");
  relayRuleValidateSoon();
}

let _relayValT = null;
function relayRuleValidateSoon() {
  clearTimeout(_relayValT);
  _relayValT = setTimeout(async () => {
    const st = document.getElementById("rr-cond-status");
    const cond = document.getElementById("rr-condition").value;
    if (!cond.trim()) { st.innerHTML = `<span style="color:#b45309">${_relayEsc(rt("rule_cond_empty", "Enter at least one condition."))}</span>`; return; }
    try {
      const r = await fetch("/api/relay/pixel-rules/validate", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ condition: cond }) });
      const d = await r.json();
      st.innerHTML = d.ok
        ? `<span style="color:#15803d">✓ ${_relayEsc(rt("rule_cond_ok", "Condition is valid"))}</span> <code class="relay-cond">${_relayEsc(cond)}</code>`
        : `<span style="color:#dc2626">✗ ${_relayEsc(d.error || "")}</span>`;
    } catch { /* offline */ }
  }, 300);
}

function _relayRenderRegions(regions) {
  const box = document.getElementById("rr-regions");
  box.innerHTML = "";
  (regions || []).forEach(g => relayRuleAddRegion(g));
  if (!(regions || []).length) relayRuleAddRegion();
}

function relayRuleAddRegion(g) {
  g = g || [0, 0, "", ""];
  const row = document.createElement("div");
  row.className = "rr-region relay-inline";
  row.style.cssText = "display:flex; gap:6px; margin-bottom:4px; align-items:center; flex-wrap:wrap";
  const lab = [rt("left", "left"), rt("top", "top"), rt("width", "width"), rt("height", "height")];
  row.innerHTML = lab.map((l, k) => `<label style="font-size:11px; color:#666">${_relayEsc(l)}
      <input type="number" class="rr-g" style="width:90px" value="${_relayEsc(g[k])}" ${k >= 2 ? 'min="1"' : ""}></label>`).join("") +
    `<button class="btn relay-iconbtn" title="${_relayEsc(rt("remove", "Remove"))}">×</button>`;
  row.querySelector("button").addEventListener("click", () => row.remove());
  if (!_relay.isAdmin) row.querySelectorAll("input, button").forEach(el => el.disabled = true);
  document.getElementById("rr-regions").appendChild(row);
}

function _relayCollectRegions() {
  return [...document.querySelectorAll("#rr-regions .rr-region")].map(row =>
    [...row.querySelectorAll(".rr-g")].map(i => i.value.trim()))
    .filter(v => v.some(x => x !== "" && x !== "0"))
    .map(v => v.map(x => parseInt(x, 10)));
}

async function relayRuleSave() {
  const ed = _relayRules.editing;
  if (!ed) return;
  const err = document.getElementById("rr-error");
  if (_relayRules.mode === "builder") document.getElementById("rr-condition").value = _relayTermsToCondition();
  const rule = {
    name: document.getElementById("rr-name").value.trim(),
    category: document.getElementById("rr-category").value.trim(),
    enabled: document.getElementById("rr-enabled").checked,
    note: document.getElementById("rr-note").value.trim(),
    condition: document.getElementById("rr-condition").value.trim(),
    regions: _relayCollectRegions(),
  };
  if (!rule.name) { err.textContent = rt("rule_need_name", "Give the rule a name."); return; }
  if (rule.regions.some(g => g.some(isNaN) || g[2] <= 0 || g[3] <= 0)) {
    err.textContent = rt("rule_bad_region", "Every region needs four numbers; width and height must be larger than 0."); return;
  }
  const rules = _relayRules.rules.map(r => ({ ...r }));
  if (ed.index === null) rules.unshift(rule); else rules[ed.index] = rule;
  try {
    await _relayFetch("/api/relay/pixel-rules", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rules: rules.map(_relayRulePayload) }),
    });
    relayRuleClose();
    toast(rt("rule_saved", "Rule saved"), "ok");
    relayLoadRules();
  } catch (e) { err.textContent = e.message; }
}

async function relayRuleDelete() {
  const ed = _relayRules.editing;
  if (!ed || ed.index === null) return;
  const r = _relayRules.rules[ed.index];
  const ok = await _dialog({
    title: rt("rule_delete_title", "Delete rule"),
    message: r.standard
      ? rt("rule_delete_std", "“{n}” is a standard rule. You can bring it back later with “Restore missing standard rules”. Switching it off is often enough. Delete it?", { n: r.name })
      : rt("rule_delete_msg", "Delete “{n}”?", { n: r.name }),
    buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("delete", "Delete"), value: true, className: "danger" }],
  });
  if (!ok) return;
  const rules = _relayRules.rules.filter((_, k) => k !== ed.index);
  if (await _relaySaveRuleList(rules, rt("rule_deleted", "Rule deleted"))) relayRuleClose();
}

async function relayRuleDrawOnSample(input) {
  const file = input.files[0];
  input.value = "";
  if (!file) return;
  const out = document.getElementById("rr-sample-result");
  if (_relayRules.mode === "builder") document.getElementById("rr-condition").value = _relayTermsToCondition();
  const fd = new FormData();
  fd.append("file", file);
  fd.append("condition", document.getElementById("rr-condition").value);
  out.textContent = rt("ctp_analysing", "Analysing…");
  try {
    const data = await _relayFetch("/api/relay/pixel-rules/test", { method: "POST", body: fd });
    const a = data.attributes || {};
    let info = `${a.Modality || "?"} · ${a.Manufacturer || "?"} · ${a.ManufacturerModelName || "?"} · ${a.Columns || "?"}×${a.Rows || "?"}`;
    if (data.condition_matches === true) info += " — ✓ " + rt("rule_sample_match", "this rule's condition matches this image");
    else if (data.condition_matches === false) info += " — ✗ " + rt("rule_sample_nomatch", "this rule's condition does NOT match this image");
    if (data.condition_error) info += " — ✗ " + data.condition_error;
    out.textContent = info;
    if (!data.preview) return;
    relayOpenDraw({ src: data.preview, info, pick: true, regions: _relayCollectRegions() });
  } catch (e) { out.textContent = e.message; }
}

async function relayTestFile(input) {
  const file = input.files[0];
  input.value = "";
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const data = await _relayFetch("/api/relay/pixel-rules/test", { method: "POST", body: fd });
    const a = data.attributes || {};
    let info = `${a.Modality || "?"} · ${a.Manufacturer || "?"} · ${a.ManufacturerModelName || "?"} · ${a.Columns || "?"}×${a.Rows || "?"}`;
    _relayRules.hit = null;
    if (data.signature) {
      info += " — " + rt("test_matched_n", "matches rule #{i} “{n}”", { i: data.signature.index + 1, n: data.signature.name });
      _relayRules.hit = data.signature.index;
      document.getElementById("relay-rules-search").value = "";
      document.getElementById("relay-rules-cat").value = "";
      relayRenderRules();
      const row = document.getElementById(`relay-rule-row-${data.signature.index}`);
      if (row) row.scrollIntoView({ block: "center" });
    } else if (data.risk) info += " — " + rt("test_risky", "no rule matches; would be quarantined: {r}", { r: data.risk });
    else info += " — " + rt("test_clean", "no rule matches and no burned-in risk detected");
    if (!data.preview) { toast(info + (data.preview_error ? " (" + data.preview_error + ")" : ""), "warn", 9000); return; }
    relayOpenDraw({
      src: data.preview, info,
      condition: data.suggested_condition || "",
      name: [a.Manufacturer, a.ManufacturerModelName, a.Modality].filter(Boolean).join(" "),
      existing: data.signature ? data.signature.regions : [],
      item: null,
    });
  } catch (e) { toast(e.message, "err"); }
}

// ── Drawing tool ───────────────────────────────────────────────────

function relayOpenDrawForItem(i) {
  const q = _relayQuarantine[i];
  if (!q) return;
  relayOpenDraw({
    src: `/api/relay/quarantine/${encodeURIComponent(q.pipeline_id)}/${encodeURIComponent(q.id)}/preview?t=${Date.now()}`,
    info: `${_relayStage(q)}: ${q.reason}`,
    condition: q.suggested_condition || "",
    name: [q.Manufacturer, q.ManufacturerModelName, q.Modality].filter(Boolean).join(" "),
    existing: [],
    item: q,
  });
}

function relayOpenDraw(opts) {
  // pick: called from the rule editor — only choose regions, then hand them back.
  const pick = !!opts.pick;
  _relayDraw = { item: opts.item || null, pick, natural: { w: 0, h: 0 }, existing: opts.existing || [],
                 regions: (opts.regions || []).map(g => g.slice()), drag: null };
  document.getElementById("relay-draw-info").textContent = opts.info || "";
  document.getElementById("relay-draw-condition").value = opts.condition || "";
  document.getElementById("relay-draw-name").value = opts.name || "";
  document.getElementById("relay-draw-status").textContent = "";
  document.getElementById("relay-draw-name").closest(".field").style.display = pick ? "none" : "";
  document.getElementById("relay-draw-condition").closest(".field").style.display = pick ? "none" : "";
  document.getElementById("relay-draw-save-release").parentElement.style.display = pick ? "none" : "flex";
  document.getElementById("relay-draw-pick-actions").style.display = pick ? "" : "none";
  document.getElementById("relay-draw-q-actions").style.display = (opts.item && !pick) ? "" : "none";
  document.getElementById("relay-draw-save-release").style.display = (opts.item && _relay.isAdmin) ? "" : "none";
  const img = document.getElementById("relay-draw-img");
  img.onload = () => {
    _relayDraw.natural = { w: img.naturalWidth, h: img.naturalHeight };
    _relayDrawResize();
  };
  img.onerror = () => { document.getElementById("relay-draw-status").textContent = rt("preview_failed", "The image could not be rendered."); };
  img.src = opts.src;
  _relayDrawRenderRegions();
  document.getElementById("relay-draw-modal").classList.add("open");
}

function relayCloseDraw() { document.getElementById("relay-draw-modal").classList.remove("open"); }

function relayDrawUseRegions() {
  _relayRenderRegions(_relayDraw.regions);
  relayCloseDraw();
}

function _relayDrawResize() {
  const img = document.getElementById("relay-draw-img");
  const cv = document.getElementById("relay-draw-canvas");
  cv.width = img.clientWidth;
  cv.height = img.clientHeight;
  cv.style.width = img.clientWidth + "px";
  cv.style.height = img.clientHeight + "px";
  _relayDrawPaint();
}

function _relayScale() {
  const img = document.getElementById("relay-draw-img");
  return img.clientWidth ? _relayDraw.natural.w / img.clientWidth : 1;
}

function _relayDrawPaint() {
  const cv = document.getElementById("relay-draw-canvas");
  const ctx2 = cv.getContext("2d");
  ctx2.clearRect(0, 0, cv.width, cv.height);
  const s = _relayScale();
  const draw = (r, fill, stroke) => {
    ctx2.fillStyle = fill; ctx2.strokeStyle = stroke; ctx2.lineWidth = 2;
    ctx2.fillRect(r[0] / s, r[1] / s, r[2] / s, r[3] / s);
    ctx2.strokeRect(r[0] / s, r[1] / s, r[2] / s, r[3] / s);
  };
  _relayDraw.existing.forEach(r => draw(r, "rgba(220,38,38,0.35)", "#dc2626"));
  _relayDraw.regions.forEach(r => draw(r, "rgba(250,204,21,0.45)", "#ca8a04"));
  if (_relayDraw.drag && _relayDraw.drag.cur) draw(_relayDraw.drag.cur, "rgba(250,204,21,0.3)", "#ca8a04");
}

function _relayDrawRenderRegions() {
  const box = document.getElementById("relay-draw-regions");
  const all = _relayDraw.regions.map(r => `(${r.join(",")})`);
  box.textContent = all.length ? all.join(" ") : rt("no_regions", "— drag on the image —");
}

function _relayDrawPoint(ev) {
  const cv = document.getElementById("relay-draw-canvas");
  const rect = cv.getBoundingClientRect();
  const s = _relayScale();
  const x = Math.max(0, Math.min(cv.width, ev.clientX - rect.left)) * s;
  const y = Math.max(0, Math.min(cv.height, ev.clientY - rect.top)) * s;
  return [Math.round(x), Math.round(y)];
}

function relayDrawUndo() { _relayDraw.regions.pop(); _relayDrawPaint(); _relayDrawRenderRegions(); }
function relayDrawClear() { _relayDraw.regions = []; _relayDrawPaint(); _relayDrawRenderRegions(); }

(function _relayDrawBind() {
  document.addEventListener("DOMContentLoaded", () => {
    const cv = document.getElementById("relay-draw-canvas");
    if (!cv) return;
    // Pointer events: mouse, pen and touch (tablets) alike.
    cv.addEventListener("pointerdown", ev => {
      ev.preventDefault();
      try { cv.setPointerCapture(ev.pointerId); } catch { /* not supported */ }
      _relayDraw.drag = { start: _relayDrawPoint(ev), cur: null };
    });
    window.addEventListener("pointermove", ev => {
      if (!_relayDraw.drag) return;
      const [x0, y0] = _relayDraw.drag.start;
      const [x1, y1] = _relayDrawPoint(ev);
      _relayDraw.drag.cur = [Math.min(x0, x1), Math.min(y0, y1), Math.abs(x1 - x0), Math.abs(y1 - y0)];
      _relayDrawPaint();
    });
    window.addEventListener("pointerup", () => {
      if (!_relayDraw.drag) return;
      const r = _relayDraw.drag.cur;
      _relayDraw.drag = null;
      if (r && r[2] >= 2 && r[3] >= 2) _relayDraw.regions.push(r);
      _relayDrawPaint();
      _relayDrawRenderRegions();
    });
    window.addEventListener("resize", () => {
      if (document.getElementById("relay-draw-modal").classList.contains("open")) _relayDrawResize();
    });
  });
})();

async function relayDrawSave(andRelease) {
  const st = document.getElementById("relay-draw-status");
  if (!_relayDraw.regions.length) { st.textContent = rt("draw_first", "Draw at least one region first."); return; }
  try {
    await _relayFetch("/api/relay/pixel-rules/add", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: document.getElementById("relay-draw-name").value.trim(),
        condition: document.getElementById("relay-draw-condition").value.trim(),
        regions: _relayDraw.regions,
      }),
    });
    relayLoadRules();
    st.textContent = rt("rule_added", "Rule saved.");
    if (andRelease && _relayDraw.item) {
      const outcome = await _relayReleaseItem(_relayDraw.item, false);
      if (outcome === "queued") {
        relayCloseDraw();
        // Same device, same layout: offer to re-check the rest of the quarantine.
        const more = _relayQuarantine.filter(q => q.id !== _relayDraw.item.id && (q.stage === "pixel" || q.stage === "pixel_error"));
        if (more.length) {
          const ok = await _dialog({
            title: rt("recheck_title", "Re-check quarantine"),
            message: rt("recheck_msg", "{n} more image(s) are waiting for a blackout rule. Re-check them with the new rule?", { n: more.length }),
            buttons: [{ text: i18n("common.cancel"), value: false }, { text: rt("recheck_btn", "Re-check"), value: true, className: "primary" }],
          });
          if (ok) {
            const data = await _relayFetch("/api/relay/quarantine/release-all", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ pipeline: "", stage: "pixel" }),
            });
            const o = data.outcomes || {};
            toast(rt("release_all_done", "Released: {q} · still in quarantine: {k} · skipped: {d}",
              { q: o.queued || 0, k: o.quarantined || 0, d: o.dropped || 0 }), "ok", 7000);
            relayLoadQuarantine();
          }
        }
      }
    }
  } catch (e) { st.textContent = e.message; }
}

async function relayReleaseCurrent(force) {
  if (!_relayDraw.item) return;
  const outcome = await _relayReleaseItem(_relayDraw.item, force);
  if (outcome) relayCloseDraw();
}

// ── Import from RSNA CTP ───────────────────────────────────────────

let _relayCtp = { files: [], result: null };

function relayCtpOpen() {
  _relayCtp = { files: [], result: null };
  document.getElementById("relay-ctp-files").value = "";
  document.getElementById("relay-ctp-result").innerHTML = "";
  document.getElementById("relay-ctp-status").textContent = "";
  document.getElementById("relay-ctp-apply").disabled = true;
  document.getElementById("relay-ctp-rules-wrap").style.display = "none";
  document.getElementById("relay-ctp-modal").classList.add("open");
}

function relayCtpClose() { document.getElementById("relay-ctp-modal").classList.remove("open"); }

function _relayCtpForm() {
  const fd = new FormData();
  _relayCtp.files.forEach(f => fd.append("files", f, f.webkitRelativePath || f.name));
  return fd;
}

async function relayCtpPreview() {
  _relayCtp.files = Array.from(document.getElementById("relay-ctp-files").files || []);
  const st = document.getElementById("relay-ctp-status");
  const box = document.getElementById("relay-ctp-result");
  if (!_relayCtp.files.length) { st.textContent = rt("ctp_pick", "Choose files first."); return; }
  st.textContent = rt("ctp_analysing", "Analysing…");
  box.innerHTML = "";
  document.getElementById("relay-ctp-apply").disabled = true;
  try {
    const data = await _relayFetch("/api/relay/import/ctp/preview", { method: "POST", body: _relayCtpForm() });
    _relayCtp.result = data;
    st.textContent = rt("ctp_found", "{n} pipeline(s) found in {f}", { n: data.proposals.length, f: data.config });
    _relayCtpRender();
  } catch (e) {
    st.textContent = "";
    box.innerHTML = `<div style="color:#dc2626; font-size:13px">${_relayEsc(e.message)}</div>`;
  }
}

function _relayNoteColor(level) {
  return { ok: "#15803d", warn: "#b45309", err: "#dc2626" }[level] || "#555";
}

function _relayCtpRender() {
  const d = _relayCtp.result;
  const box = document.getElementById("relay-ctp-result");
  const modeLabel = m => m === "anonymize" ? rt("mode_anon_short", "anonymise") : rt("mode_pseudo_short", "pseudonymise");
  const datesLabel = v => ({ remove: rt("dates_remove", "Remove"), shift: rt("dates_shift", "Shift"), keep: rt("dates_keep", "Keep") })[v] || v;
  let html = (d.notes || []).map(n => `<div style="font-size:12px; color:${_relayNoteColor(n.level)}">${_relayEsc(n.text)}</div>`).join("");
  html += d.proposals.map(pr => {
    const p = pr.pipeline;
    const dest = p.destination.mode === "preset" ? p.destination.preset : rt("dest_sender_short", "back to sender");
    const icon = { ok: "✓", warn: "!", err: "✗", info: "·" };
    return `<div class="card" style="margin:10px 0 0; padding:12px">
      <label style="display:flex; gap:8px; align-items:center; font-weight:600">
        <input type="checkbox" class="relay-ctp-include" data-index="${pr.index}" ${pr.recommended ? "checked" : ""} style="width:auto">
        ${_relayEsc(p.name)}</label>
      <div class="field-grid" style="margin-top:8px">
        <div class="field"><label>${_relayEsc(rt("name", "Name"))}</label><input class="relay-ctp-name" data-index="${pr.index}" value="${_relayEsc(p.name)}" maxlength="64"></div>
        <div class="field"><label>${_relayEsc(rt("ae_title", "AE title"))}</label><input class="relay-ctp-ae" data-index="${pr.index}" value="${_relayEsc(p.ae_title)}" maxlength="16"></div>
        <div class="field"><label>${_relayEsc(rt("port", "Port"))}</label><input class="relay-ctp-port" data-index="${pr.index}" type="number" min="1" max="65535" value="${_relayEsc(p.port)}"></div>
        <div class="field"><label>&nbsp;</label><label style="display:flex; gap:6px; align-items:center"><input type="checkbox" class="relay-ctp-enabled" data-index="${pr.index}" style="width:auto"> ${_relayEsc(rt("ctp_enable_now", "Start listening right away"))}</label></div>
      </div>
      ${pr.validation ? `<div style="color:#dc2626; font-size:12px; margin-top:4px">${_relayEsc(pr.validation)}</div>` : ""}
      <div style="font-size:12px; color:#555; margin-top:8px">
        ${_relayEsc(modeLabel(p.mode))}${p.pseudonym.prefix ? " · " + _relayEsc(p.pseudonym.prefix) + "…" : ""}
        · ${_relayEsc(rt("dates", "Dates"))}: ${_relayEsc(datesLabel(p.dates))}
        · ${_relayEsc(rt("col_destination", "Result goes to"))}: ${_relayEsc(dest)}
        ${pr.registry_count ? " · " + _relayEsc(rt("ctp_registry", "{n} key list entries", { n: pr.registry_count })) : ""}
        ${p.filter.condition ? `<div style="font-family:monospace; font-size:11px; margin-top:4px">${_relayEsc(p.filter.condition)}</div>` : ""}
      </div>
      <ul style="margin:8px 0 0; padding-left:18px; font-size:12px">
        ${pr.notes.map(n => `<li style="color:${_relayNoteColor(n.level)}"><b>${icon[n.level] || "·"}</b> ${_relayEsc(n.text)}</li>`).join("")}
      </ul>
    </div>`;
  }).join("");
  html += `<p style="font-size:12px; color:#888; margin-top:10px">${_relayEsc(rt("ctp_after",
    "Imported pipelines can be adjusted afterwards with Edit. Check a test study before using them for real data."))}</p>`;
  box.innerHTML = html;
  const rw = document.getElementById("relay-ctp-rules-wrap");
  rw.style.display = d.pixel_rules_new ? "" : "none";
  document.getElementById("relay-ctp-rules-label").textContent =
    rt("ctp_rules", "Also add {n} pixel blackout rule(s) that are not in the built-in library", { n: d.pixel_rules_new });
  document.getElementById("relay-ctp-apply").disabled = false;
}

async function relayCtpApply() {
  const pick = (cls, idx) => document.querySelector(`.${cls}[data-index="${idx}"]`);
  const selection = [...document.querySelectorAll(".relay-ctp-include")].filter(cb => cb.checked).map(cb => {
    const i = cb.dataset.index;
    return { index: Number(i), name: pick("relay-ctp-name", i).value.trim(), ae_title: pick("relay-ctp-ae", i).value.trim(),
             port: parseInt(pick("relay-ctp-port", i).value, 10), enabled: pick("relay-ctp-enabled", i).checked };
  });
  if (!selection.length) { toast(rt("ctp_none", "Select at least one pipeline."), "warn"); return; }
  const fd = _relayCtpForm();
  fd.append("selection", JSON.stringify(selection));
  fd.append("import_rules", document.getElementById("relay-ctp-rules").checked ? "1" : "0");
  const btn = document.getElementById("relay-ctp-apply");
  btn.disabled = true;
  try {
    const data = await _relayFetch("/api/relay/import/ctp/apply", { method: "POST", body: fd });
    let msg = rt("ctp_done", "Imported {n} pipeline(s)", { n: data.created.length });
    if (data.registry_added) msg += " · " + rt("ctp_done_registry", "{n} key list entries", { n: data.registry_added });
    if (data.pixel_rules_added) msg += " · " + rt("ctp_done_rules", "{n} blackout rule(s)", { n: data.pixel_rules_added });
    if (data.presets_created.length) msg += " · " + rt("ctp_done_presets", "new Remote AE preset(s): {p}", { p: data.presets_created.join(", ") });
    toast(msg, "ok", 9000);
    if (data.registry_errors && data.registry_errors.length) toast(data.registry_errors.slice(0, 5).join("; "), "warn", 9000);
    relayCtpClose();
    if (typeof loadConfig === "function") await loadConfig();
    await relayLoadPipelines();
    relayLoadRules();
  } catch (e) {
    toast(e.message, "err", 10000);
    btn.disabled = false;
  }
}
