// logs.js — Log viewer tab
// Extracted from index.html; loaded as a plain script (shared global scope, no modules).
// ─────────────────────────────────────────────────────────────────
// Log Viewer
// ─────────────────────────────────────────────────────────────────

let _logRefreshTimer   = null;
let _logViewerReady    = false;   // true once file list has been loaded

async function initLogViewer() {
  initAuditCard();
  if (_logViewerReady) return;   // already initialised – just re-use current selection
  try {
    const res  = await fetch("/api/logs/files");
    const data = await res.json();
    if (!data.ok) {
      document.getElementById("log-meta").textContent = data.error;
      return;
    }
    const sel = document.getElementById("log-file-select");
    sel.innerHTML = "";
    for (const f of data.files) {
      const opt  = document.createElement("option");
      opt.value  = f.name;
      const kb   = f.size < 1024
                   ? f.size + " B"
                   : f.size < 1048576
                     ? (f.size / 1024).toFixed(1) + " KB"
                     : (f.size / 1048576).toFixed(1) + " MB";
      opt.textContent = `${f.name}  (${kb})`;
      sel.appendChild(opt);
    }
    _logViewerReady = true;
    if (data.files.length > 0) loadLogContent();
  } catch (e) {
    console.error("Log viewer init error:", e);
  }
}

async function loadLogContent() {
  const file   = document.getElementById("log-file-select").value;
  const lines  = document.getElementById("log-lines-select").value;
  const filter = document.getElementById("log-filter-input").value.trim();
  const level  = document.getElementById("log-level-select").value;
  if (!file) return;

  let url = `/api/logs/content?file=${encodeURIComponent(file)}&lines=${lines}`;
  if (filter) url += `&filter=${encodeURIComponent(filter)}`;

  const box  = document.getElementById("log-viewer-content");
  const meta = document.getElementById("log-meta");
  box.textContent = "Loading…";

  try {
    const res  = await fetch(url);
    const data = await res.json();
    if (!data.ok) {
      box.textContent = "Error: " + data.error;
      meta.textContent = "";
      return;
    }
    // Client-side level filter: log format has "  LEVEL  " as a fixed column.
    // Match "  LEVEL" (two leading spaces + level name) case-insensitively.
    let displayed = data.lines;
    if (level) {
      const token = "  " + level;
      displayed = data.lines.filter(ln => ln.toUpperCase().includes(token));
    }
    box.textContent = displayed.join("\n");
    box.scrollTop   = box.scrollHeight;
    const levelNote = level ? ` (${level} filter: ${displayed.length} shown)` : "";
    meta.textContent = `${data.returned} of ${data.total} lines${levelNote}`;
  } catch (e) {
    box.textContent = "Error loading log: " + e;
    meta.textContent = "";
  }
}

function scheduleLogRefresh() {
  clearTimeout(_logRefreshTimer);
  _logRefreshTimer = setTimeout(loadLogContent, 400);
}


// ─────────────────────────────────────────────────────────────────
// Audit log: check for tampering, and settings changes (admins only)
// ─────────────────────────────────────────────────────────────────

function initAuditCard() {
  const admin = _currentUser && _currentUser.role === "admin";
  document.getElementById("audit-card").style.display = admin ? "" : "none";
  if (admin) loadAuditChanges();
}

async function verifyAuditLog() {
  const box = document.getElementById("audit-verify-result");
  box.textContent = i18n("logs.audit_checking");
  box.style.color = "";
  let d;
  try {
    d = await (await fetch("/api/audit/verify", { method: "POST" })).json();
  } catch (e) { box.textContent = String(e); return; }
  if (!d.ok) { box.textContent = d.error; return; }
  const time = ts => ts ? new Date(ts).toLocaleString() : "–";
  const lines = [i18n(d.intact ? "logs.audit_intact" : "logs.audit_broken",
                      { n: d.records, problems: d.problem_count, first: time(d.first), last: time(d.last) })];
  if (d.older_removed)   lines.push(i18n("logs.audit_older_removed", { n: d.older_removed }));
  if (d.unsealed_before) lines.push(i18n("logs.audit_unsealed", { n: d.unsealed_before }));
  d.problems.forEach(p => lines.push("• " + i18n(`logs.audit_problem_${p.kind}`,
    { file: p.file, line: p.line, time: time(p.ts) })));
  box.textContent = lines.join("\n");
  box.style.color = d.intact ? "#16a34a" : "#dc2626";
}

async function loadAuditChanges() {
  const tbody = document.getElementById("audit-changes");
  let d;
  try {
    d = await (await fetch("/api/audit/changes?limit=100")).json();
  } catch { return; }
  if (!d.ok) return;
  const show = v => v === null || v === undefined ? "–" : typeof v === "string" ? v : JSON.stringify(v);
  tbody.innerHTML = d.entries.flatMap(e => e.detail.changes.map(c => `<tr>
    <td style="white-space:nowrap">${escapeHtml(new Date(e.ts).toLocaleString())}</td>
    <td>${escapeHtml(e.user || "")}</td>
    <td>${escapeHtml((e.detail.name ? e.detail.name + " › " : "") + c.key)}</td>
    <td style="word-break:break-word">${escapeHtml(show(c.old))}</td>
    <td style="word-break:break-word">${escapeHtml(show(c.new))}</td></tr>`)).join("")
    || `<tr><td colspan="5" style="color:#888">${escapeHtml(i18n("logs.no_changes"))}</td></tr>`;
}
