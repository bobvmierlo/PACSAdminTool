// tabs.js — Tab navigation
// Extracted from index.html; loaded as a plain script (shared global scope, no modules).
// ─────────────────────────────────────────────────────────────────
// 2. Tab navigation
// ─────────────────────────────────────────────────────────────────

// The default menu: [tab, hidden under Advanced]. Keep the order the same
// as the buttons in index.html. Users can change both under My Preferences;
// their choice is stored as nav_layout {order: [...], advanced: [...]}.
const NAV_DEFAULT = [
  ["dashboard", false],
  // find
  ["cfind", false], ["dmwl", false], ["diagnose", false],
  // send and receive
  ["cstore", false], ["order_import", false], ["commit", true], ["iocm", true],
  ["scp", false], ["dicomweb", true], ["hl7", false],
  // view and create files
  ["inspector", false], ["validator", false], ["sr_viewer", false],
  ["dicomize", false], ["kos_creator", true], ["dicomdir", false],
  // de-identify
  ["anonymizer", false], ["relay", false], ["uid_remap", true],
  // the program itself
  ["settings", false], ["logs", false], ["help", false], ["about", false],
];
// These cannot be hidden: the start page, and the way back to this choice.
const NAV_FIXED = ["dashboard", "settings"];

// Headings in the menu (nav.group_*). Tabs without a group get no heading.
const NAV_GROUPS = {
  find:  ["cfind", "dmwl", "diagnose"],
  send:  ["cstore", "order_import", "commit", "iocm", "scp", "dicomweb", "hl7"],
  files: ["inspector", "validator", "sr_viewer", "dicomize", "kos_creator", "dicomdir"],
  deid:  ["anonymizer", "relay", "uid_remap"],
};
// The last tabs of the menu stand at the bottom when they are these.
const NAV_END = ["settings", "logs", "help", "about"];

/** The user's menu as [{id, advanced}]. Tabs the saved layout does not
 *  know (added in a later version) go after their neighbour in the default. */
function navLayout() {
  const saved    = userSettings.nav_layout || {};
  const defaults = NAV_DEFAULT.map(([id]) => id);
  if (!Array.isArray(saved.order) || !saved.order.length) {
    return NAV_DEFAULT.map(([id, advanced]) => ({ id, advanced }));
  }
  const order  = [...new Set(saved.order)].filter(id => defaults.includes(id));
  const known  = new Set(order);
  const hidden = new Set(saved.advanced || []);
  NAV_DEFAULT.forEach(([id, advanced], i) => {
    if (known.has(id)) return;
    order.splice(i ? order.indexOf(defaults[i - 1]) + 1 : 0, 0, id);
    if (advanced) hidden.add(id);
  });
  return order.map(id => ({ id, advanced: hidden.has(id) && !NAV_FIXED.includes(id) }));
}

function _tabBtn(name) {
  return document.querySelector(`.tab-btn[data-tab="${name}"]`);
}

function _tabLabel(name) {
  const btn = _tabBtn(name);
  return (btn.querySelector("[data-i18n]") || btn).textContent.trim();
}

function showTab(name) {
  if (!NAV_DEFAULT.some(([id]) => id === name)) name = "dashboard";

  // Hide all panels and deactivate all buttons
  document.querySelectorAll(".tab-panel").forEach(p => p.classList.remove("active"));
  document.querySelectorAll(".tab-btn").forEach(b => {
    b.classList.remove("active");
    b.removeAttribute("aria-current");
  });

  // Show the chosen panel and mark its button active
  document.getElementById("tab-" + name).classList.add("active");
  _tabBtn(name).classList.add("active");
  _tabBtn(name).setAttribute("aria-current", "page");
  // The open tab always has its button, also when it belongs under Advanced
  // and was opened from another tab.
  applyTabVisibility();
  _tabBtn(name).scrollIntoView({ block: "nearest", inline: "nearest" });

  // Page title; on a phone also close the menu
  document.getElementById("page-title").textContent = _tabLabel(name);
  document.getElementById("tab-content").scrollTop = 0;
  document.getElementById("tab-bar").classList.remove("mobile-open");

  localStorage.setItem("activeTab", name);

  if (name === "logs")      initLogViewer();
  if (name === "dashboard") loadDashboard();
  if (name === "scp")       loadSCPStudies();
  if (name === "dicomize")  dzLoadPresets();
  if (name === "relay")     relayInit();
  if (name === "diagnose")  diagInit();
}

function _navGroup(id) {
  return Object.keys(NAV_GROUPS).find(g => NAV_GROUPS[g].includes(id)) || "";
}

/** Put the buttons in the user's order: the tabs under their headings, the
 *  tabs under Advanced after its button, and the program tabs at the bottom. */
function applyNavLayout() {
  const layout = navLayout();
  const main   = layout.filter(t => !t.advanced).map(t => t.id);
  const end    = [];
  while (main.length && NAV_END.includes(main[main.length - 1])) end.unshift(main.pop());

  // Headings only make sense while every group is in one piece.
  const starts   = main.filter((id, i) => !i || _navGroup(id) !== _navGroup(main[i - 1]));
  const groups   = starts.map(_navGroup);
  const headings = new Set(groups).size === groups.length && groups.lastIndexOf("") <= 0;

  const nodes = [];
  main.forEach(id => {
    const group = _navGroup(id);
    if (headings && group && starts.includes(id)) {
      const title = document.createElement("div");
      title.className = "nav-group";
      title.textContent = i18n("nav.group_" + group);
      nodes.push(title);
    }
    nodes.push(_tabBtn(id));
  });
  const advanced = layout.filter(t => t.advanced).map(t => _tabBtn(t.id));
  const last     = end.map(_tabBtn);
  // Look the buttons up first: replaceChildren takes them out of the page.
  document.getElementById("nav-main").replaceChildren(...nodes);
  document.getElementById("nav-advanced").replaceChildren(...advanced);
  document.getElementById("nav-end").replaceChildren(...last);
  applyTabVisibility();
}

function applyTabVisibility() {
  const show   = userSettings.show_advanced_tabs || false;
  const hidden = navLayout().filter(t => t.advanced).map(t => t.id);
  document.querySelectorAll(".tab-btn[data-tab]").forEach(btn => {
    const hide = hidden.includes(btn.dataset.tab) && !show && !btn.classList.contains("active");
    btn.style.display = hide ? "none" : "";
  });
  const toggle = document.getElementById("advanced-tabs-toggle");
  toggle.style.display = hidden.length ? "" : "none";
  document.getElementById("nav-sign").textContent = show ? "\u2212" : "+";
  toggle.title = i18n("nav.advanced_tip", { tabs: hidden.map(_tabLabel).join(" · ") });
  toggle.setAttribute("aria-expanded", String(show));
  // Sync the My Preferences checkbox
  const cb = document.getElementById("pref-show-advanced-tabs");
  if (cb) cb.checked = show;
}

// Called by the "▸ Advanced" button in the menu (toggles)
async function toggleAdvancedTabs() {
  userSettings.show_advanced_tabs = !userSettings.show_advanced_tabs;
  applyTabVisibility();
  await _patchUserSettings({ show_advanced_tabs: userSettings.show_advanced_tabs });
}

// Called by the checkbox in My Preferences (reads checkbox state directly)
async function setAdvancedTabsFromCheckbox(cb) {
  userSettings.show_advanced_tabs = cb.checked;
  applyTabVisibility();
  await _patchUserSettings({ show_advanced_tabs: userSettings.show_advanced_tabs });
}

// ── Menu editor (Settings → My Preferences) ──────────────────

let _navSaveTimer = null;

function _navSave(layout) {
  userSettings.nav_layout = layout;
  applyNavLayout();
  renderNavEditor();
  // A few clicks in a row are saved once
  const status = document.getElementById("nav-status");
  status.textContent = "";
  clearTimeout(_navSaveTimer);
  _navSaveTimer = setTimeout(async () => {
    const ok = await _patchUserSettings({ nav_layout: userSettings.nav_layout });
    status.textContent = i18n(ok ? "nav.saved" : "nav.save_failed");
    status.style.color = ok ? "#16a34a" : "#dc2626";
  }, 400);
}

function _navStore(tabs) {
  _navSave({ order: tabs.map(t => t.id), advanced: tabs.filter(t => t.advanced).map(t => t.id) });
}

function navReset() { _navSave({}); }

/** Move tab *id* to position *to*. */
function navMove(id, to) {
  const tabs = navLayout();
  const from = tabs.findIndex(t => t.id === id);
  if (to < 0 || to >= tabs.length || to === from) return;
  tabs.splice(to, 0, tabs.splice(from, 1)[0]);
  _navStore(tabs);
}

function navSetAdvanced(id, advanced) {
  _navStore(navLayout().map(t => (t.id === id ? { id, advanced } : t)));
}

function renderNavEditor() {
  const list = document.getElementById("nav-editor");
  const tabs = navLayout();
  list.innerHTML = tabs.map(({ id, advanced }, i) => {
    const name = _tabLabel(id);
    const tip  = key => escapeHtml(i18n(key, { tab: name }));
    return `<li draggable="true" data-id="${id}">
      <span class="nav-grip" aria-hidden="true">⠿</span>
      <span class="nav-name">${escapeHtml(name)}</span>
      ${NAV_FIXED.includes(id)
        ? `<span style="font-size:12px; color:#888">${escapeHtml(i18n("nav.fixed"))}</span>`
        : `<select aria-label="${tip("nav.visibility")}">
             <option value="0">${escapeHtml(i18n("nav.always"))}</option>
             <option value="1" ${advanced ? "selected" : ""}>${escapeHtml(i18n("nav.under_advanced"))}</option>
           </select>`}
      <button class="btn" data-step="-1" title="${tip("nav.move_up")}" aria-label="${tip("nav.move_up")}" ${i ? "" : "disabled"}>↑</button>
      <button class="btn" data-step="1" title="${tip("nav.move_down")}" aria-label="${tip("nav.move_down")}" ${i < tabs.length - 1 ? "" : "disabled"}>↓</button>
    </li>`;
  }).join("");

  list.querySelectorAll("li").forEach((li, i) => {
    const id = li.dataset.id;
    li.querySelector("select")?.addEventListener("change", e => {
      navSetAdvanced(id, e.target.value === "1");
      list.querySelector(`[data-id="${id}"] select`).focus();
    });
    li.querySelectorAll("[data-step]").forEach(btn => btn.addEventListener("click", () => {
      navMove(id, i + Number(btn.dataset.step));
      // Keep the focus on the moved tab, so the key can be pressed again
      const row = list.querySelector(`[data-id="${id}"]`);
      (row.querySelector(`[data-step="${btn.dataset.step}"]:not(:disabled)`)
        || row.querySelector("[data-step]:not(:disabled)")).focus();
    }));
    li.addEventListener("dragstart", e => {
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", id);
      li.classList.add("dragging");
    });
    li.addEventListener("dragend", () => renderNavEditor());
  });
}

// While dragging, the row moves along; dropping it saves the new order.
(function () {
  const list = document.getElementById("nav-editor");
  list.addEventListener("dragover", e => {
    const dragged = list.querySelector(".dragging");
    if (!dragged) return;
    e.preventDefault();
    const over = e.target.closest("li");
    if (!over || over === dragged) return;
    const box = over.getBoundingClientRect();
    over[e.clientY > box.top + box.height / 2 ? "after" : "before"](dragged);
  });
  list.addEventListener("drop", e => {
    const dragged = list.querySelector(".dragging");
    if (!dragged) return;
    e.preventDefault();
    navMove(dragged.dataset.id, [...list.children].indexOf(dragged));
  });
})();

function toggleMobileNav() {
  document.getElementById("tab-bar").classList.toggle("mobile-open");
}

function showHL7Tab(sub) {
  document.getElementById("hl7-send-panel").style.display    = sub === "send"    ? "block" : "none";
  document.getElementById("hl7-recv-panel").style.display    = sub === "recv"    ? "block" : "none";
  document.getElementById("hl7-inspect-panel").style.display = sub === "inspect" ? "block" : "none";
  document.getElementById("hl7-send-btn").classList.toggle("active",    sub === "send");
  document.getElementById("hl7-recv-btn").classList.toggle("active",    sub === "recv");
  document.getElementById("hl7-inspect-btn").classList.toggle("active", sub === "inspect");
}

