// hl7-templates.js — HL7 template loading
// Extracted from index.html; loaded as a plain script (shared global scope, no modules).
// ─────────────────────────────────────────────────────────────────
// 11. HL7 Templates (loaded from server, not hardcoded)
// ─────────────────────────────────────────────────────────────────

// In-memory cache of templates fetched from /api/hl7/templates.
// Format: [ { name, description, filename }, ... ]
// The body is fetched separately when the user clicks Load Template.
let hl7TemplateList = [];

async function refreshHL7Templates() {
  // Fetch the list of available templates from the server.
  // The server reads these from hl7_templates/*.hl7 on disk, so adding
  // or editing a file and clicking Refresh is all that's needed.
  const sel = document.getElementById("hl7-template");
  const prev = sel.value;   // remember what was selected

  try {
    const res  = await fetch("/api/hl7/templates");
    hl7TemplateList = await res.json();

    sel.innerHTML = "";
    for (const [key, custom] of [["hl7.saved_messages", true], ["hl7.standard_messages", false]]) {
      const list = hl7TemplateList.filter(t => t.custom === custom);
      if (!list.length) continue;
      const grp = document.createElement("optgroup");
      grp.label = i18n(key);
      list.forEach(t => {
        const opt = document.createElement("option");
        opt.value       = t.filename;   // use filename as the stable key
        opt.textContent = t.name;
        grp.appendChild(opt);
      });
      sel.appendChild(grp);
    }

    // Restore previous selection if it still exists
    if (prev && [...sel.options].some(o => o.value === prev)) {
      sel.value = prev;
    }

    // Show description for currently selected template
    updateTemplateDesc();

  } catch (e) {
    sel.innerHTML = '<option value="">(failed to load templates)</option>';
    appendLog("log-hl7-send", now(), `Could not load templates: ${e}`, "err");
  }
}

function updateTemplateDesc() {
  // Show the description of the selected template below the dropdown
  const sel      = document.getElementById("hl7-template");
  const filename = sel.value;
  const tmpl     = hl7TemplateList.find(t => t.filename === filename);
  const desc     = tmpl ? tmpl.description : "";
  const dest     = tmpl && tmpl.host ? `→ ${tmpl.host}:${tmpl.port || 2575}` : "";
  document.getElementById("hl7-template-desc").textContent = [desc, dest].filter(Boolean).join("  ");
  document.getElementById("hl7-template-delete").style.display = tmpl && tmpl.custom ? "" : "none";
}

// ── Fill-in fields ───────────────────────────────────────────────
// The message keeps its {fields}; the server fills them when it is sent.

const _HL7_FIELDS = {
  pid: "hl7-pid", name: "hl7-pname", dob: "hl7-dob", sex: "hl7-sex", acc: "hl7-acc",
  proc_code: "hl7-code", proc_desc: "hl7-desc", modality: "hl7-mod", study_uid: "hl7-suid",
  sending_app: "hl7-sapp", sending_fac: "hl7-sfac", recv_app: "hl7-rapp", recv_fac: "hl7-rfac",
  assigning_auth: "hl7-auth",
};
// Other names for the same field, as in hl7_module/placeholders.py.
const _HL7_ALIASES = {
  accession: "acc", patient_id: "pid", patient_name: "name", birth_date: "dob",
  timestamp: "ts", control_id: "msgid",
};
const _HL7_AUTOMATIC = ["ts", "msgid"];

/** Names of the fields in the message that need a value. */
function _hl7Placeholders() {
  const text = document.getElementById("hl7-message").value;
  const names = [...text.matchAll(/\{([a-z][a-z0-9_]*)\}/g)].map(m => _HL7_ALIASES[m[1]] || m[1]);
  return [...new Set(names)].filter(n => !_HL7_AUTOMATIC.includes(n));
}

/** Input boxes for fields that have no place on the form, such as {ward}. */
function hl7RenderExtraFields() {
  const box  = document.getElementById("hl7-extra-fields");
  const need = _hl7Placeholders().filter(n => !_HL7_FIELDS[n] && n !== "name_last" && n !== "name_first");
  const have = [...box.querySelectorAll("input")].map(i => i.dataset.field);
  if (need.join() === have.join()) return;
  const old = Object.fromEntries([...box.querySelectorAll("input")].map(i => [i.dataset.field, i.value]));
  box.innerHTML = need.map(n =>
    `<div class="field"><label>{${escapeHtml(n)}}</label><input data-field="${escapeHtml(n)}"></div>`).join("");
  box.querySelectorAll("input").forEach(i => { i.value = old[i.dataset.field] || ""; });
}

/** Values for the message's fields, or null when the user wants to fill in more. */
function hl7Values() {
  const values = {}, empty = [];
  for (const name of _hl7Placeholders()) {
    let value;
    if (name === "name_last" || name === "name_first") {
      value = document.getElementById("hl7-pname").value.split("^")[name === "name_last" ? 0 : 1] || "";
    } else if (_HL7_FIELDS[name]) {
      value = document.getElementById(_HL7_FIELDS[name]).value.trim();
      if (name === "dob") value = dateToDisom(value);
    } else {
      value = document.querySelector(`#hl7-extra-fields input[data-field="${name}"]`)?.value.trim() || "";
    }
    values[name] = value;
    if (!value) empty.push(`{${name}}`);
  }
  if (empty.length && !confirm(i18n("hl7.empty_fields", { fields: empty.join(", ") }))) return null;
  return values;
}

async function hl7Preview() {
  const values = hl7Values();
  if (!values) return;
  const res = await fetch("/api/hl7/send", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      preview: true, values, message: document.getElementById("hl7-message").value.trim(),
      new_control_id: document.getElementById("hl7-new-id").checked,
    }),
  });
  const d = await res.json();
  const box = document.getElementById("hl7-preview");
  box.style.display = "";
  box.textContent = d.ok ? d.message.replace(/\r/g, "\n") : (d.error || d.message);
}

// ── Saved messages ───────────────────────────────────────────────

async function hl7SaveMessage() {
  const name = document.getElementById("hl7-save-name").value.trim();
  const body = document.getElementById("hl7-message").value.trim();
  if (!body) { toast(i18n("hl7.no_message"), "warn"); return; }
  if (!name) { toast(i18n("hl7.need_name"), "warn"); return; }
  const existing = hl7TemplateList.find(t => t.custom && t.name === name);
  if (existing && !confirm(i18n("hl7.confirm_overwrite", { name }))) return;
  const withHost = document.getElementById("hl7-save-host").checked;
  const res = await fetch("/api/hl7/templates/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      name, body,
      host: withHost ? document.getElementById("hl7-host").value.trim() : "",
      port: withHost ? parsePort(document.getElementById("hl7-port").value) : null,
    }),
  });
  const d = await res.json();
  if (!d.ok) { toast(d.error, "err"); return; }
  toast(i18n("hl7.message_saved", { name }), "ok");
  await refreshHL7Templates();
  document.getElementById("hl7-template").value = d.filename;
  updateTemplateDesc();
}

async function hl7DeleteMessage() {
  const tmpl = hl7TemplateList.find(t => t.filename === document.getElementById("hl7-template").value);
  if (!tmpl || !confirm(i18n("hl7.confirm_delete", { name: tmpl.name }))) return;
  const res = await fetch(`/api/hl7/templates/${encodeURIComponent(tmpl.filename)}`, { method: "DELETE" });
  const d = await res.json();
  if (!d.ok) toast(d.error, "err");
  refreshHL7Templates();
}

// Wire up description update when user changes the dropdown
document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("hl7-template")
    .addEventListener("change", updateTemplateDesc);
  document.getElementById("hl7-message").addEventListener("input", hl7RenderExtraFields);

  // Fetch app version and data paths from the server
  fetch("/api/version")
    .then(r => r.json())
    .then(d => {
      document.getElementById("about-version-text").textContent = "Version " + (d.version || "?");
      if (d.app_dir) {
        const el = document.getElementById("about-app-dir");
        el.textContent = d.app_dir;
        el.title = "Configuration and log files location: " + d.app_dir;
      }
    })
    .catch(() => {});

  // Check for updates after a short delay (so the UI is fully ready first)
  setTimeout(checkForUpdate, 3000);
});

