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
  dlgLanguage: renderLangPick,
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
    const b = document.querySelector('.navbtn[data-panel="' + id + '"]');
    if (b && !b.hidden) return id;
  }
  return "dlgServices";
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
  if (load) runActiveLoader();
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
  const tabs = PANEL_TABS[activePanel];
  if (tabs) {
    const paneId = tabs[activeTab[activePanel]];
    if (paneId && tabLoaders[paneId]) tabLoaders[paneId]();
    return;
  }
  if (loaders[activePanel]) loaders[activePanel]();
}

function showPanel(id, opts) {
  if (!PANELS.includes(id)) return;
  // A forbidden panel redirects to the first allowed one; the first-run chooser passes
  // allowForbidden because setup runs before any capabilities exist.
  const btn = document.querySelector('.navbtn[data-panel="' + id + '"]');
  if (btn && btn.hidden && !(opts && opts.allowForbidden)) id = firstAllowedPanel();
  activePanel = id;
  PANELS.forEach((pid) => { const p = $(pid); if (p) p.hidden = pid !== id; });
  document.querySelectorAll(".navbtn").forEach((b) => b.classList.toggle("active", b.dataset.panel === id));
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

