/* End-to-end: an emergency shift, start to finish, against a REAL engine.
 *   node pacs/web/tests/emergency-shift.e2e.mjs      (SHOTS=<dir> to save screenshots)
 *
 * The primary PACS goes down, the failover prompt is answered, reception types orders, a CT
 * console pulls them from the worklist and sends its study back, the primary returns and gets the
 * held images, Resume normal, and the orders typed during the outage are handed to the RIS. Built
 * from the simulation behind the 2026-12-20 review of the emergency workflow; see
 * docs/ris-emergency-design.md. Needs Python with the engine's requirements (pynetdicom) and a
 * Chromium (CHROME=...). Synthetic patients only.
 */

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

/* The smallest CDP client that can drive two pages (as in connections-panel.e2e.mjs, plus
   a session per page: the editor is a pop-up the dashboard opens). */
class CDP {
  constructor(ws) { this.ws = ws; this.id = 0; this.waiting = new Map(); this.errors = []; }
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
  send(method, params = {}, sessionId = null) {
    const id = ++this.id;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    this.ws.send(JSON.stringify(payload));
    return new Promise((res, rej) => {
      this.waiting.set(id, { res, rej });
      setTimeout(() => { if (this.waiting.delete(id)) rej(new Error("CDP timeout: " + method)); }, 30000);
    });
  }
  async page(targetId) {
    const { sessionId } = await this.send("Target.attachToTarget", { targetId, flatten: true });
    await this.send("Page.enable", {}, sessionId);
    await this.send("Runtime.enable", {}, sessionId);
    const cdp = this;
    return {
      async eval(expr, gesture = false) {
        const r = await cdp.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true,
                                                       userGesture: gesture }, sessionId);
        if (r.exceptionDetails) throw new Error("page error: " + ((r.exceptionDetails.exception || {}).description || r.exceptionDetails.text));
        return r.result.value;
      },
      async waitFor(expr, timeout = 10000, label = expr) {
        const deadline = Date.now() + timeout;
        for (;;) {
          let v = false;
          try { v = await this.eval("!!(" + expr + ")"); } catch (e) { /* mid-navigation */ }
          if (v) return true;
          if (Date.now() > deadline) throw new Error("timed out waiting for: " + label);
          await sleep(150);
        }
      },
    };
  }
}

/* ---- the simulation: an emergency shift, start to finish ---------------- */
/* A stand-in primary PACS (tests/emergency_shift/primary.py) goes down; the prompt comes up and is
   answered; reception types two orders (one named, one walk-in); a stand-in CT console
   (tests/emergency_shift/modality.py) asks the worklist and sends its study back; the primary returns,
   the held images reach it; Resume normal; the orders typed during the outage are listed for the
   RIS. SHOTS=<dir> also saves a screenshot at each step, desktop and phone. */
const SIM = path.join(ROOT, "tests", "emergency_shift");   // the stand-in primary and CT console (Python)
const SHOTS = process.env.SHOTS || "";
if (SHOTS) fs.mkdirSync(SHOTS, { recursive: true });
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-sim-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort, scpPort, mwlPort, primPort, risPort] = await freePorts(6);
const primLog = path.join(tmp, "primary.jsonl");
const CONFIG = {
  scp: { enabled: true, port: scpPort, bind: "127.0.0.1", storage_dir: path.join(tmp, "received") },
  scu: { enabled: true, poll_interval: 1, watch_dir: path.join(tmp, "outgoing"), sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  mwl: { enabled: true, port: mwlPort, bind: "127.0.0.1" },
  ris: { enabled: true, port: risPort, bind: "127.0.0.1", store_dir: path.join(tmp, "ris") },
  index: { enabled: true, path: path.join(tmp, "index.db") },
  destinations: [{ name: "Main PACS", host: "127.0.0.1", port: primPort, aet: "PRIMARY", enabled: true, emergency_trigger: true, offline_threshold_sec: 6 }],
  modalities: [{ name: "CT Room 1", aet: "CT_1", modality: "CT" }, { name: "Ultrasound", aet: "US_1", modality: "US" }],
  emergency: { armed: true, probe_interval_sec: 2, offline_threshold_sec: 6, recovery_successes: 2 },
  web: { host: "127.0.0.1", port: webPort },
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));
const BASE = "http://127.0.0.1:" + webPort;
let engine = null, chrome = null, primary = null;
const T0 = Date.now();
const stamp = () => ((Date.now() - T0) / 1000).toFixed(1) + "s";
const step = (m) => console.log("\n── [" + stamp() + "] " + m);
const note = (m) => console.log("  ·     " + m);

function startPrimary() {
  primary = spawn(PY, [path.join(SIM, "primary.py"), String(primPort), primLog], { stdio: ["ignore", "ignore", "inherit"] });
}
function modality(...args) {
  const r = spawnSync(PY, [path.join(SIM, "modality.py"), ...args.map(String)], { encoding: "utf8" });
  if (r.status !== 0) note("modality stderr: " + r.stderr.slice(-400));
  try { return JSON.parse(r.stdout); } catch (e) { return { raw: r.stdout, err: r.stderr.slice(-300) }; }
}
const status = async () => (await (await fetch(BASE + "/api/status")).json());
async function waitState(want, ms) {
  const t = Date.now();
  for (;;) {
    const e = (await status()).emergency || {};
    if (want.includes(e.state)) return { e, secs: ((Date.now() - t) / 1000).toFixed(1) };
    if (Date.now() - t > ms) throw new Error("emergency never reached " + want + " (is " + e.state + ")");
    await sleep(300);
  }
}

let dash;
async function shot(name, width = 1280, height = 860, full = true) {
  if (!SHOTS) return;
  await dash.send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: width < 600 });
  await sleep(400);
  const r = await dash.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: full });
  fs.writeFileSync(path.join(SHOTS, name + ".png"), Buffer.from(r.data, "base64"));
  note("screenshot " + name + " (" + width + "px)");
}

async function main() {
  startPrimary();
  engine = spawn(PY, ["-m", "pacs", "-c", cfgPath, "serve"], { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"] });
  engine.stdout.on("data", () => {});
  engine.stderr.on("data", (d) => { if (process.env.VERBOSE) process.stderr.write(d); });
  for (let i = 0; i < 150; i += 1) { try { if ((await fetch(BASE + "/api/status")).ok) break; } catch (e) {} await sleep(200); }

  chrome = spawn(findChrome(), ["--headless=new", "--disable-dev-shm-usage", "--no-sandbox", "--disable-gpu", "--no-first-run",
    "--remote-debugging-port=" + devPort, "--user-data-dir=" + path.join(tmp, "chrome"), "about:blank"], { stdio: "ignore" });
  let wsUrl = null;
  for (let i = 0; i < 100 && !wsUrl; i += 1) {
    try { wsUrl = (await (await fetch("http://127.0.0.1:" + devPort + "/json/version")).json()).webSocketDebuggerUrl; } catch (e) { await sleep(200); }
  }
  const cdp = await CDP.attach(wsUrl);
  const { targetId } = await cdp.send("Target.createTarget", { url: BASE + "/" });
  const pg = await cdp.page(targetId);
  dash = { send: (m, p) => cdp.send(m, p, null), ...pg };
  // screenshots need the page's session: re-route through a helper
  const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
  dash.send = (m, p) => cdp.send(m, p, sessionId);
  await pg.waitFor("document.readyState === 'complete'", 15000);

  step("0. Normal day: primary up, failover armed");
  await sleep(4000);
  const s0 = await status();
  note("emergency: " + JSON.stringify({ state: s0.emergency.state, armed: s0.emergency.armed, dests: s0.emergency.destinations || s0.emergency.health }));
  await shot("00-home-normal");

  step("1. The primary PACS goes down");
  primary.kill("SIGKILL");
  const trig = await waitState(["triggered", "active"], 60000);
  check(trig.e.state === "triggered", "the primary going down raises the prompt (" + trig.secs + "s; probe floored at 5s, threshold 6s)");
  await pg.waitFor("!document.getElementById('emgPrompt').hidden", 10000, "the failover prompt");
  await shot("01-prompt");
  await shot("01-prompt-phone", 390, 844, false);

  step("2. Someone presses Activate");
  await pg.eval("document.getElementById('emgActivate').click()", true);
  const act = await waitState(["active"], 15000);
  check(act.e.worklist_serving === true, "Activate starts the worklist");
  await sleep(1500);
  const btns = await pg.eval("[...document.querySelectorAll('#emgBannerActions button')].map(b => b.textContent + (b.classList.contains('ghost') ? ' (quiet)' : ''))");
  check(JSON.stringify(btns) === JSON.stringify(["+ New order", "Resume normal (quiet)"]),
        "the banner offers New order first and a quiet Resume: " + JSON.stringify(btns));
  // Resume while the primary is still down must ask first; answer No.
  const asked = await pg.eval(`(() => { const said = []; const was = window.confirm; window.confirm = (m) => { said.push(m); return false; };
    [...document.querySelectorAll('#emgBannerActions button')].find(b => /Resume/.test(b.textContent)).click();
    window.confirm = was; return said; })()`, true);
  await sleep(1500);
  check(asked.length === 1 && /still cannot be reached/.test(asked[0]) && (await status()).emergency.state === "active",
        "Resume while the primary is down asks first, and No leaves the emergency on");
  await shot("02-home-active");
  await shot("02-home-active-phone", 390, 844, false);

  step("3. Reception keys an order for CT Room 1 in the form");
  await pg.eval("showPanel('dlgOrders')");
  await pg.waitFor("document.getElementById('orderNew')", 5000);
  await sleep(800);
  await shot("03-orders-empty");
  const form = await pg.eval(`(() => {
    const d = document.getElementById('orderNew'); d.open = true;
    const more = d.querySelector('details'); if (more) more.open = true;
    const sel = document.getElementById('ordStationSel');
    return { stationSelect: !sel.hidden, stationOptions: [...sel.options].map(o => o.textContent + '=' + o.value),
             modOptions: [...document.getElementById('ordMod').options].map(o => o.value),
             accPlaceholder: document.getElementById('ordAcc').placeholder,
             accPrefilled: document.getElementById('ordAcc').value };
  })()`);
  note("form: " + JSON.stringify(form));
  await shot("03-order-form");
  await shot("03-order-form-phone", 390, 844, true);
  const tForm = Date.now();
  const filled = await pg.eval(`(() => {
    const set = (id, v) => { const e = document.getElementById(id); e.value = v; e.dispatchEvent(new Event('input', {bubbles:true})); e.dispatchEvent(new Event('change', {bubbles:true})); };
    set('ordPatient', 'Ruiz, Ana'); set('ordPid', 'P-1001'); set('ordDesc', 'CT Head without contrast');
    set('ordDob', '1971-04-02'); set('ordSex', 'F');
    const sel = document.getElementById('ordStationSel');
    if (!sel.hidden) { const o = [...sel.options].find(o => /CT_1/.test(o.value + o.textContent)); if (o) set('ordStationSel', o.value); }
    else set('ordStation', 'CT_1');
    return document.getElementById('ordAcc').value;
  })()`);
  note("accession field before Queue: " + JSON.stringify(filled));
  await pg.eval("document.getElementById('ordAdd').click()", true);
  await pg.waitFor("document.querySelectorAll('#ordersList .order-row').length >= 1", 10000, "the order row");
  note("form → row on screen: " + (Date.now() - tForm) + " ms");
  await sleep(1000);
  const note1 = await pg.eval("(document.querySelector('.flash, #flash, .toast') || {}).textContent || ''");
  note("flash: " + JSON.stringify(note1));
  await shot("04-order-queued");
  await shot("04-order-queued-phone", 390, 844, true);
  const open = (await (await fetch(BASE + "/api/ris/orders?status=open")).json()).orders;
  check(open.length === 1 && /^EM-\d{8}-001$/.test(open[0].accession) && open[0].station_aet === "CT_1" && open[0].outage === true,
        "the order got an accession, its room, and the outage mark: " + JSON.stringify(open.map(o => [o.accession, o.station_aet, o.modality, o.outage])));
  check(open[0].modality === "CT", "choosing CT Room 1 filled the exam type");
  check(await pg.eval("!document.getElementById('orderNew').open"), "the form folds after queuing, so the list is on screen");

  step("3b. A walk-in: name only, no ID, no accession, no room");
  const t3b = Date.now();
  await pg.eval(`(() => {
    const set = (id, v) => { const e = document.getElementById(id); e.value = v; e.dispatchEvent(new Event('input', {bubbles:true})); e.dispatchEvent(new Event('change', {bubbles:true})); };
    set('ordPatient', 'Unknown trauma'); set('ordMod', 'CT'); set('ordDesc', 'CT Trauma');
    document.getElementById('ordAdd').click();
  })()`, true);
  await sleep(1500);
  note("walk-in flash: " + JSON.stringify(await pg.eval("(document.querySelector('.flash, #flash, .toast') || {}).textContent || ''")) + " in " + (Date.now() - t3b) + "ms");
  const open2 = (await (await fetch(BASE + "/api/ris/orders?status=open")).json()).orders;
  note("open orders: " + JSON.stringify(open2.map(o => ({ name: o.patient_name || o.patient, acc: o.accession, pid: o.patient_id, st: o.station_aet }))));
  await shot("05-two-orders");

  step("4. The CT console asks the worklist");
  const f = modality("find", mwlPort, "CT_1");
  check((f.items || []).some(i => /Ruiz/.test(i.name) && /^EM-/.test(i.acc)), "CT_1 gets the order from the worklist, accession included: " + JSON.stringify(f.items && f.items.map(i => [i.name, i.acc])));
  const fu = modality("find", mwlPort, "US_1");
  note("US_1 worklist (CT query keys): " + JSON.stringify(fu));
  await sleep(2500);
  await shot("06-after-worklist-query");

  step("5. The CT scans and sends the study back");
  const item = (f.items || []).find(i => /Ruiz/i.test(i.name));
  if (!item) throw new Error("the CT console never got the order");
  const tStore = Date.now();
  note("C-STORE: " + JSON.stringify(modality("store", scpPort, "CT_1", JSON.stringify(item), 3)));
  let closed = null;
  for (let i = 0; i < 60 && !closed; i += 1) {
    const all = (await (await fetch(BASE + "/api/ris/orders")).json()).orders;
    closed = all.find(o => o.accession === item.acc && o.status !== "open");
    if (!closed) await sleep(500);
  }
  check(!!closed && closed.close_reason === "matched", "the study closes its order (" + (Date.now() - tStore) + "ms)");
  await sleep(2500);
  const s5 = await status();
  note("emergency now: " + JSON.stringify({ state: s5.emergency.state, held: s5.emergency.held_remaining }));
  await shot("07-order-closed");
  const badge = await pg.eval("[document.getElementById('stuckBadge').title, document.getElementById('stuckBadge').classList.contains('warn')]");
  check(/held for the primary/.test(badge[0]) && !badge[1], "held images are counted as held, not as a fault: " + JSON.stringify(badge));
  await pg.eval("showPanel('dlgStudies')"); await sleep(1500);
  await shot("08-studies-held");
  await pg.eval("showPanel('dlgServices')"); await sleep(1500);
  await shot("09-home-held");

  step("6. The primary comes back");
  startPrimary();
  const rec = await waitState(["recovering", "idle"], 60000);
  note("state " + rec.e.state + " after " + rec.secs + "s; held_remaining=" + rec.e.held_remaining);
  await sleep(1500);
  await shot("10-recovering");
  let got = 0;
  for (let i = 0; i < 60; i += 1) {
    got = fs.existsSync(primLog) ? fs.readFileSync(primLog, "utf8").trim().split("\n").filter(Boolean).length : 0;
    if (got >= 3) break; await sleep(500);
  }
  check(got >= 3, "the primary received the " + got + " held images");
  await sleep(3000);
  const s6 = await status();
  note("emergency now: " + JSON.stringify({ state: s6.emergency.state, held: s6.emergency.held_remaining }));
  await shot("11-flushed");

  step("7. Resume normal");
  const hasResume = await pg.eval("[...document.querySelectorAll('#emgBannerActions button')].map(b => b.textContent)");
  note("banner buttons: " + JSON.stringify(hasResume));
  const asked2 = await pg.eval(`(() => { const said = []; const was = window.confirm; window.confirm = (m) => { said.push(m); return true; };
    [...document.querySelectorAll('#emgBannerActions button')].find(b => /Resume/.test(b.textContent)).click();
    window.confirm = was; return said; })()`, true);
  check(asked2.length === 0, "Resume once the primary is back does not ask");
  const done = await waitState(["idle", "off"], 15000);
  await sleep(1500);
  check(done.e.state === "idle", "Resume normal returns to idle");
  const walkin = modality("find", mwlPort, "CT_1");
  check((walkin.items || []).some(i => /Unknown trauma/.test(i.name)), "the walk-in typed during the outage is still on the worklist after Resume");
  await shot("12-normal-again");
  await pg.eval("showPanel('dlgOrders')"); await sleep(2000);
  const notice = await pg.eval("[!document.getElementById('ordOutage').hidden, document.getElementById('ordOutageText').textContent]");
  check(notice[0] && /^2 orders were typed here during the outage/.test(notice[1]), "after the outage, its orders are listed for the RIS: " + JSON.stringify(notice[1]));
  note("outage pills: " + JSON.stringify(await pg.eval("[...document.querySelectorAll('.order-outage:not([hidden])')].map(e => e.textContent)")));
  await shot("13-outage-list");
  await shot("13-outage-list-phone", 390, 844, true);
  await pg.eval("document.getElementById('tab_ordClosed').click()"); await sleep(1500);
  await shot("14-closed");

  await pg.eval("document.getElementById('tab_ordOpen').click()"); await sleep(800);
  await pg.eval("window.confirm = () => true; document.getElementById('ordOutageDone').click()", true);
  await sleep(2000);
  check(await pg.eval("document.getElementById('ordOutage').hidden"), "Entered in the RIS clears the list");
  check(cdp.errors.length === 0, "no uncaught page exceptions: " + JSON.stringify(cdp.errors));
}

try { await main(); } catch (e) { bad("threw: " + (e.stack || e)); }
finally {
  try { chrome && chrome.kill("SIGKILL"); } catch (e) {}
  try { engine && engine.kill("SIGTERM"); } catch (e) {}
  try { primary && primary.kill("SIGKILL"); } catch (e) {}
  console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll emergency-shift checks passed.");
  process.exit(failures ? 1 : 0);
}
