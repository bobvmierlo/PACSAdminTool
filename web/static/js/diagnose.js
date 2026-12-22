// diagnose.js — Study Diagnosis tab
// Loaded as a plain script (shared global scope, no modules).
// ─────────────────────────────────────────────────────────────────
// Starts a diagnosis, follows it through /api/jobs/<id> and turns the finding
// codes it returns into an explanation (locale keys diagnose.findings.*).
// ─────────────────────────────────────────────────────────────────

const _DIAG_JOB_KEY = "pacsadmin_diagnose_job";
const _DIAG_MAX_ROWS = 200;
let _diagJob = null;
let _diagResult = null;

function diagInit() {
  if (_diagJob || _diagResult) return;
  const saved = localStorage.getItem(_DIAG_JOB_KEY);
  if (saved) _diagFollow(saved);          // resume after a page refresh
}

function diagToggleServer(which) {
  document.getElementById(`ae-diag-${which}`).style.display =
    document.getElementById(`diag-use-${which}`).checked ? "" : "none";
}

/** "Diagnose selected" on the C-FIND tab. */
function diagFromCFind() {
  const boxes = [...document.querySelectorAll("#cfind-tbody input[type=checkbox]")];
  const picked = cfindResults.filter((_, i) => boxes[i]?.checked);
  if (picked.length !== 1 || !picked[0].StudyUID) { toast(i18n("diagnose.pick_one"), "warn"); return; }
  ["preset", "ae", "host", "port"].forEach(f => {
    document.getElementById(`diag-${f}`).value = document.getElementById(`cfind-${f}`).value;
  });
  document.getElementById("diag-uid").value = picked[0].StudyUID;
  document.getElementById("diag-acc").value = "";
  showTab("diagnose");
}

async function doDiagnose() {
  const ae = getAE("diag");
  if (!ae) return;
  const body = {
    ...ae,
    study_uid: document.getElementById("diag-uid").value.trim(),
    accession: document.getElementById("diag-acc").value.trim(),
    method: document.getElementById("diag-method").value,
  };
  if (!body.study_uid && !body.accession) { toast(i18n("diagnose.need_study"), "warn"); return; }
  for (const which of ["target", "reference"]) {
    if (!document.getElementById(`diag-use-${which}`).checked) continue;
    body[which] = getAE(`diag-${which}`);
    if (!body[which]) return;
  }
  try {
    const res = await fetch("/api/dicom/diagnose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!data.ok) {
      toast(data.code === "busy" ? i18n("diagnose.busy") : data.error || data.message, "err");
      return;
    }
    localStorage.setItem(_DIAG_JOB_KEY, data.job_id);
    _diagFollow(data.job_id);
  } catch (e) {
    toast("" + e, "err");
  }
}

async function cancelDiagnose() {
  if (_diagJob) await fetch(`/api/dicom/diagnose/${_diagJob}/cancel`, { method: "POST" }).catch(() => {});
}

function _diagBusy(busy) {
  document.getElementById("diag-start").disabled = busy;
  document.getElementById("diag-cancel").style.display = busy ? "" : "none";
}

function _diagStatus(text) {
  document.getElementById("diag-status").textContent = text;
}

async function _diagFollow(jobId) {
  _diagJob = jobId;
  _diagResult = null;
  document.getElementById("diag-result").innerHTML = "";
  _diagBusy(true);
  _diagStatus(i18n("diagnose.phase_start"));
  let job;
  for (;;) {
    try {
      const res = await fetch(`/api/jobs/${jobId}`);
      if (res.status === 404) { job = null; break; }
      job = (await res.json()).job;
      if (job && job.state !== "running") break;
      if (job?.phase) _diagStatus(i18n(`diagnose.phase_${job.phase}`, job.counts || {}));
    } catch { /* connection lost for a moment: keep trying */ }
    await new Promise(r => setTimeout(r, 1000));
  }
  _diagJob = null;
  _diagBusy(false);
  if (job?.state === "completed") {
    _diagStatus("");
    _diagResult = job.result;
    _diagRender(job.result);
    return;                               // keep the id: a refresh shows it again
  }
  localStorage.removeItem(_DIAG_JOB_KEY);
  _diagStatus(!job ? i18n("diagnose.lost")
    : job.state === "cancelled" ? i18n("diagnose.cancelled")
    : i18n("diagnose.failed", { error: job.message }));
}

// ── wording ─────────────────────────────────────────────────────

function _diagStatusText(code) {
  if (!code) return "";
  let text = i18n(`diagnose.status.${code}`);
  if (text.startsWith("diagnose.") && /^C[0-9A-F]{3}$/.test(code)) text = i18n("diagnose.status.Cxxx");
  if (text.startsWith("diagnose.")) return `0x${code}`;
  return /^[0-9A-F]{4}$/.test(code) ? `0x${code} (${text})` : text;
}

function _diagFinding(f) {
  const params = { ...f.params };
  if (params.status) params.status = _diagStatusText(params.status);
  const key = `diagnose.findings.${f.code}`;
  return {
    title:  i18n(`${key}.title`, params),
    text:   i18n(`${key}.text`, params).trim(),
    advice: i18n(`${key}.advice`, params),
  };
}

function _diagCounts(r) {
  const s = r.study;
  return [
    ["n_announced", s.instances], ["n_listed", s.listed], ["n_frames", s.frames],
    ["n_received", r.method === "none" ? null : s.received],
    ["n_reference", s.reference_instances],
  ].filter(([, v]) => v !== null && v !== undefined);
}

/** Columns of a finding's detail table that hold anything, as [key, getter]. */
function _diagRowColumns(rows) {
  return [
    ["col_what", x => x.name], ["col_announced", x => x.announced], ["col_count", x => x.n],
    ["col_answer", x => [_diagStatusText(x.status), x.comment].filter(Boolean).join(" — ")],
  ].filter(([, get]) => rows.some(x => get(x) !== undefined && get(x) !== ""));
}

function _diagTargetText(verdict) {
  return verdict ? i18n(`diagnose.target_${verdict}`) : "";
}

function _diagState(state) { return _diagStatusText(state); }

const _diagIssues = codes => codes.map(c => i18n(`diagnose.issues.${c}`)).join(", ");

// ── rendering ───────────────────────────────────────────────────

function _diagTable(headers, rows) {
  const cell = v => v && v.html !== undefined ? `<td>${v.html}</td>` : `<td>${escapeHtml(String(v ?? ""))}</td>`;
  return `<div class="result-table-wrap"><table><thead><tr>${
    headers.map(h => `<th>${escapeHtml(i18n("diagnose." + h))}</th>`).join("")}</tr></thead><tbody>${
    rows.map(r => `<tr>${r.map(cell).join("")}</tr>`).join("")}</tbody></table></div>`;
}

const _diagUid = uid => ({ html: `<span class="diag-uid">${escapeHtml(uid)}</span>` });

function _diagRender(r) {
  const parts = [];
  const top = r.findings[0];
  const lead = top ? _diagFinding(top) : null;

  parts.push(`<div class="card diag-verdict ${r.verdict}">
    <h3>${escapeHtml(i18n("diagnose.conclusion"))}</h3>
    <div class="diag-kicker">${escapeHtml(i18n(`diagnose.verdict_${r.verdict}`))}</div>
    ${lead ? `<div class="diag-lead">${escapeHtml(lead.title)}</div><p>${escapeHtml(lead.text)}</p>` +
      (lead.advice ? `<p><b>${escapeHtml(i18n("diagnose.what_to_do"))}</b> ${escapeHtml(lead.advice)}</p>` : "") : ""}
    <div class="diag-counts">${_diagCounts(r).map(([k, v]) =>
      `<div><b>${escapeHtml(String(v))}</b><span>${escapeHtml(i18n("diagnose." + k))}</span></div>`).join("")}</div>
    ${r.untested ? `<p class="diag-note">${escapeHtml(i18n("diagnose.untested", { n: r.untested }))}</p>` : ""}
    <div class="btn-row">
      <button class="btn" onclick="diagDownloadReport()">${escapeHtml(i18n("diagnose.report"))}</button>
      ${r.objects.length ? `<button class="btn" onclick="diagDownloadCSV()">${escapeHtml(i18n("diagnose.csv"))}</button>` : ""}
      <span class="diag-note">${escapeHtml(i18n("diagnose.report_privacy"))}</span>
    </div></div>`);

  parts.push(`<div class="card"><h3>${escapeHtml(i18n("diagnose.findings_title"))}</h3>${
    r.findings.map((f, i) => {
      const t = _diagFinding(f);
      const cols = _diagRowColumns(f.rows);
      return `<details class="diag-finding ${f.severity}" ${i === 0 || f.severity === "error" ? "open" : ""}>
        <summary><span class="diag-sev">${escapeHtml(i18n("diagnose.severity_" + f.severity))}</span>
          ${escapeHtml(t.title)}</summary>
        <p>${escapeHtml(t.text)}</p>
        ${t.advice ? `<p><b>${escapeHtml(i18n("diagnose.what_to_do"))}</b> ${escapeHtml(t.advice)}</p>` : ""}
        ${f.rows.length ? _diagTable(cols.map(c => c[0]), f.rows.map(x => cols.map(c => c[1](x)))) : ""}
        ${f.examples.length ? `<details><summary>${escapeHtml(i18n("diagnose.examples", { n: f.examples.length }))}</summary>
          <pre class="diag-uid">${escapeHtml(f.examples.join("\n"))}</pre></details>` : ""}
      </details>`;
    }).join("")}</div>`);

  if (r.groups.length) {
    const target = !!r.target, got = r.method !== "none";
    const heads = ["col_sop", "col_ts", "col_objects", "col_frames",
                   ...(got ? ["col_received", "col_damaged"] : []), ...(target ? ["col_target"] : [])];
    parts.push(`<div class="card"><h3>${escapeHtml(i18n("diagnose.groups_title"))}</h3>${
      _diagTable(heads, r.groups.map(g => [
        g.sop_name + (g.private ? ` [${i18n("diagnose.private")}]` : ""), g.ts_name || "?",
        g.objects, g.frames, ...(got ? [g.received, g.damaged] : []),
        ...(target ? [_diagTargetText(g.target)] : [])]))}</div>`);
  }

  const bad = r.objects.filter(o => o.issues.length || !["received", "not_tested"].includes(o.state));
  if (bad.length) {
    parts.push(`<div class="card"><h3>${escapeHtml(i18n("diagnose.objects_title"))}</h3>${
      bad.length > _DIAG_MAX_ROWS
        ? `<p class="diag-note">${escapeHtml(i18n("diagnose.objects_more", { n: _DIAG_MAX_ROWS }))}</p>` : ""}${
      _diagTable(["col_uid", "col_sop", "col_frames", "col_state", "col_issues"],
        bad.slice(0, _DIAG_MAX_ROWS).map(o =>
          [_diagUid(o.sop_uid), o.sop_name, o.frames, _diagState(o.state), _diagIssues(o.issues)]))}</div>`);
  }
  document.getElementById("diag-result").innerHTML = parts.join("");
}

// ── export ──────────────────────────────────────────────────────

function diagReportText(r) {
  const out = [], server = s => `${s.ae_title || s.ae} (${s.host}:${s.port})`;
  const head = t => out.push("", t.toUpperCase(), "-".repeat(t.length));
  out.push(`${i18n("diagnose.title")} — ${new Date().toLocaleString()}`, "",
    `${i18n("diagnose.source")}: ${server(r.source)}`);
  if (r.reference) out.push(`${i18n("diagnose.n_reference")}: ${server(r.reference)}`);
  if (r.target) out.push(`${i18n("diagnose.col_target")}: ${server(r.target)}`);
  out.push(`Study UID: ${r.study.uid}`);
  out.push(`${i18n("diagnose.method")}: ${i18n("diagnose.method_" + r.method)}`);
  if (r.retrieve.status) out.push(`Status: ${_diagStatusText(r.retrieve.status)} ${r.retrieve.comment || ""}`.trim());
  _diagCounts(r).forEach(([k, v]) => out.push(`${i18n("diagnose." + k)}: ${v}`));
  if (r.untested) out.push(i18n("diagnose.untested", { n: r.untested }));

  head(i18n("diagnose.findings_title"));
  r.findings.forEach((f, i) => {
    const t = _diagFinding(f);
    out.push(`${i + 1}. [${i18n("diagnose.severity_" + f.severity)}] ${t.title}`, `   ${t.text}`);
    if (t.advice) out.push(`   ${i18n("diagnose.what_to_do")} ${t.advice}`);
    const cols = _diagRowColumns(f.rows);
    f.rows.forEach(x => out.push("   - " + cols.map(c => c[1](x)).filter(v => v !== undefined && v !== "").join(" | ")));
    if (f.examples.length) out.push(`   ${i18n("diagnose.examples", { n: f.examples.length })}:`,
                                    ...f.examples.map(u => `     ${u}`));
    out.push("");
  });

  if (r.groups.length) {
    head(i18n("diagnose.groups_title"));
    r.groups.forEach(g => out.push(
      `- ${g.sop_name} [${g.sop_class}]`, `  ${g.ts_name || "?"}${g.ts ? ` [${g.ts}]` : ""}`,
      `  ${i18n("diagnose.col_objects")}: ${g.objects}, ${i18n("diagnose.col_frames")}: ${g.frames}` +
      (r.method === "none" ? "" : `, ${i18n("diagnose.col_received")}: ${g.received}, ${i18n("diagnose.col_damaged")}: ${g.damaged}`) +
      (g.target ? `, ${i18n("diagnose.col_target")}: ${_diagTargetText(g.target)}` : "")));
  }
  return out.join("\r\n") + "\r\n";
}

function diagDownloadReport() {
  if (_diagResult) downloadText("study_diagnosis.txt", diagReportText(_diagResult));
}

function diagDownloadCSV() {
  if (!_diagResult) return;
  // A leading = + - @ would make a spreadsheet read the value as a formula.
  const esc = v => `"${String(v ?? "").replace(/^([=+\-@])/, "'$1").replace(/"/g, '""')}"`;
  const cols = ["sop_uid", "series_uid", "number", "sop_class", "sop_name", "ts_name", "frames", "size"];
  const rows = [[...cols, "retrieve", "problems"].join(",")].concat(_diagResult.objects.map(o =>
    [...cols.map(c => esc(o[c])), esc(_diagState(o.state)), esc(_diagIssues(o.issues))].join(",")));
  downloadText("study_diagnosis_objects.csv", "\ufeff" + rows.join("\r\n"), "text/csv");
}
