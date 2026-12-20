/* End-to-end: the New order form fits its panel, against a REAL engine.
 *   node pacs/web/tests/order-form-layout.e2e.mjs
 *
 * The form is a grid, and a 1fr grid column cannot shrink below the widest thing
 * in it. The exam-type <select> is as wide as its longest option (464px in
 * English, 544px in Russian), so the form used to stick out of the Orders panel
 * at most window widths under about 1100px: by 164px on a 360px phone, by 323px
 * at 700px beside the sidebar. Reception could not see the right-hand end of
 * any field without scrolling the panel sideways.
 *
 * Checked at ten widths in all five languages, new and in edit mode with a
 * long-named room picked: nothing in the form reaches past the form's own right
 * edge, the panel does not scroll sideways, the page does not either, and the
 * columns are equal whatever the options say.
 *
 * BREAK=1 puts the old column rule back with a <style> tag and should make this
 * FAIL — that is how to check the test still sees the defect.
 *
 * Needs a Python with the engine's requirements (set PYTHON=, default python3)
 * and a chromium binary (set CHROME=). Harness copied from
 * worklist-asks.e2e.mjs. */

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
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-orderform-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort] = await freePorts(2);
// A room with a long name: the room picker is a <select> too, and as wide as its longest option.
const LONG_ROOM = "Ultrasound room on the ground floor of the main building";
const CONFIG = {
  scp: { enabled: false, storage_dir: path.join(tmp, "received") },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing"), sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  ris: { store_dir: path.join(tmp, "ris") },
  index: { enabled: false },
  web: { host: "127.0.0.1", port: webPort },
  modalities: [{ name: LONG_ROOM, aet: "US_ROOM1", modality: "US", enabled: true },
               { name: "CT", aet: "CT_ER_01", modality: "CT", enabled: true }],
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));
const BASE = "http://127.0.0.1:" + webPort;
const wr = { "Content-Type": "application/json", "X-Carino": "1" };
const WIDTHS = [320, 360, 390, 480, 620, 700, 768, 900, 1024, 1280];
const LANGS = ["en", "es", "pt-BR", "ja", "ru"];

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

/* What is measured. The form's own box is the reference, so the order list under it — which has
   its own rows and its own rules — is not this file's business. */
const MEASURE = `(function () {
  const form = document.getElementById('orderNew'), body = document.querySelector('#dlgOrders .modal-body');
  const edge = form.getBoundingClientRect().right, d = document.documentElement;
  const out = [].filter.call(form.querySelectorAll('*'), (el) => el.offsetParent !== null && el.getBoundingClientRect().right - edge > 0.5);
  const tracks = (sel) => getComputedStyle(document.querySelector(sel)).gridTemplateColumns.split(' ').map(parseFloat);
  return {
    page: d.scrollWidth - d.clientWidth, panel: body.scrollWidth - body.clientWidth,
    out: out.length, first: out.length ? (out[0].id || out[0].tagName.toLowerCase()) : '',
    form: tracks('.order-form'), more: tracks('.order-form-more'),
  };
})()`;
const setWidth = async (w) => {
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: w, height: 1000, deviceScaleFactor: 1, mobile: false });
  await sleep(120);
};
const equal = (tracks) => tracks.every((t) => Math.abs(t - tracks[0]) < 1);

/* Every width in the language now set. Returns the worst case as text, or '' when all fit. */
async function sweep() {
  const misses = [];
  for (const w of WIDTHS) {
    await setWidth(w);
    const m = await cdp.eval(MEASURE);
    if (m.page > 0 || m.panel > 0 || m.out > 0) {
      misses.push(w + "px: page +" + m.page + ", panel +" + m.panel + ", " + m.out + " element(s) past the form" + (m.first ? " (first: " + m.first + ")" : ""));
    }
    if (!equal(m.form) || !equal(m.more)) misses.push(w + "px: unequal columns " + JSON.stringify([m.form, m.more]));
  }
  return misses.join("; ");
}

async function main() {
  await startEngine();
  const add = await (await fetch(BASE + "/api/ris/orders", { method: "POST", headers: wr,
    body: JSON.stringify({ patient_name: "SYNTHETIC^PERSONA", patient_id: "E2E-FORM", modality: "US",
                           study_desc: "Layout check", patient_age: "40", indication: "Layout check" }) })).json();
  check(add.ok !== false, "an order exists to edit: " + JSON.stringify(add.code || add.message || ""));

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

  await cdp.goto(BASE + "/");
  await cdp.waitFor("document.getElementById('navOrders') && document.getElementById('navOrders').offsetParent !== null", 10000, "the dashboard");
  await cdp.eval("document.getElementById('navOrders').click()");
  await cdp.waitFor("!document.getElementById('dlgOrders').hidden && document.querySelector('#ordersList .order-row')", 10000, "the Orders panel and its row");
  if (process.env.BREAK) {
    await cdp.eval(`(function () {
      const s = document.createElement('style');
      s.textContent = '.order-form, .order-form-more { grid-template-columns: 1fr 1fr !important; }' +
        '@media (max-width: 620px) { .order-form, .order-form-more { grid-template-columns: 1fr !important; } }';
      document.head.appendChild(s);
    })()`);
    console.log("  BREAK: the old column rule is back in — the checks below should fail");
  }

  console.log("\n── New order, empty, More details open ──");
  await cdp.eval("document.getElementById('orderNew').open = true; document.querySelector('#orderNew .order-more').open = true");
  await cdp.waitFor("!document.getElementById('ordStationSel').hidden && document.getElementById('ordStationSel').options.length > 2", 8000, "the room picker");
  for (const lang of LANGS) {
    await cdp.eval(`window.CarinoLang.set('${lang}')`);
    await cdp.waitFor(`document.documentElement.lang === '${lang}'`, 5000, "the switch to " + lang);
    await sleep(200);
    const misses = await sweep();
    check(!misses, lang + ": the form fits at " + WIDTHS.length + " widths from " + WIDTHS[0] + " to " + WIDTHS[WIDTHS.length - 1] + "px" + (misses ? " — " + misses : ""));
  }

  console.log("\n── The same order being edited, the long-named room picked ──");
  await cdp.eval("window.CarinoLang.set('en')");
  await cdp.waitFor("document.documentElement.lang === 'en'", 5000, "the switch back to en");
  await setWidth(1280);
  await cdp.eval("document.querySelector('#ordersList .order-row .order-edit').click()");
  await cdp.waitFor("!document.getElementById('ordEditCancel').hidden && document.getElementById('ordAge').value === '40'", 8000, "edit mode");
  await cdp.eval("document.querySelector('#orderNew .order-more').open = true; document.getElementById('ordStationSel').value = 'US_ROOM1'");
  const picked = await cdp.eval("document.getElementById('ordStationSel').selectedOptions[0].textContent");
  check(picked.indexOf(LONG_ROOM) >= 0, "the long room name is the one shown: " + JSON.stringify(picked));
  for (const lang of ["en", "ru"]) {
    await cdp.eval(`window.CarinoLang.set('${lang}')`);
    await cdp.waitFor(`document.documentElement.lang === '${lang}'`, 5000, "the switch to " + lang);
    await sleep(200);
    const misses = await sweep();
    check(!misses, lang + ": it still fits with Cancel edit beside Save" + (misses ? " — " + misses : ""));
  }

  console.log("\n── The columns ──");
  await cdp.eval("window.CarinoLang.set('en')");
  await cdp.waitFor("document.documentElement.lang === 'en'", 5000, "the switch back to en");
  await setWidth(1280);
  const wide = await cdp.eval(MEASURE);
  // A wide form is four columns (three rows for the whole order); More details takes three of them.
  check(wide.form.length === 4 && wide.more.length >= 3, "at 1280px: four columns, and three or more inside More details: " + JSON.stringify([wide.form, wide.more]));
  await setWidth(360);
  const phone = await cdp.eval(MEASURE);
  check(phone.form.length === 1 && phone.more.length === 1, "at 360px: one column: " + JSON.stringify([phone.form, phone.more]));
  const sel = await cdp.eval(`(function () {
    const s = document.getElementById('ordMod'), l = s.closest('label');
    return { select: Math.round(s.getBoundingClientRect().width), label: Math.round(l.getBoundingClientRect().width), ellipsis: getComputedStyle(s).textOverflow };
  })()`);
  check(sel.select <= sel.label && sel.ellipsis === "ellipsis", "the exam-type select is no wider than its column and ellipsises: " + JSON.stringify(sel));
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
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll order-form layout checks passed.");
process.exit(failures ? 1 : 0);
