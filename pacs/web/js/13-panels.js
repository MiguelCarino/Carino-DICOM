/* Sidebar workspace: panels, tab strips, loaders and showPanel/selectTab. */
"use strict";
// Each panel renders inline in the viewport-bound workspace and scrolls its own content.
// Overview leads the nav, but Services is the landing panel: an unattended screen must not show patient names.
// dlgDevPeer is not in LANDING_ORDER: a bench tool is never a landing panel, and the hidden-nav
// refusal in showPanel also blocks a #devpeer deep link on builds without the flag.
// dlgOverview is no longer a panel: its content is the top of Home (dlgServices).
const PANELS = ["dlgServices", "dlgStudies", "dlgOrders", "dlgConfig", "dlgActivity",
                "dlgDevPeer"];
// Absorbed panels survive as PANE ids so old #dlgStuck-style bookmarks and id-scoped CSS still resolve.
const PANEL_TABS = {
  // Received, Outgoing and Sent are one pane (dlgHistory) showing three folders; HIST_GROUPS says which.
  dlgStudies:  { received: "dlgHistory", outgoing: "dlgHistory", sent: "dlgHistory",
                 pending: "dlgPending", stuck: "dlgStuck" },
  dlgConfig:   { destinations: "dlgDests", routing: "dlgRouting", settings: "dlgSettings",
                 modalities: "dlgModalities", people: "dlgPeople", language: "dlgLanguage" },
  // Connections, worklist probes and worklist queries are one Troubleshooting pane (dlgTrouble).
  dlgActivity: { logs: "dlgLogs", audit: "dlgAudit", trouble: "dlgTrouble" },
};
const HIST_GROUPS = ["received", "outgoing", "sent"];
// Configuration opens on Destinations, not Settings (densest pane, holds the shutdown control).
const DEFAULT_TAB = { dlgStudies: "received", dlgConfig: "destinations", dlgActivity: "logs" };
// Last tab per panel; written only by selectTab.
const activeTab = Object.assign({}, DEFAULT_TAB);

// Settings → Language: Auto plus the five languages, the same list as the navbar's About window
// (whose copy js/14-boot.js hides). carino-lang.js owns the choice; its carino:langchange redraws this.
const LANGS = [["en", "English"], ["es", "Español"], ["pt-BR", "Português"], ["ja", "日本語"], ["ru", "Русский"]];
function renderLangPick() {
  const box = $("langPick");
  const CL = window.CarinoLang;
  if (!box || !CL) return;
  const auto = CL.mode === "auto";
  const rows = [["auto", T("Auto")]].concat(LANGS);
  box.textContent = "";
  rows.forEach(([code, name]) => {
    const on = code === "auto" ? auto : (!auto && CL.current === code);
    const b = document.createElement("button");
    b.type = "button";
    b.className = "lang-opt";
    b.setAttribute("role", "radio");
    b.setAttribute("aria-checked", on ? "true" : "false");
    const n = document.createElement("span");
    n.textContent = name;
    if (code !== "auto") n.lang = code;
    b.appendChild(n);
    if (code === "auto") {
      const now = LANGS.find(([c]) => c === CL.current);
      const sm = document.createElement("small");
      sm.textContent = now ? now[1] : CL.current;
      b.appendChild(sm);
    }
    b.addEventListener("click", () => { CL.set(code); renderLangPick(); });
    box.appendChild(b);
  });
}

// Settings → Language and size → Size: how large the whole dashboard is drawn, in this browser only.
// CSS zoom on <body>; the page fills the window by height:100% (html.ui-zoomed), which holds in the
// desktop app's older Chromium and in current browsers alike, where 100dvh would be zoomed too.
const SCALES = [80, 90, 100, 110, 125, 150, 175, 200];
const SCALE_KEY = "carino-dicom.scale";
let appliedScale = 1;
function savedScale() {
  let v = 100;
  try { v = Number(localStorage.getItem(SCALE_KEY)) || 100; } catch (e) { /* private mode: 100% */ }
  return SCALES.includes(v) ? v : 100;
}
function applyScale() {
  const want = savedScale() / 100;
  // Above 100% the layout keeps 1000px of its own width: the breakpoints see the real window, and
  // under 1000px they would still lay out two columns and a pinned panel that no longer fit.
  const z = want > 1 ? Math.max(1, Math.min(want, window.innerWidth / 1000)) : want;
  appliedScale = Math.round(z * 100) / 100;
  const root = document.documentElement;
  root.classList.toggle("ui-zoomed", appliedScale !== 1);
  root.style.setProperty("--ui-zoom", String(appliedScale));
  document.body.style.zoom = appliedScale === 1 ? "" : String(appliedScale);
  const note = $("scaleNote");
  if (note) {
    const held = Math.round(appliedScale * 100) < savedScale();
    note.hidden = !held;
    if (held) note.textContent = TF("This window is too narrow for {want}%, so it is drawn at {now}%. Widen the window for more.",
                                    { want: savedScale(), now: Math.round(appliedScale * 100) });
  }
}
function renderScalePick() {
  const box = $("scalePick");
  if (!box) return;
  const cur = savedScale();
  box.textContent = "";
  SCALES.forEach((n) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "lang-opt";
    b.setAttribute("role", "radio");
    b.setAttribute("aria-checked", n === cur ? "true" : "false");
    const s = document.createElement("span");
    s.textContent = n + "%";
    b.appendChild(s);
    if (n === 100) {
      const sm = document.createElement("small");
      sm.textContent = T("Standard");
      b.appendChild(sm);
    }
    b.addEventListener("click", () => {
      try { localStorage.setItem(SCALE_KEY, String(n)); } catch (e) { /* kept for this visit only */ }
      applyScale();
      renderScalePick();
      const again = $("scalePick") && $("scalePick").querySelector('[aria-checked="true"]');
      if (again) again.focus();
    });
    box.appendChild(b);
  });
  applyScale();                // refreshes the "too narrow" note in the current language
}
// At once (the scripts sit at the end of <body>), so the page is never drawn at the wrong size first.
applyScale();
window.addEventListener("resize", applyScale);

// Panels without tabs. Keyed by panel id.
const loaders = {
  dlgOrders: loadOrders,
  dlgDevPeer: loadDevPeer,
};
// Keyed by PANE id.
const tabLoaders = {
  dlgHistory: loadHistory, dlgPending: loadPending, dlgStuck: loadStuck,
  // Rules arrive with the config; re-offer the current destination list.
  dlgRouting: refreshRuleDests,
  // No fetch: these readouts ride on the status poll, which skips them while the pane is shut.
  dlgSettings: () => {
    if (!lastStatus) return;
    renderIndex(lastStatus.index || {});
    renderDicomweb(lastStatus.dicomweb || {});
    renderDeidState(lastStatus.deid || {});
    renderDeidKeyBox(lastStatus.deid || {});
    renderSettingsStates(lastStatus, hostIps(lastStatus));
  },
  dlgPeople: loadPeople,
  dlgLanguage: () => { renderLangPick(); renderScalePick(); },
  dlgAudit: loadAudit,
  // Lines arrive by the log poll; opening the tab only refreshes which day files can be downloaded.
  dlgLogs: () => { loadLogDays(); pollLog(); },
  // No fetch: registry comes with the config; redraw in case another tab's Save rewrote it.
  dlgModalities: () => renderMods(loadedModalities),
  // Each part keeps its own capability: connections need logs.read, the worklist parts config.read.
  dlgTrouble: () => {
    [["dlgConnections", loadConnections], ["dlgCaught", loadCaught], ["dlgAsks", loadAsks]].forEach(([id, load]) => {
      const part = $(id);
      if (!part) return;
      part.hidden = !capAllowed(part);
      if (!part.hidden) load();
    });
  },
};
let activePanel = "dlgServices";
// The panel pinned beside the one in use (null: none). Both are on screen; see "Pin beside" below.
let pinnedPanel = null;
// Is the panel on screen, in the main place or pinned beside it? Polls use it to decide what to refresh.
function panelOnScreen(panelId) { return activePanel === panelId || pinnedPanel === panelId; }

/* Landing panel by explicit order, not DOM order: Studies lists every patient's name/ID/DOB and
   Overview prints a patient name, so neither leads. Orders is early for front-desk intake. */
const LANDING_ORDER = ["dlgServices", "dlgOrders", "dlgStudies", "dlgActivity", "dlgConfig"];
function firstAllowedPanel() {
  for (const id of LANDING_ORDER) {
    // Home is open to everyone, but it is where services are run: a profile that cannot start or
    // stop one (Reception) lands on what it is for, and reaches Home from the sidebar.
    if (id === "dlgServices" && !can("services.control")) continue;
    // Settings is open to everyone for its Language tab; that alone is no place to land.
    if (id === "dlgConfig" && firstAllowedTab(id) === "language") continue;
    // The pinned panel is already on screen beside; land on another one when there is one.
    if (id === pinnedPanel) continue;
    if (navShown(id)) return id;
  }
  return "dlgServices";
}
function navShown(id) {
  const b = document.querySelector('.navbtn[data-panel="' + id + '"]');
  return !!b && !b.hidden;
}
function tabStrip(panelId) {
  const p = $(panelId);
  return p ? p.querySelector(".panel-tabs") : null;
}
function tabButton(panelId, tabId) {
  const strip = tabStrip(panelId);
  return strip ? strip.querySelector('.hist-tab[data-tab="' + tabId + '"]') : null;
}
function firstAllowedTab(panelId) {
  const strip = tabStrip(panelId);
  const b = strip && strip.querySelector(".hist-tab[data-tab]:not([hidden])");
  return b ? b.dataset.tab : null;
}

/* opts.load:false lets applyCapabilities() repair strips in CLOSED panels without firing their
   loaders (most carry no can() guard); fetching belongs to opening a panel or clicking a tab. */
function selectTab(panelId, tabId, opts) {
  const tabs = PANEL_TABS[panelId];
  if (!tabs) return;
  const load = !opts || opts.load !== false;
  // Refuse a forbidden tab like showPanel refuses a panel: every tab is a deep link
  // (e.g. #configuration/settings would expose the shutdown control).
  const wanted = tabButton(panelId, tabId);
  if (!wanted || wanted.hidden) tabId = firstAllowedTab(panelId);
  if (!tabId) return;                       // no tab in this panel is allowed
  activeTab[panelId] = tabId;
  const strip = tabStrip(panelId);
  if (strip) {
    strip.querySelectorAll(".hist-tab[data-tab]").forEach((b) => {
      const on = b.dataset.tab === tabId;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;             // roving tabindex: one stop per strip
    });
  }
  // Several tabs may share a pane, so compare panes, not tab ids.
  const shown = tabs[tabId];
  new Set(Object.values(tabs)).forEach((paneId) => {
    const pane = $(paneId);
    if (pane) pane.hidden = paneId !== shown;
  });
  if (panelId === "dlgStudies" && HIST_GROUPS.includes(tabId)) histGroup = tabId;
  if (load && panelOnScreen(panelId)) runPanelLoader(panelId);
}

// Repair every strip unconditionally (covers a forbidden active tab and a missing one). Silent: no loads, no hash write.
function normalizeTabs() {
  Object.keys(PANEL_TABS).forEach((panelId) => {
    const strip = tabStrip(panelId);
    if (!strip) return;
    strip.querySelectorAll(".hist-tab[data-tab]").forEach((b) => { b.hidden = !capAllowed(b); });
    const current = tabButton(panelId, activeTab[panelId]);
    const want = (current && !current.hidden) ? activeTab[panelId] : firstAllowedTab(panelId);
    if (want) selectTab(panelId, want, { load: false });
    writeTabSub(panelId);
  });
}
// Subtitle under a merged panel's title, built from the VISIBLE tabs only.
const TAB_SUB = { dlgStudies: "studiesSub", dlgConfig: "configSub", dlgActivity: "activitySub" };
function writeTabSub(panelId) {
  const el = $(TAB_SUB[panelId]);
  const strip = tabStrip(panelId);
  if (!el || !strip) return;
  const names = [...strip.querySelectorAll(".hist-tab[data-tab]:not([hidden])")]
    .map((b) => (b.textContent || "").trim().toLowerCase());
  el.textContent = names.join(" · ");
}

/* Refresh what is on screen. Used after a 401 and a language switch (i18n.js's static pass
   leaves JS-rendered rows in the old language until this runs). */
function runActiveLoader() {
  runPanelLoader(activePanel);
  if (pinnedPanel && pinnedPanel !== activePanel) runPanelLoader(pinnedPanel);
}
function runPanelLoader(panelId) {
  const tabs = PANEL_TABS[panelId];
  if (tabs) {
    const paneId = tabs[activeTab[panelId]];
    if (paneId && tabLoaders[paneId]) tabLoaders[paneId]();
    return;
  }
  if (loaders[panelId]) loaders[panelId]();
}

function showPanel(id, opts) {
  if (!PANELS.includes(id)) return;
  // A forbidden panel redirects to the first allowed one; the first-run chooser passes
  // allowForbidden because setup runs before any capabilities exist.
  const btn = document.querySelector('.navbtn[data-panel="' + id + '"]');
  if (btn && btn.hidden && !(opts && opts.allowForbidden)) id = firstAllowedPanel();
  if (id === pinnedPanel) {
    // Already on screen beside: show it there (its tab, the sheet opened on a narrow screen) and
    // leave the main side alone. Only when nothing usable is on the main side does it move over.
    if (activePanel !== id && navShown(activePanel)) { revealPinned(opts && opts.tab); return; }
    pinnedPanel = null;
  }
  if (activePanel !== id) prevPanel = activePanel;
  activePanel = id;
  paintPanels();
  if (PANEL_TABS[id]) {
    // Reconcile before painting so the pane never disagrees with the strip.
    selectTab(id, (opts && opts.tab) || activeTab[id], { load: false });
  }
  runActiveLoader();
  // Home's summary is drawn by the status poll; repaint from the last one instead of blank for up to 2s.
  if (id === "dlgServices" && lastStatus) renderOverview(lastStatus);
  // The log poll slows down while no one can see the lines; catch up the moment someone can.
  if (id === "dlgActivity" || id === "dlgServices") pollLog();
  if (!(opts && opts.silent)) writeHash();
}

/* ---- Pin beside ----
   A second panel stays on screen next to the one in use: a technician keeps Orders up while
   working in Studies, IT keeps the Log up while changing Settings. Each panel is one element, so
   the pinned one is simply not hidden and is placed on the right (CSS: #workspace.has-pin, .is-pinned);
   under 1000px it is a bar at the bottom that opens as a sheet. Its tabs, list and form keep
   working on their own. One pin at a time, remembered per person in this browser (localStorage). */
const PINNABLE = ["dlgServices", "dlgStudies", "dlgOrders", "dlgConfig", "dlgActivity"];
let prevPanel = null;          // the panel in use before the current one, the main side's fallback
let pinFor;                    // whose pin is loaded (pinKey()); undefined until the first load
const PIN_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/><path class="pin-fill" d="M15 4h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4z" fill="currentColor" stroke="none"/></svg>';
const SWAP_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 7h13l-4-4M17 17H4l4 4"/></svg>';
const CLOSE_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';
const SHEET_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 15l6-6 6 6"/></svg>';

function panelName(id) {
  const b = document.querySelector('.navbtn[data-panel="' + id + '"] span');
  return b ? b.textContent.trim() : id;
}
function pinKey() { return "carino-dicom.pin:" + (me && me.id != null ? me.id : "-"); }
function savePin() {
  try {
    const w = $("workspace").style.getPropertyValue("--pin-w");
    localStorage.setItem(pinKey(), JSON.stringify({ panel: pinnedPanel, w: w || null }));
  } catch (e) { /* private mode, storage full: the pin lasts this visit */ }
}
// Whoever is signed in gets their own pin; a forbidden one is dropped (not forgotten: it returns
// if the permission does).
function syncPin() {
  const key = pinKey();
  if (key !== pinFor) {
    pinFor = key;
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(key) || "null"); } catch (e) { saved = null; }
    pinnedPanel = saved && PINNABLE.includes(saved.panel) ? saved.panel : null;
    $("workspace").style.removeProperty("--pin-w");
    // A share of the workspace, not pixels, so a width set on a laptop still fits an ultrawide.
    if (saved && /^\d+(\.\d+)?%$/.test(saved.w || "")) $("workspace").style.setProperty("--pin-w", saved.w);
  }
  if (pinnedPanel && !navShown(pinnedPanel)) pinnedPanel = null;
  // Before the first panel opens, activePanel is only the default: the landing choice steps around the pin.
  if (pinnedPanel && booted && pinnedPanel === activePanel) pinnedPanel = null;
  paintPanels();
}

function paintPanels() {
  PANELS.forEach((pid) => {
    const p = $(pid);
    if (!p) return;
    const pinned = pid === pinnedPanel;
    p.hidden = pid !== activePanel && !pinned;
    p.classList.toggle("is-pinned", pinned);
    if (!pinned) p.classList.remove("pin-open");
    const head = p.querySelector(".modal-head");
    if (head) head.setAttribute("aria-label", pinned ? TF("{name}, pinned beside", { name: panelName(pid) }) : "");
    if (head && !pinned) head.removeAttribute("aria-label");
  });
  document.querySelectorAll(".navbtn[data-panel]").forEach((b) => {
    b.classList.toggle("active", b.dataset.panel === activePanel);
    b.classList.toggle("pinned", b.dataset.panel === pinnedPanel);
  });
  document.querySelectorAll("[data-pin]").forEach((b) => {
    const id = b.dataset.pin;
    const on = id === pinnedPanel;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
    const label = on ? TF("Unpin {name}", { name: panelName(id) }) : TF("Pin {name} beside", { name: panelName(id) });
    b.title = label;
    b.setAttribute("aria-label", label);
  });
  const ws = $("workspace");
  if (ws) ws.classList.toggle("has-pin", !!pinnedPanel);
  const split = $("pinSplit");
  if (split) split.hidden = !pinnedPanel;
}

function togglePin(id) {
  if (!PINNABLE.includes(id)) return;
  if (pinnedPanel === id) { unpin(); return; }
  if (!navShown(id)) return;
  const old = pinnedPanel;
  pinnedPanel = id;
  if (activePanel === id) {
    // Pinning the panel in use: it moves beside, and the main side goes back to the one before it
    // (or the panel that was pinned until now).
    const back = [old, prevPanel].find((p) => p && p !== id && navShown(p)) || firstAllowedPanel();
    showPanel(back);
  } else {
    paintPanels();
    runPanelLoader(id);
    if (id === "dlgActivity" || id === "dlgServices") pollLog();
  }
  savePin();
}
function unpin() {
  if (!pinnedPanel) return;
  pinnedPanel = null;
  paintPanels();
  savePin();
}
// The pinned panel and the one in use change places.
function swapPin() {
  const side = pinnedPanel;
  if (!side) return;
  pinnedPanel = activePanel;
  activePanel = side;
  prevPanel = pinnedPanel;
  paintPanels();
  runActiveLoader();
  writeHash();
  savePin();
}
function revealPinned(tab) {
  const p = $(pinnedPanel);
  if (!p) return;
  if (tab && PANEL_TABS[pinnedPanel]) selectTab(pinnedPanel, TAB_ALIAS[tab] || tab);
  if (narrowPin()) p.classList.add("pin-open");
  p.classList.remove("pin-flash");
  void p.offsetWidth;          // restart the outline pulse
  p.classList.add("pin-flash");
}
function narrowPin() { return window.matchMedia("(max-width: 999px)").matches; }

// Once, at start: a pin button on each pinnable nav row, the controls in each panel's head, the divider.
function mountPin() {
  PINNABLE.forEach((id) => {
    const nav = document.querySelector('.navbtn[data-panel="' + id + '"]');
    if (nav && nav.parentElement.classList.contains("navrow")) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "navpin";
      b.dataset.pin = id;
      b.innerHTML = PIN_ICON;
      b.addEventListener("click", () => togglePin(id));
      nav.parentElement.appendChild(b);
    }
    const head = $(id) && $(id).querySelector(".modal-head");
    if (!head) return;
    const ctl = document.createElement("div");
    ctl.className = "pin-ctl";
    const mk = (cls, icon, label, fn, extra) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pin-act " + cls;
      b.innerHTML = icon;
      if (label) { b.title = T(label); b.setAttribute("aria-label", T(label)); b.dataset.label = label; }
      if (extra) Object.assign(b.dataset, extra);
      b.addEventListener("click", (e) => { e.stopPropagation(); fn(); });
      ctl.appendChild(b);
    };
    mk("pin-sheet", SHEET_ICON, "Open or close", () => $(id).classList.toggle("pin-open"));
    mk("pin-swap", SWAP_ICON, "Swap sides", swapPin);
    mk("pin-me", PIN_ICON, null, () => togglePin(id), { pin: id });
    head.appendChild(ctl);
    // On a narrow screen the pinned panel is a bar: tapping its head opens and closes it.
    head.addEventListener("click", (e) => {
      if (!$(id).classList.contains("is-pinned") || !narrowPin()) return;
      if (e.target.closest("button, a, input, select, label, summary")) return;
      $(id).classList.toggle("pin-open");
    });
  });
  const ws = $("workspace");
  const split = document.createElement("div");
  split.id = "pinSplit";
  split.className = "pin-split";
  split.hidden = true;
  split.tabIndex = 0;
  split.setAttribute("role", "separator");
  split.setAttribute("aria-orientation", "vertical");
  split.setAttribute("aria-label", T("Resize the pinned panel"));
  split.dataset.label = "Resize the pinned panel";
  ws.appendChild(split);
  const setW = (px) => {
    const box = ws.getBoundingClientRect();
    const w = Math.max(300, Math.min(px, box.width - 380));
    ws.style.setProperty("--pin-w", (w / box.width * 100).toFixed(2) + "%");
  };
  split.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    split.setPointerCapture(e.pointerId);
    split.classList.add("drag");
    // Pointer positions in the units element boxes are measured in. Under Settings → Size (CSS zoom)
    // Chromium before 128 (the desktop app's) gives boxes unzoomed and pointers on screen; later
    // ones give both on screen. The body fills the width, so its box over the window's says which.
    const k = document.body.getBoundingClientRect().width / document.documentElement.clientWidth;
    // Keep the point grabbed under the pointer: the divider's centre is not the panel's edge.
    const pinned = $(pinnedPanel);
    const grab = ws.getBoundingClientRect().right - e.clientX * k - (pinned ? pinned.getBoundingClientRect().width : 0);
    const move = (ev) => setW(ws.getBoundingClientRect().right - ev.clientX * k - grab);
    const up = () => {
      split.classList.remove("drag");
      split.removeEventListener("pointermove", move);
      split.removeEventListener("pointerup", up);
      split.removeEventListener("pointercancel", up);
      savePin();
    };
    split.addEventListener("pointermove", move);
    split.addEventListener("pointerup", up);
    split.addEventListener("pointercancel", up);
  });
  split.addEventListener("keydown", (e) => {
    const step = e.key === "ArrowLeft" ? 32 : e.key === "ArrowRight" ? -32 : 0;
    if (!step) return;
    e.preventDefault();
    const pinned = $(pinnedPanel);
    setW((pinned ? pinned.getBoundingClientRect().width : 360) + step);
    savePin();
  });
  // Labels follow the language.
  window.addEventListener("carino:langchange", () => setTimeout(() => {
    document.querySelectorAll(".pin-act[data-label], #pinSplit").forEach((b) => {
      b.title = T(b.dataset.label);
      b.setAttribute("aria-label", T(b.dataset.label));
    });
    paintPanels();
  }, 0));
}
// The first-run chooser reaches Services before capabilities mean anything.
function showPanelInternal(id) { showPanel(id, { allowForbidden: true }); }

// Every jump (nav rows, badges, Overview tiles, ticker, inline remedies) goes through here so
// strip highlight and content never disagree.
function goTo(panelId, tabId) {
  if (!PANELS.includes(panelId)) {
    // A pane id: translate through the legacy-hash table.
    const legacy = LEGACY_HASH[panelId];
    if (!legacy) return;
    panelId = legacy[0];
    tabId = tabId || legacy[1] || null;
  }
  if (tabId && TAB_ALIAS[tabId]) tabId = TAB_ALIAS[tabId];
  showPanel(panelId, { tab: tabId });
}

