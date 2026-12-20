/* End-to-end: Settings → Language and size → Size, against a REAL engine.
 *   node pacs/web/tests/ui-scale.e2e.mjs
 *
 * The dashboard fills the window and never scrolls as a page, so drawing it larger must keep it
 * inside the window: at 1280, 1920 and 3440px wide and at every size, nothing spills past the
 * right or the bottom edge and the last panel ends inside the window. Above 100% the size is held
 * to what keeps 1000px of layout width, and the tab says so. The choice survives a reload, the
 * text really is larger, and dragging the pinned panel's divider still follows the pointer.
 *
 * Runs in the desktop app's older Chromium too (its CSS zoom measured differently before Chromium
 * 128). SHOTS=dir saves screenshots. Harness copied from pin-beside.e2e.mjs. */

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
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-scale-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort] = await freePorts(2);
fs.writeFileSync(cfgPath, JSON.stringify({
  scp: { enabled: false, storage_dir: path.join(tmp, "received") },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing"), sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  ris: { store_dir: path.join(tmp, "ris") },
  index: { enabled: false },
  web: { host: "127.0.0.1", port: webPort },
  modalities: [{ name: "CT", aet: "CT_ER_01", modality: "CT", enabled: true }],
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
}, null, 2));
const BASE = "http://127.0.0.1:" + webPort;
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
const setSize = async (w, h) => {
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: 1, mobile: false });
  await sleep(250);
};
async function shot(name) {
  if (!SHOTS) return;
  fs.mkdirSync(SHOTS, { recursive: true });
  const r = await cdp.send("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(path.join(SHOTS, name + ".png"), Buffer.from(r.data, "base64"));
}
const pick = async (n) => {
  await cdp.eval(`[...document.querySelectorAll('#scalePick .lang-opt')].find((b) => b.textContent.startsWith('${n}%')).click()`);
  await sleep(250);
};
/* What reaches past the window. Measured as the screen shows it: the last panel's bottom edge on
   screen is its rect scaled by the zoom where the browser reports unzoomed rects (before 128). */
const FIT = `(function () {
  const d = document.documentElement, z = parseFloat(getComputedStyle(d).getPropertyValue('--ui-zoom')) || 1;
  const ws = document.getElementById('workspace').getBoundingClientRect();
  const visualRatio = document.body.getBoundingClientRect().width / innerWidth;   // ~1 from 128, ~1/z before
  const k = Math.abs(visualRatio - 1) > 0.01 ? z : 1;
  return { z, wantNote: !document.getElementById('scaleNote').hidden, note: document.getElementById('scaleNote').textContent,
    over: { x: d.scrollWidth - d.clientWidth, y: d.scrollHeight - d.clientHeight },
    bottom: Math.round(ws.bottom * k), right: Math.round(ws.right * k), H: innerHeight, W: innerWidth,
    font: Math.round(parseFloat(getComputedStyle(document.querySelector('.navbtn')).fontSize) * z * 10) / 10 };
})()`;

async function main() {
  await startEngine();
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
  await setSize(1920, 1080);
  await cdp.goto(BASE + "/#settings/language");
  await cdp.waitFor("document.querySelectorAll('#scalePick .lang-opt').length === 8", 10000, "the Size choices");
  console.log("  " + (await cdp.eval("navigator.userAgent.match(/Chrome\\/\\d+/)[0]")));

  console.log("\n── The choice ──");
  const tab = await cdp.eval("document.getElementById('tab_language').textContent.trim()");
  check(tab === "Language and size", "the tab is called " + JSON.stringify(tab));
  const base = await cdp.eval(FIT);
  check(base.z === 1 && await cdp.eval("document.querySelector('#scalePick [aria-checked=\"true\"]').textContent.startsWith('100%')"), "100% to start with");
  await pick(150);
  let f = await cdp.eval(FIT);
  check(f.z === 1.5 && Math.abs(f.font - base.font * 1.5) < 0.6, "150% draws the text half as large again: " + base.font + "px → " + f.font + "px");
  await shot("1-settings-150");
  await cdp.goto(BASE + "/#settings/language");
  await cdp.waitFor("document.querySelectorAll('#scalePick .lang-opt').length === 8", 10000, "the Size choices after reload");
  f = await cdp.eval(FIT);
  check(f.z === 1.5, "and it is still 150% after a reload");

  console.log("\n── Inside the window at every size ──");
  const misses = [];
  for (const [w, h] of [[1280, 800], [1920, 1080], [3440, 1440]]) {
    for (const n of [80, 100, 125, 150, 200]) {
      await setSize(w, h);
      await pick(n);
      await cdp.eval("goTo('dlgOrders')");
      await sleep(150);
      f = await cdp.eval(FIT);
      const want = n / 100, cap = Math.max(1, w / 1000);
      const expect = Math.round((want > 1 ? Math.min(want, cap) : want) * 100) / 100;
      if (f.over.x > 0 || f.over.y > 0 || f.bottom > f.H + 1 || f.right > f.W + 1 || Math.abs(f.z - expect) > 0.011) {
        misses.push(w + "x" + h + " at " + n + "%: " + JSON.stringify(f));
      }
      await cdp.eval("goTo('dlgConfig', 'language')");
      await sleep(100);
      f = await cdp.eval(FIT);
      if (f.wantNote !== (Math.round(expect * 100) < n)) misses.push(w + "px at " + n + "%: the note is " + (f.wantNote ? "shown" : "hidden") + " " + JSON.stringify(f.note));
      if (w === 3440 && n === 150) await shot("2-ultrawide-150");
      if (w === 1280 && n === 200) await shot("3-1280-asks-200");
    }
  }
  check(!misses.length, "no spill, the right zoom and the note at 1280, 1920 and 3440px for 80 to 200%" + (misses.length ? ": " + misses.join("; ") : ""));

  console.log("\n── Pinned panel under zoom ──");
  await setSize(1920, 1080);
  await pick(125);
  await cdp.eval("goTo('dlgStudies'); togglePin('dlgOrders')");
  await sleep(300);
  const before = await cdp.eval("document.getElementById('dlgOrders').offsetWidth");
  const sp = await cdp.eval(`(function () { const s = document.getElementById('pinSplit'), r = s.getBoundingClientRect();
    const k = Math.abs(document.body.getBoundingClientRect().width / innerWidth - 1) > 0.01 ? 1.25 : 1;
    return { x: (r.left + r.width / 2) * k, y: (r.top + r.height / 2) * k }; })()`);
  await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", x: sp.x, y: sp.y, button: "left", clickCount: 1 });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: sp.x - 50, y: sp.y, button: "left" });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: sp.x - 100, y: sp.y, button: "left" });
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", x: sp.x - 100, y: sp.y, button: "left", clickCount: 1 });
  await sleep(200);
  const after = await cdp.eval("document.getElementById('dlgOrders').offsetWidth");
  // 100 screen pixels at 125% are 80 of the layout's own.
  check(Math.abs((after - before) - 80) <= 4, "dragging the divider 100px on screen widens the panel by 100px on screen: " + before + " → " + after + " layout px");
  await shot("4-pinned-125");
  await pick(100);
  check(await cdp.eval("!document.documentElement.classList.contains('ui-zoomed') && !document.body.style.zoom"), "back at 100% nothing is left zoomed");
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
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll size checks passed.");
process.exit(failures ? 1 : 0);
