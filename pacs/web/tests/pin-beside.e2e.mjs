/* End-to-end: "Pin beside", a second panel on screen next to the one in use, against a REAL engine.
 *   node pacs/web/tests/pin-beside.e2e.mjs
 *
 * A technician keeps Orders up while working in Studies; IT keeps the Log up while changing
 * Settings. Checks: the nav row's pin button puts a panel on the right and lights up; both panels
 * load and refresh; the divider resizes it and the width and pin survive a reload; choosing the
 * pinned panel in the nav leaves the main side alone; Swap, Unpin and pinning the panel in use;
 * a pinned Log fills by itself; under 1000px the pinned panel is a bar that opens as a sheet; on a
 * phone the pin is in the panel's head; nothing scrolls sideways.
 *
 * SHOTS=dir saves screenshots. Needs a Python with the engine's requirements (PYTHON=, default
 * python3) and a chromium binary (CHROME=). Harness copied from order-form-layout.e2e.mjs. */

import { spawn, spawnSync } from "child_process";
import fs from "fs";
import net from "net";
import os from "os";
import path from "path";
import { fileURLToPath } from "url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const PY = process.env.PYTHON || "python3";

let failures = 0;
const ok = (m) => console.log("  ok    " + m);
const bad = (m) => { failures += 1; console.log("  FAIL  " + m); };
const check = (cond, m) => (cond ? ok(m) : bad(m));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function freePorts(n) {
  const servers = [];
  const one = () => new Promise((res, rej) => {
    const srv = net.createServer();
    srv.on("error", rej);
    srv.listen(0, "127.0.0.1", () => { servers.push(srv); res(srv.address().port); });
  });
  return (async () => {
    const ports = [];
    for (let i = 0; i < n; i += 1) ports.push(await one());
    await Promise.all(servers.map((s) => new Promise((r) => s.close(r))));
    return ports;
  })();
}

function findChrome() {
  const names = [process.env.CHROME, "chromium-browser", "chromium", "google-chrome", "google-chrome-stable"];
  for (const n of names) {
    if (!n) continue;
    const r = spawnSync("sh", ["-c", "command -v " + n]);
    if (r.status === 0) return r.stdout.toString().trim();
  }
  throw new Error("no chromium binary found — set CHROME=/path/to/chromium");
}

/* The smallest CDP client that can drive a page (as in stuck-panel.e2e.mjs). */
class CDP {
  constructor(ws) { this.ws = ws; this.id = 0; this.waiting = new Map(); this.session = null; this.errors = []; }
  static async attach(wsUrl) {
    const ws = new WebSocket(wsUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error("cdp connect failed")); });
    const cdp = new CDP(ws);
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.method === "Runtime.exceptionThrown") {
        const d = msg.params.exceptionDetails || {};
        cdp.errors.push((d.exception && d.exception.description) || d.text || "exception");
        return;
      }
      const w = cdp.waiting.get(msg.id);
      if (!w) return;
      cdp.waiting.delete(msg.id);
      msg.error ? w.rej(new Error(msg.error.message)) : w.res(msg.result);
    };
    return cdp;
  }
  send(method, params = {}, sessionId = this.session) {
    const id = ++this.id;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    this.ws.send(JSON.stringify(payload));
    return new Promise((res, rej) => {
      this.waiting.set(id, { res, rej });
      setTimeout(() => { if (this.waiting.delete(id)) rej(new Error("CDP timeout: " + method)); }, 30000);
    });
  }
  async open() {
    const { targetId } = await this.send("Target.createTarget", { url: "about:blank" }, null);
    const { sessionId } = await this.send("Target.attachToTarget", { targetId, flatten: true }, null);
    this.session = sessionId;
    await this.send("Page.enable");
    await this.send("Runtime.enable");
  }
  async goto(url) {
    await this.send("Page.navigate", { url });
    await this.waitFor("document.readyState === 'complete'", 15000);
  }
  async eval(expr) {
    const r = await this.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("page error: " + ((r.exceptionDetails.exception || {}).description || r.exceptionDetails.text));
    return r.result.value;
  }
  async waitFor(expr, timeout = 10000, label = expr) {
    const deadline = Date.now() + timeout;
    for (;;) {
      let v = false;
      try { v = await this.eval("!!(" + expr + ")"); } catch (e) { /* mid-navigation */ }
      if (v) return true;
      if (Date.now() > deadline) throw new Error("timed out waiting for: " + label);
      await sleep(150);
    }
  }
}

/* ---- fixture --------------------------------------------------------- */
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-pin-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort] = await freePorts(2);
const CONFIG = {
  scp: { enabled: false, storage_dir: path.join(tmp, "received") },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing"), sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  ris: { store_dir: path.join(tmp, "ris") },
  index: { enabled: false },
  web: { host: "127.0.0.1", port: webPort },
  modalities: [{ name: "CT", aet: "CT_ER_01", modality: "CT", enabled: true }],
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));
const BASE = "http://127.0.0.1:" + webPort;
const wr = { "Content-Type": "application/json", "X-Carino": "1" };
const SHOTS = process.env.SHOTS || "";

let engine = null, chrome = null, cdp = null;

async function startEngine() {
  engine = spawn(PY, ["-m", "pacs", "-c", cfgPath, "serve"], { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"] });
  engine.stdout.on("data", () => {});
  engine.stderr.on("data", (d) => { if (process.env.VERBOSE) process.stderr.write(d); });
  for (let i = 0; i < 150; i += 1) {
    try { if ((await fetch(BASE + "/api/status")).ok) return; } catch (e) { /* not up yet */ }
    await sleep(200);
  }
  throw new Error("engine did not come up on " + BASE);
}
const addOrder = (name, id) => fetch(BASE + "/api/ris/orders", { method: "POST", headers: wr,
  body: JSON.stringify({ patient_name: name, patient_id: id, modality: "CT", study_desc: "Pin check" }) }).then((r) => r.json());

const setSize = async (w, h = 800) => {
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: 1, mobile: false });
  await sleep(200);
};
async function shot(name) {
  if (!SHOTS) return;
  fs.mkdirSync(SHOTS, { recursive: true });
  const r = await cdp.send("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(path.join(SHOTS, name + ".png"), Buffer.from(r.data, "base64"));
}
const click = (sel) => cdp.eval(`document.querySelector(${JSON.stringify(sel)}).click()`);
// Which panels are on screen, which is pinned, and where.
const STATE = `(function () {
  const ids = ['dlgServices', 'dlgStudies', 'dlgOrders', 'dlgConfig', 'dlgActivity'];
  const shown = ids.filter((id) => !document.getElementById(id).hidden);
  const pinned = ids.filter((id) => document.getElementById(id).classList.contains('is-pinned'));
  const box = (id) => { const r = document.getElementById(id).getBoundingClientRect(); return { l: Math.round(r.left), r: Math.round(r.right), t: Math.round(r.top), b: Math.round(r.bottom), w: Math.round(r.width) }; };
  const d = document.documentElement;
  return { shown, pinned, main: activePanel, boxes: Object.fromEntries(shown.map((id) => [id, box(id)])),
    navOn: [].map.call(document.querySelectorAll('.navpin.on'), (b) => b.dataset.pin),
    sideways: d.scrollWidth - d.clientWidth, hash: location.hash };
})()`;
const state = () => cdp.eval(STATE);

async function main() {
  await startEngine();
  for (const [n, id] of [["MENDOZA^ROSA", "PIN-1"], ["SOTO^PABLO", "PIN-2"]]) {
    const a = await addOrder(n, id);
    check(a.ok !== false, "order " + id + " added");
  }

  chrome = spawn(findChrome(), [
    "--headless=new", "--disable-dev-shm-usage", "--no-sandbox", "--disable-gpu", "--no-first-run", "--disable-extensions",
    "--remote-debugging-port=" + devPort, "--user-data-dir=" + path.join(tmp, "chrome"), "about:blank",
  ], { stdio: ["ignore", "ignore", process.env.VERBOSE ? "inherit" : "ignore"] });
  let wsUrl = null;
  for (let i = 0; i < 100 && !wsUrl; i += 1) {
    try { wsUrl = (await (await fetch("http://127.0.0.1:" + devPort + "/json/version")).json()).webSocketDebuggerUrl; }
    catch (e) { await sleep(200); }
  }
  if (!wsUrl) throw new Error("chromium did not expose a devtools endpoint");
  cdp = await CDP.attach(wsUrl);
  await cdp.open();
  await setSize(1280);

  await cdp.goto(BASE + "/#studies");
  await cdp.waitFor("document.querySelector('.navpin[data-pin=\"dlgOrders\"]') && !document.getElementById('dlgStudies').hidden", 10000, "the dashboard on Studies");

  console.log("\n── Technician: Studies, with Orders pinned beside ──");
  let s = await state();
  check(s.shown.length === 1 && s.pinned.length === 0, "nothing pinned at first: " + JSON.stringify(s.shown));
  const hidden = await cdp.eval("getComputedStyle(document.querySelector('.navpin[data-pin=\"dlgOrders\"]')).opacity");
  check(hidden === "0", "the nav pin buttons stay out of sight until hover or focus (opacity " + hidden + ")");
  await click('.navpin[data-pin="dlgOrders"]');
  await cdp.waitFor("document.querySelector('#ordersList .order-row')", 8000, "the pinned Orders list");
  s = await state();
  check(s.main === "dlgStudies" && s.shown.includes("dlgOrders") && s.pinned[0] === "dlgOrders", "Studies stays in use, Orders is pinned: " + JSON.stringify(s));
  check(s.boxes.dlgOrders.l > s.boxes.dlgStudies.r, "Orders is on the right of Studies: " + JSON.stringify(s.boxes));
  check(s.boxes.dlgOrders.w >= 300 && s.boxes.dlgStudies.w >= 380, "each side keeps its minimum width: " + JSON.stringify(s.boxes));
  check(s.navOn.join() === "dlgOrders", "the Orders row's pin is lit: " + JSON.stringify(s.navOn));
  await sleep(250);             // the pin fades in
  const lit = await cdp.eval(`(function () { const b = document.querySelector('.navpin[data-pin="dlgOrders"]'); return { o: getComputedStyle(b).opacity, p: b.getAttribute('aria-pressed'), l: b.getAttribute('aria-label') }; })()`);
  check(lit.o === "1" && lit.p === "true" && /Unpin Orders/.test(lit.l), "and it says so: " + JSON.stringify(lit));
  check(s.sideways === 0 && s.hash === "#studies", "no sideways scroll, and the address still names Studies: " + JSON.stringify([s.sideways, s.hash]));
  // Each status poll asks which panels are on screen; a count changing must not break the poll.
  const poll = await cdp.eval(`(function () {
    try { syncStudyCounts({ pending: 1, stuck: 0 }); syncStudyCounts({ pending: 2, stuck: 1 }); renderStatus(lastStatus); return "ok"; }
    catch (e) { return String(e); } })()`);
  check(poll === "ok", "the status poll still runs through with counts changing: " + poll);
  await shot("1-technician");

  console.log("\n── The pinned list refreshes by itself ──");
  await addOrder("VEGA^LUZ", "PIN-3");
  await cdp.waitFor("document.querySelectorAll('#ordersList .order-row').length >= 3", 12000, "the new order in the pinned list");
  ok("a new order shows in the pinned Orders without opening it");

  console.log("\n── The divider ──");
  const before = s.boxes.dlgOrders;
  const sp = await cdp.eval("(function () { const r = document.getElementById('pinSplit').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()");
  await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", x: sp.x, y: sp.y, button: "left", clickCount: 1 });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: sp.x - 60, y: sp.y, button: "left" });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: sp.x - 120, y: sp.y, button: "left" });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", x: sp.x - 120, y: sp.y, button: "left", clickCount: 1 });
  await sleep(150);
  s = await state();
  check(Math.abs(s.boxes.dlgOrders.w - (before.w + 120)) <= 4, "dragging it 120px left widens Orders by as much: " + before.w + " → " + s.boxes.dlgOrders.w);
  await cdp.eval("document.getElementById('pinSplit').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))");
  await sleep(100);
  const afterKey = (await state()).boxes.dlgOrders.w;
  check(afterKey < s.boxes.dlgOrders.w, "the arrow keys move it too: " + s.boxes.dlgOrders.w + " → " + afterKey);
  await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", x: sp.x - 120, y: sp.y, button: "left", clickCount: 1 });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: 5, y: sp.y, button: "left" });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", x: 5, y: sp.y, button: "left", clickCount: 1 });
  await sleep(150);
  s = await state();
  check(s.boxes.dlgStudies.w >= 380 && s.sideways === 0, "dragged all the way left, Studies still keeps 380px: " + JSON.stringify(s.boxes.dlgStudies));
  const kept = s.boxes.dlgOrders.w;

  console.log("\n── After a reload ──");
  await cdp.goto(BASE + "/#studies");
  await cdp.waitFor("document.getElementById('dlgOrders').classList.contains('is-pinned') && document.querySelector('#ordersList .order-row')", 10000, "the pin back after reload");
  s = await state();
  check(s.main === "dlgStudies" && s.pinned[0] === "dlgOrders" && Math.abs(s.boxes.dlgOrders.w - kept) <= 2, "the pin and its width are remembered: " + JSON.stringify([s.pinned, s.boxes.dlgOrders.w, kept]));
  await cdp.goto(BASE + "/");
  await cdp.waitFor("document.getElementById('dlgOrders').classList.contains('is-pinned')", 10000, "the pin after a plain reload");
  s = await state();
  check(s.main !== "dlgOrders" && s.shown.length === 2, "landing with no address steps around the pinned panel: " + JSON.stringify(s));

  console.log("\n── Choosing the pinned panel in the nav ──");
  await click('#sidebar .navbtn[data-panel="dlgStudies"]');
  await click('#navOrders');
  await sleep(150);
  s = await state();
  check(s.main === "dlgStudies" && s.pinned[0] === "dlgOrders", "the main side stays on Studies, Orders stays pinned: " + JSON.stringify([s.main, s.pinned]));
  const flashed = await cdp.eval("document.getElementById('dlgOrders').classList.contains('pin-flash')");
  check(flashed, "the pinned panel shows where it is");

  console.log("\n── Swap, pin the panel in use, unpin ──");
  await click("#dlgOrders .pin-swap");
  await sleep(150);
  s = await state();
  check(s.main === "dlgOrders" && s.pinned[0] === "dlgStudies" && s.boxes.dlgStudies.l > s.boxes.dlgOrders.r, "Swap: Orders in use, Studies pinned on the right: " + JSON.stringify([s.main, s.pinned]));
  check(s.hash === "#orders", "the address follows the panel in use: " + s.hash);
  await click("#dlgStudies .pin-swap");
  await sleep(150);
  await click('#sidebar .navbtn[data-panel="dlgConfig"]');
  await sleep(150);
  await click("#dlgConfig .pin-me");
  await sleep(200);
  s = await state();
  check(s.pinned[0] === "dlgConfig" && s.main === "dlgOrders", "pinning the panel in use (Settings) puts it beside and brings back the one pinned before: " + JSON.stringify([s.main, s.pinned]));
  await click('.navpin[data-pin="dlgConfig"]');
  await sleep(150);
  s = await state();
  check(s.pinned.length === 0 && s.shown.join() === "dlgOrders" && s.navOn.length === 0, "the lit pin unpins: " + JSON.stringify(s));

  console.log("\n── IT: Settings, with the Log pinned ──");
  await click('#sidebar .navbtn[data-panel="dlgConfig"]');
  await click('.navpin[data-pin="dlgActivity"]');
  await cdp.waitFor("document.getElementById('log') && document.getElementById('log').textContent.trim().length > 0", 12000, "log lines in the pinned Log");
  s = await state();
  check(s.main === "dlgConfig" && s.pinned[0] === "dlgActivity", "Settings in use, Log pinned and filling: " + JSON.stringify([s.main, s.pinned]));
  await click('#dlgConfig .hist-tab[data-tab="routing"]');
  await sleep(150);
  const tabs = await cdp.eval("[activeTab.dlgConfig, activeTab.dlgActivity]");
  check(tabs[0] === "routing" && tabs[1] === "logs", "each side keeps its own tab: " + JSON.stringify(tabs));
  await shot("2-it");

  console.log("\n── Narrow: the pinned panel is a bar that opens as a sheet ──");
  await click('#sidebar .navbtn[data-panel="dlgStudies"]');
  await click('.navpin[data-pin="dlgOrders"]');
  await setSize(800);
  s = await state();
  const bar = await cdp.eval(`(function () {
    const p = document.getElementById('dlgOrders');
    return { open: p.classList.contains('pin-open'), body: !!p.querySelector('.modal-body').offsetParent, h: Math.round(p.getBoundingClientRect().height) };
  })()`);
  check(!bar.open && !bar.body && bar.h < 70, "at 800px Orders is a bar with its list folded: " + JSON.stringify(bar));
  check(s.boxes.dlgOrders.t >= s.boxes.dlgStudies.b && s.sideways === 0, "under Studies, nothing sideways: " + JSON.stringify(s.boxes));
  await shot("3-narrow-bar");
  await cdp.eval("document.querySelector('#dlgOrders .modal-head h2').click()");
  await sleep(150);
  const sheet = await cdp.eval(`(function () {
    const p = document.getElementById('dlgOrders');
    return { open: p.classList.contains('pin-open'), body: !!p.querySelector('.modal-body').offsetParent, h: Math.round(p.getBoundingClientRect().height), main: Math.round(document.getElementById('dlgStudies').getBoundingClientRect().height) };
  })()`);
  check(sheet.open && sheet.body && sheet.h > sheet.main, "tapping its head opens it over most of the height: " + JSON.stringify(sheet));
  await shot("4-narrow-sheet");
  await cdp.eval("document.querySelector('#dlgOrders .pin-sheet').click()");
  await sleep(100);
  check(!(await cdp.eval("document.getElementById('dlgOrders').classList.contains('pin-open')")), "its chevron closes it");
  await click('#navOrders');
  await sleep(100);
  check(await cdp.eval("document.getElementById('dlgOrders').classList.contains('pin-open')"), "choosing Orders in the nav opens the sheet");

  console.log("\n── Phone ──");
  await setSize(390, 760);
  const phone = await cdp.eval(`(function () {
    const nav = document.querySelector('.navpin[data-pin="dlgStudies"]');
    const head = document.querySelector('#dlgStudies .pin-me');
    const d = document.documentElement;
    return { nav: getComputedStyle(nav).display, head: !!head.offsetParent, sideways: d.scrollWidth - d.clientWidth };
  })()`);
  check(phone.nav === "none" && phone.head && phone.sideways === 0, "the pin moves from the nav bar to the panel's head, nothing sideways: " + JSON.stringify(phone));
  await shot("5-phone");

  console.log("\n── Wide and ultrawide screens ──");
  const WRAP = `(function () { const w = document.querySelector('main.wrap').getBoundingClientRect(), d = document.documentElement;
    return { w: Math.round(w.width), sideways: d.scrollWidth - d.clientWidth,
      main: Math.round(document.getElementById(activePanel).getBoundingClientRect().width),
      pin: pinnedPanel ? Math.round(document.getElementById(pinnedPanel).getBoundingClientRect().width) : 0 }; })()`;
  const shares = [];
  for (const [w, h, solo, pinned] of [[1280, 800, 1203, 1203], [1920, 1080, 1800, 1843], [2560, 1080, 1800, 2458], [3440, 1440, 1800, 2600]]) {
    await setSize(w, h);
    const withPin = await cdp.eval(WRAP);
    await cdp.eval("unpin()");
    await sleep(100);
    const alone = await cdp.eval(WRAP);
    await click('.navpin[data-pin="dlgOrders"]');
    await sleep(150);
    check(Math.abs(alone.w - solo) <= 2 && Math.abs(withPin.w - pinned) <= 2 && !alone.sideways && !withPin.sideways,
          w + "px: the dashboard is " + alone.w + "px alone (want " + solo + "), " + withPin.w + "px with a panel pinned (want " + pinned + "), main " + withPin.main + " + pinned " + withPin.pin);
    if (w === 3440) await shot("6-ultrawide");
    shares.push(withPin.pin / (withPin.main + withPin.pin));
  }
  const spread = Math.max(...shares.slice(1)) - Math.min(...shares.slice(1));
  check(spread < 0.02, "the pinned panel keeps its share of the width from 1920 to 3440px: " + JSON.stringify(shares.map((x) => x.toFixed(3))));
  await setSize(1280);

  console.log("\n── Languages ──");
  await setSize(1280);
  await cdp.eval("window.CarinoLang.set('es')");
  await cdp.waitFor("document.documentElement.lang === 'es'", 5000, "the switch to es");
  await sleep(200);
  const es = await cdp.eval("[document.querySelector('.navpin[data-pin=\"dlgOrders\"]').getAttribute('aria-label'), document.querySelector('#dlgOrders .pin-swap').title]");
  check(/^Quitar /.test(es[0]) && es[1] === "Cambiar de lado", "labels follow the language: " + JSON.stringify(es));
  await cdp.eval("window.CarinoLang.set('en')");

  check(cdp.errors.length === 0, "no uncaught page exceptions: " + JSON.stringify(cdp.errors.slice(0, 3)));
}

try {
  await main();
} catch (e) {
  bad(e.message);
} finally {
  try { if (chrome) chrome.kill("SIGKILL"); } catch (e) { /* gone */ }
  if (engine) {
    engine.kill("SIGTERM");
    for (let i = 0; i < 50 && engine.exitCode === null; i += 1) await sleep(100);
    if (engine.exitCode === null) engine.kill("SIGKILL");
  }
  fs.rmSync(tmp, { recursive: true, force: true });
}
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll pin-beside checks passed.");
process.exit(failures ? 1 : 0);
