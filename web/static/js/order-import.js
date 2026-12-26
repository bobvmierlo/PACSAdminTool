// order-import.js — Import outside images and attach them to a worklist order.
// Plain script (shared global scope, no modules).

let _oiImport = null;     // {import_id, images, skipped, studies} from the server
let _oiOrder  = null;     // the chosen worklist row
let _oiChecks = {};       // study key → comparison with the order
let _oiBusy   = false;

const _OI_BATCH_FILES = 100;
const _OI_BATCH_BYTES = 64 * 1024 * 1024;

function _oiStatus(text, level) {
  const el = document.getElementById("oi-status");
  el.textContent = text;
  el.style.color = level === "err" ? "#dc2626" : level === "ok" ? "#16a34a" : "#888";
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
  _oiRenderStudies();
  _oiRenderOrder();
  _oiStatus("");
}

function _oiRenderStudies() {
  const studies = _oiImport ? _oiImport.studies : [];
  document.getElementById("oi-studies-wrap").style.display = studies.length ? "" : "none";
  document.getElementById("oi-studies").innerHTML = studies.map(s => `
    <tr>
      <td><input type="checkbox" class="oi-study" value="${escapeHtml(s.key)}" ${studies.length === 1 ? "checked" : ""}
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
  const noUid = !!o && !o.StudyInstanceUID;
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
    const d = await _oiJson(`/api/import/${_oiImport.import_id}/send`, {
      ...ae, studies, order: _oiOrder, confirmed,
      study_uid: document.getElementById("oi-keep-uid").checked ? "keep" : "order",
    });
    if (!d.ok) throw new Error(d.error || d.message);
    for (;;) {
      await new Promise(r => setTimeout(r, 700));
      const res = await (await fetch(`/api/jobs/${d.job_id}`)).json();
      if (!res.ok) throw new Error(res.error);
      const job = res.job;
      if (job.state === "running") {
        _oiStatus(i18n("order_import.sending", { n: job.done, total: job.total }));
        continue;
      }
      if (job.state !== "completed") throw new Error(job.message);
      _oiStatus(i18n("order_import.sent", { n: job.sent, ae: ae.ae_title }), "ok");
      // What was not chosen stays, for another order.
      _oiImport.studies = _oiImport.studies.filter(s => !studies.includes(s.key));
      if (!job.remaining) _oiImport = null;
      _oiOrder = null;
      _oiRenderStudies();
      _oiRenderOrder();
      await _oiCheck();
      break;
    }
  } catch (e) {
    _oiStatus(String(e.message || e), "err");
  } finally {
    _oiSetBusy(false);
  }
}
