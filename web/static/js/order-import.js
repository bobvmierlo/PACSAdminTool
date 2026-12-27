// order-import.js — Import outside images and attach them to a worklist order.
// Plain script (shared global scope, no modules).

let _oiImport = null;     // {import_id, images, skipped, studies} from the server
let _oiOrder  = null;     // the chosen worklist row
let _oiChecks = {};       // study key → comparison with the order
let _oiBusy   = false;

const _OI_BATCH_FILES = 100;
const _OI_BATCH_BYTES = 64 * 1024 * 1024;

let _oiFound  = [];       // studies the PACS found
let _oiFoundAE = null;    // the PACS they were found in
let _oiStopped = false;

function _oiStatus(text, level, id = "oi-status") {
  const el = document.getElementById(id);
  el.textContent = text;
  el.style.color = level === "err" ? "#dc2626" : level === "ok" ? "#16a34a"
    : level === "warn" ? "#b45309" : "#888";
}

async function _oiJson(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

function _oiSetBusy(busy) {
  _oiBusy = busy;
  document.querySelectorAll("#tab-order_import .oi-action").forEach(b => { b.disabled = busy; });
}

/** Show the fields for images in the PACS or for those on a CD. */
function oiSource() {
  const pacs = document.querySelector('input[name="oi-source"]:checked').value === "pacs";
  document.getElementById("oi-from-pacs").style.display = pacs ? "" : "none";
  document.getElementById("oi-from-files").style.display = pacs ? "none" : "";
}

// ── from the PACS ───────────────────────────────────────────────────────────

const _oiFindStatus = (text, level) => _oiStatus(text, level, "oi-find-status");

async function oiFind() {
  if (_oiBusy) return;
  const ae = getAE("oisrc");
  if (!ae) return;
  const value = id => document.getElementById(id).value.trim();
  const from = dateToDisom(value("oi-find-from")), to = dateToDisom(value("oi-find-to"));
  const query = {
    patient_id: value("oi-find-pid"), patient_name: value("oi-find-name"),
    accession: value("oi-find-acc"), modality: value("oi-find-mod"),
    study_date: from && from === to ? from : from || to ? `${from}-${to}` : "",
  };
  if (!Object.values(query).some(Boolean)) { toast(i18n("order_import.need_filter"), "warn"); return; }
  _oiSetBusy(true);
  _oiFindStatus(i18n("order_import.finding"));
  _oiFound = [];
  _oiRenderFound();
  try {
    const d = await _oiJson("/api/dicom/find", {
      ...ae, ...query, query_level: "STUDY",
      extra_tags: ["0010,0030", "0008,0080"],     // date of birth, institution
    });
    if (!d.ok) throw new Error(d.message || d.error);
    _oiFoundAE = ae;
    _oiFound = d.results.filter(r => r.StudyUID).sort((a, b) => b.StudyDate.localeCompare(a.StudyDate));
    _oiFindStatus(i18n("order_import.found", { n: _oiFound.length }), _oiFound.length ? "" : "err");
  } catch (e) {
    _oiFindStatus(String(e.message || e), "err");
  } finally {
    _oiSetBusy(false);
  }
  _oiRenderFound();
}

function _oiRenderFound() {
  document.getElementById("oi-found-wrap").style.display = _oiFound.length ? "" : "none";
  document.getElementById("oi-fetch").style.display = _oiFound.length ? "" : "none";
  document.getElementById("oi-found").innerHTML = _oiFound.map((r, i) => `
    <tr>
      <td><input type="checkbox" class="oi-found" value="${i}" ${_oiFound.length === 1 ? "checked" : ""}
                 aria-label="${escapeHtml(r.Description || r.StudyDate)}"></td>
      <td>${escapeHtml(r.PatientName)}</td><td>${escapeHtml(r.PatientID)}</td>
      <td>${escapeHtml(formatDicomDate(r.PatientBirthDate))}</td>
      <td>${escapeHtml(formatDicomDate(r.StudyDate))}</td>
      <td>${escapeHtml(r.Modality)}</td><td>${escapeHtml(r.Description)}</td>
      <td>${escapeHtml(r.Institution)}</td><td>${escapeHtml(r.Accession)}</td>
      <td>${escapeHtml(r.Instances)}</td>
    </tr>`).join("");
}

async function oiFetch() {
  if (_oiBusy) return;
  const chosen = [...document.querySelectorAll(".oi-found:checked")].map(c => _oiFound[c.value]);
  if (!chosen.length) { toast(i18n("order_import.need_found"), "warn"); return; }
  const stop = document.getElementById("oi-stop");
  _oiSetBusy(true);
  _oiStopped = false;
  stop.style.display = "";
  let missing = 0;
  try {
    for (const [i, study] of chosen.entries()) {
      const d = await _oiJson("/api/import/fetch", {
        ..._oiFoundAE, study_uid: study.StudyUID, import_id: _oiImport ? _oiImport.import_id : "",
      });
      if (!d.ok) throw new Error(d.error || d.message);
      if (!_oiImport) _oiImport = { import_id: d.import_id, images: 0, skipped: 0, studies: [] };
      const job = await _oiFollow(d.job_id, j => _oiFindStatus(i18n("order_import.fetching", {
        study: `${i + 1}/${chosen.length}`,
        n: j.counts?.done ?? 0, total: j.counts?.total || "?",
      })));
      _oiImport = job;
      missing += Math.max(0, (job.expected || 0) - job.received);
    }
    if (missing) _oiFindStatus(i18n("order_import.fetched_missing", { n: _oiImport.images, missing }), "warn");
    else _oiFindStatus(i18n("order_import.fetched", { n: _oiImport.images }), "ok");
    // Normally it goes back to where it came from.
    if (document.getElementById("oi-ae").value === "REMOTE_AE") {
      for (const f of ["preset", "ae", "host", "port", "calling-ae"]) {
        document.getElementById(`oi-${f}`).value = document.getElementById(`oisrc-${f}`).value;
      }
      aeSyncSelector("oi");
    }
  } catch (e) {
    if (_oiStopped) _oiImport = null;
    _oiFindStatus(_oiStopped ? i18n("order_import.stopped") : String(e.message || e), "err");
  } finally {
    stop.style.display = "none";
    _oiSetBusy(false);
  }
  _oiRenderStudies();
  _oiRenderOrder();
  await _oiCheck();
}

/** Stops the retrieve; the server also deletes what this import had so far. */
async function oiStop() {
  if (!_oiImport) return;
  _oiStopped = true;
  await fetch(`/api/import/${_oiImport.import_id}`, { method: "DELETE" }).catch(() => {});
}

/** Wait for a background job; returns it when completed, otherwise throws. */
async function _oiFollow(jobId, onProgress) {
  for (;;) {
    await new Promise(r => setTimeout(r, 700));
    let res;
    try {
      res = await (await fetch(`/api/jobs/${jobId}`)).json();
    } catch { continue; }                // connection lost for a moment
    if (!res.ok) throw new Error(res.error);
    if (res.job.state === "completed") return res.job;
    if (res.job.state !== "running") throw new Error(res.job.message || res.job.state);
    onProgress(res.job);
  }
}

// ── from a CD ───────────────────────────────────────────────────────────────

/** Upload in portions, so that a whole CD does not have to fit in one request. */
async function oiUpload(input) {
  const files = [...input.files];
  input.value = "";
  if (!files.length || _oiBusy) return;
  _oiSetBusy(true);
  try {
    for (let i = 0; i < files.length;) {
      const form = new FormData();
      let bytes = 0, n = 0;
      while (i < files.length && n < _OI_BATCH_FILES && (n === 0 || bytes + files[i].size <= _OI_BATCH_BYTES)) {
        bytes += files[i].size;
        form.append("files[]", files[i]);
        i++; n++;
      }
      if (_oiImport) form.append("import_id", _oiImport.import_id);
      _oiStatus(i18n("order_import.uploading", { n: i, total: files.length }));
      const res = await fetch("/api/import", { method: "POST", body: form });
      const d = await res.json();
      if (!d.ok) {
        if (res.status === 404) _oiImport = null;
        throw new Error(d.error);
      }
      _oiImport = d;
    }
    _oiStatus(i18n("order_import.uploaded", { n: _oiImport.images, skipped: _oiImport.skipped }),
              _oiImport.images ? "ok" : "err");
  } catch (e) {
    _oiStatus(String(e.message || e), "err");
  } finally {
    _oiSetBusy(false);
  }
  _oiRenderStudies();
  await _oiCheck();
}

async function oiClear() {
  if (_oiBusy) return;
  if (_oiImport) await fetch(`/api/import/${_oiImport.import_id}`, { method: "DELETE" }).catch(() => {});
  _oiImport = null;
  _oiOrder = null;
  _oiChecks = {};
  _oiFound = [];
  _oiRenderFound();
  _oiRenderStudies();
  _oiRenderOrder();
  _oiFindStatus("");
  _oiStatus("");
}

function _oiRenderStudies() {
  const studies = _oiImport ? _oiImport.studies : [];
  document.getElementById("oi-studies-wrap").style.display = studies.length ? "" : "none";
  document.getElementById("oi-ready-title").style.display = studies.length ? "" : "none";
  document.getElementById("oi-studies").innerHTML = studies.map(s => `
    <tr>
      <td><input type="checkbox" class="oi-study" value="${escapeHtml(s.key)}" ${studies.length === 1 || s.from_pacs ? "checked" : ""}
                 onchange="_oiCheck()" aria-label="${escapeHtml(s.StudyDescription || s.StudyDate)}"></td>
      <td>${escapeHtml(s.PatientName)}</td><td>${escapeHtml(s.PatientID)}</td>
      <td>${escapeHtml(formatDicomDate(s.PatientBirthDate))}</td>
      <td>${escapeHtml(formatDicomDate(s.StudyDate))}</td>
      <td>${escapeHtml(s.modalities.join(", "))}</td>
      <td>${escapeHtml(s.StudyDescription)}</td>
      <td>${escapeHtml(s.InstitutionName)}</td>
      <td>${s.series} / ${s.images}</td>
    </tr>`).join("");
}

function _oiSelected() {
  return [...document.querySelectorAll(".oi-study:checked")].map(c => c.value);
}

function oiChooseOrder() {
  openDzWorklistModal(order => {
    _oiOrder = order;
    _oiRenderOrder();
    _oiCheck();
  });
}

function _oiRenderOrder() {
  const o = _oiOrder;
  const line = document.getElementById("oi-order");
  // Without the attribute a language change leaves the chosen order alone.
  if (o) line.removeAttribute("data-i18n");
  else line.setAttribute("data-i18n", "order_import.no_order");
  line.textContent = o
    ? [o.PatientName, o.PatientID, formatDicomDate(o.PatientBirthDate), o.Accession, o.Procedure,
       formatDicomDate(o.ScheduledDate)].filter(Boolean).join("  ·  ")
    : i18n("order_import.no_order");
  const keep = document.getElementById("oi-keep-uid");
  // What is in the PACS already always gets new UIDs, next to the original.
  const chosen = _oiSelected();
  const fromPacs = !!_oiImport && _oiImport.studies.some(s => s.from_pacs && chosen.includes(s.key));
  document.getElementById("oi-keep-row").style.display = fromPacs ? "none" : "flex";
  if (fromPacs) keep.checked = false;
  const noUid = !!o && !o.StudyInstanceUID && !fromPacs;
  if (noUid) keep.checked = true;
  keep.disabled = noUid;
  document.getElementById("oi-no-uid").style.display = noUid ? "" : "none";
}

/** Put the patient in the files next to the one in the order. */
async function _oiCheck() {
  const box = document.getElementById("oi-compare");
  const confirmRow = document.getElementById("oi-confirm-row");
  document.getElementById("oi-confirm").checked = false;
  _oiChecks = {};
  _oiRenderOrder();
  box.innerHTML = "";
  confirmRow.style.display = "none";
  const studies = _oiSelected();
  if (!_oiImport || !_oiOrder || !studies.length) return;
  const d = await _oiJson(`/api/import/${_oiImport.import_id}/check`, { studies, order: _oiOrder });
  if (!d.ok) { _oiStatus(d.error, "err"); return; }
  const badge = { same: "badge-ok", similar: "badge-warn", differs: "badge-err", unknown: "badge-pending" };
  const show = (field, v) => field === "PatientBirthDate" ? formatDicomDate(v) : v;
  // Studies of the same patient give the same table; show it once.
  const tables = new Set(d.comparisons.map(c => c.fields.map(f => `<tr>
      <td>${escapeHtml(i18n(`order_import.field_${f.field}`))}</td>
      <td>${escapeHtml(show(f.field, f.file) || "–")}</td><td>${escapeHtml(show(f.field, f.order) || "–")}</td>
      <td><span class="${badge[f.result]}">${escapeHtml(i18n(
        f.field === "PatientID" && f.result === "unknown" ? "order_import.result_other_id" : `order_import.result_${f.result}`))}</span></td>
    </tr>`).join("")));
  box.innerHTML = [...tables].map(rows => `<table class="sr-flat-table" style="margin-top:10px"><thead><tr>
      <th></th><th>${escapeHtml(i18n("order_import.in_files"))}</th><th>${escapeHtml(i18n("order_import.in_order"))}</th><th></th>
    </tr></thead><tbody>${rows}</tbody></table>`).join("");
  confirmRow.style.display = d.mismatch ? "" : "none";
  _oiChecks = d;
}

async function oiSend() {
  if (_oiBusy) return;
  const studies = _oiSelected();
  if (!_oiImport || !studies.length) { toast(i18n("order_import.need_files"), "warn"); return; }
  if (!_oiOrder) { toast(i18n("order_import.need_order"), "warn"); return; }
  const confirmed = document.getElementById("oi-confirm").checked;
  if (_oiChecks.mismatch && !confirmed) { toast(i18n("order_import.need_confirm"), "warn"); return; }
  const ae = getAE("oi");
  if (!ae) return;
  _oiSetBusy(true);
  try {
    const url = `/api/import/${_oiImport.import_id}/send`;
    const body = {
      ...ae, studies, order: _oiOrder, confirmed,
      study_uid: document.getElementById("oi-keep-uid").checked ? "keep" : "order",
    };
    let d = await _oiJson(url, body);
    if (!d.ok && d.missing) {
      if (!confirm(i18n("order_import.confirm_missing", { n: d.missing }))) return;
      d = await _oiJson(url, { ...body, accept_incomplete: true });
    }
    if (!d.ok) throw new Error(d.error || d.message);
    const job = await _oiFollow(d.job_id, j => _oiStatus(j.phase === "confirm"
      ? i18n("order_import.confirming")
      : i18n("order_import.sending", { n: j.done, total: j.total })));
    const text = [i18n("order_import.sent", { n: job.sent, ae: ae.ae_title })];
    let level = "ok";
    if (job.listed === null) {
      text.push(i18n("order_import.not_listed_unknown"));
      level = "warn";
    } else if (job.listed < job.sent) {
      text.push(i18n("order_import.not_listed", { n: job.listed, total: job.sent }));
      level = "warn";
    } else if (job.listed) {
      text.push(i18n("order_import.listed"));
    }
    if (job.late) {
      text.push(i18n("order_import.late", { n: job.late }));
      level = "warn";
    }
    _oiStatus(text.join(" "), level);
    // What was not chosen stays, for another order.
    _oiImport.studies = _oiImport.studies.filter(s => !studies.includes(s.key));
    if (!job.remaining) _oiImport = null;
    _oiOrder = null;
    _oiFound = [];
    _oiFindStatus("");
    _oiRenderFound();
    _oiRenderStudies();
    await _oiCheck();
  } catch (e) {
    _oiStatus(String(e.message || e), "err");
  } finally {
    _oiSetBusy(false);
  }
}
