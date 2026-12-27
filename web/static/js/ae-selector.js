// ae-selector.js — AE Selector widget (reused across tabs)
// Extracted from index.html; loaded as a plain script (shared global scope, no modules).
// ─────────────────────────────────────────────────────────────────
// 4. AE Selector widget (reused across tabs)
// ─────────────────────────────────────────────────────────────────

// Each AE selector is a div that gets filled with a preset dropdown
// and manual AE title / host / port fields.
// `containerId` is the div to inject into; `prefix` is a unique ID prefix.
// Selectors for a node that somebody else connects to have no calling AE title.
const AE_SELECTORS = [
  ["ae-cfind", "cfind"], ["ae-diag", "diag"],
  ["ae-diag-target", "diag-target", { calling: false }],
  ["ae-diag-reference", "diag-reference", { calling: false }],
  ["ae-cstore", "cstore"], ["ae-oisrc", "oisrc"], ["ae-oi", "oi"], ["ae-dmwl", "dmwl"],
  ["ae-commit", "commit"], ["ae-iocm", "iocm"],
];

function buildAESelector(containerId, prefix, { calling = true } = {}) {
  const container = document.getElementById(containerId);
  container.innerHTML = `
    <div class="ae-selector" id="${prefix}-selector">
      <div class="field preset-field">
        <label>${i18n("common.preset")}</label>
        <div style="display:flex;align-items:center;gap:6px">
          <select id="${prefix}-preset" onchange="loadPreset('${prefix}')">
            <option value="">${i18n("common.manual")}</option>
          </select>
          <span class="ae-dot" id="${prefix}-ae-dot" title=""></span>
        </div>
      </div>
      <span class="ae-line" id="${prefix}-ae-line"></span>
      <div class="ae-fields">
      <div class="field"><label>${i18n("common.ae_title")}</label><input id="${prefix}-ae" value="REMOTE_AE"></div>
      <div class="field"><label>${i18n("common.host")}</label><input id="${prefix}-host" value="127.0.0.1"></div>
      <div class="field" style="max-width:90px"><label>${i18n("common.port")}</label><input id="${prefix}-port" type="number" min="1" max="65535" value="104"></div>
      ${calling ? `<div class="field"><label title="${escapeHtml(i18n("common.calling_ae_hint"))}">${i18n("common.calling_ae")}</label>
        <input id="${prefix}-calling-ae" title="${escapeHtml(i18n("common.calling_ae_hint"))}"
               placeholder="${escapeHtml((appConfig.local_ae || {}).ae_title || "")}"></div>` : ""}
      </div>
      <div class="ae-buttons">
        ${calling ? `<button class="btn" onclick="openConnTest(getAE('${prefix}'))">${i18n("conntest.button")}</button>` : ""}
        <button class="btn ae-line" onclick="aeShowFields('${prefix}')">${i18n("common.change")}</button>
      </div>
    </div>`;
  // Fields changed by hand no longer belong to the chosen preset.
  ["ae", "host", "port"].forEach(f => document.getElementById(`${prefix}-${f}`)
    .addEventListener("input", () => { document.getElementById(`${prefix}-preset`).value = ""; }));
}

/** One line when a preset is chosen, all fields otherwise. */
function aeSyncSelector(prefix) {
  const value = f => document.getElementById(`${prefix}-${f}`)?.value.trim() || "";
  const calling = value("calling-ae");
  document.getElementById(`${prefix}-ae-line`).textContent =
    `${value("ae")}, ${value("host")}:${value("port")}` +
    (calling ? ` · ${i18n("common.calling_ae")}: ${calling}` : "");
  document.getElementById(`${prefix}-selector`).classList.toggle("closed", !!value("preset"));
}

function aeShowFields(prefix) {
  document.getElementById(`${prefix}-selector`).classList.remove("closed");
  document.getElementById(`${prefix}-ae`).focus();
}

// Refresh all preset <select> elements with current config
function refreshAllPresetDropdowns() {
  const sysPresets  = appConfig.remote_aes   || [];
  const userPresets = userSettings.remote_aes || [];
  document.querySelectorAll("[id$='-preset']").forEach(sel => {
    // Skip DICOMweb preset selects (handled by dwRefreshPresets)
    if (sel.id === "dw-preset-select") return;
    const current = sel.value;
    sel.innerHTML = `<option value="">${i18n("common.manual")}</option>`;
    if (sysPresets.length > 0) {
      const grp = document.createElement("optgroup");
      grp.label = i18n("settings.system_presets");
      sysPresets.forEach(ae => {
        const opt = document.createElement("option");
        opt.value = "sys:" + ae.name;
        opt.textContent = ae.name;
        grp.appendChild(opt);
      });
      sel.appendChild(grp);
    }
    if (userPresets.length > 0) {
      const grp = document.createElement("optgroup");
      grp.label = i18n("settings.user_presets");
      userPresets.forEach(ae => {
        const opt = document.createElement("option");
        opt.value = "usr:" + ae.name;
        opt.textContent = ae.name;
        grp.appendChild(opt);
      });
      sel.appendChild(grp);
    }
    sel.value = current;  // restore previous selection if still valid
    if (sel.selectedIndex < 0) sel.value = "";
    const prefix = sel.id.slice(0, -"-preset".length);
    if (document.getElementById(prefix + "-selector")) aeSyncSelector(prefix);
  });
  document.querySelectorAll("input[id$='-calling-ae']").forEach(el => {
    el.placeholder = (appConfig.local_ae || {}).ae_title || "";
  });
  renderMonitorNodes();
  cfindRefreshPresetDropdown();
}

function loadPreset(prefix) {
  const val  = document.getElementById(prefix + "-preset").value;
  if (!val) { aeSyncSelector(prefix); return; }
  let ae;
  if (val.startsWith("usr:")) {
    const name = val.slice(4);
    ae = (userSettings.remote_aes || []).find(a => a.name === name);
  } else {
    const name = val.startsWith("sys:") ? val.slice(4) : val;
    ae = (appConfig.remote_aes || []).find(a => a.name === name);
  }
  if (!ae) return;
  document.getElementById(prefix + "-ae").value   = ae.ae_title;
  document.getElementById(prefix + "-host").value = ae.host;
  document.getElementById(prefix + "-port").value = ae.port;
  aeSyncSelector(prefix);
  // Sync health dot key and restore any cached health state
  const dot = document.getElementById(prefix + "-ae-dot");
  if (dot) {
    const key = _aeKey(ae);
    dot.dataset.aeKey = key;
    const state = _aeHealth[key];
    dot.className = "ae-dot" + (state ? " " + state : "");
    dot.title = state === "ok" ? "Reachable" : state === "err" ? "Unreachable" : "";
  }
}

// Validate and parse a port string.  Returns the numeric port (1-65535)
// or null if the value is not a valid port number.
function parsePort(value, fallback) {
  const n = parseInt(value, 10);
  if (isNaN(n) || n < 1 || n > 65535) return null;
  return n;
}

// Read the AE fields for a given prefix into a plain object
function getAE(prefix) {
  const portStr = document.getElementById(prefix + "-port").value;
  const port = parsePort(portStr);
  if (port === null) {
    toast(i18n("common.invalid_port", {port: portStr}), "err");
    return null;
  }
  const ae = {
    ae_title: document.getElementById(prefix + "-ae").value.trim(),
    host:     document.getElementById(prefix + "-host").value.trim(),
    port:     port,
  };
  // Left out when empty: the server then uses the local AE title.
  const calling = document.getElementById(prefix + "-calling-ae");
  if (calling && calling.value.trim()) ae.calling_ae = calling.value.trim();
  return ae;
}

