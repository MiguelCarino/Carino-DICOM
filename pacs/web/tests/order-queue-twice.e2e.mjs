/* End-to-end: Queue pressed twice makes one order, against a REAL engine.
 *   node pacs/web/tests/order-queue-twice.e2e.mjs
 *
 * The case the Idempotency-Key exists for. Reception fills the order form and
 * presses Queue; the engine creates the order, but the answer never reaches the
 * browser (a timeout, a dropped link). The form still holds what was typed and
 * says the call failed, so the natural thing is to press Queue again. Without a
 * key that is a second open order for one exam, with a second Study Instance
 * UID.
 *
 * Here the first answer is thrown away on its way back to the page (the engine
 * has already stored the order), Queue is pressed again, and the engine must
 * hold ONE order. Then: the same details typed again after a success are a new
 * order with a new key, and a form changed after a lost answer is a different
 * order with a new key, not a 409.
 *
 * BREAK=1 strips the Idempotency-Key from every request on its way out and
 * should make this FAIL — that is how to check the test still sees the defect.
 *
 * Needs a Python with the engine's requirements (set PYTHON=, default python3)
 * and a chromium binary (set CHROME=). Harness copied from
 * order-form-layout.e2e.mjs, plus request interception. Synthetic patients. */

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
  constructor(ws) { this.ws = ws; this.id = 0; this.waiting = new Map(); this.session = null; this.errors = []; this.onPaused = () => {}; }
  static async attach(wsUrl) {
    const ws = new WebSocket(wsUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error("cdp connect failed")); });
    const cdp = new CDP(ws);
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.method === "Fetch.requestPaused") { cdp.onPaused(msg.params); return; }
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
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-queuetwice-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort] = await freePorts(2);
const CONFIG = {
  scp: { enabled: false, storage_dir: path.join(tmp, "received") },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing"), sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  ris: { store_dir: path.join(tmp, "ris") },
  index: { enabled: false },
  web: { host: "127.0.0.1", port: webPort },
  modalities: [{ name: "Ultrasound", aet: "US_ROOM1", modality: "US", enabled: true }],
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));
const BASE = "http://127.0.0.1:" + webPort;
const BREAK = process.env.BREAK === "1";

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

/* Every create the page sends, as the engine was about to see it, and a switch that loses the
   next answer: the request reaches the engine, the response is failed before the page reads it. */
const posts = [];
let loseNextAnswer = false, lost = 0;
const keyOf = (headers) => { for (const k of Object.keys(headers || {})) if (k.toLowerCase() === "idempotency-key") return headers[k]; return ""; };
function intercept(p) {
  const create = p.request.method === "POST";
  if (p.responseStatusCode === undefined && p.responseErrorReason === undefined) {     // on its way out
    if (create) posts.push({ key: keyOf(p.request.headers), body: JSON.parse(p.request.postData || "{}") });
    const params = { requestId: p.requestId };
    if (create && BREAK) {
      params.headers = Object.entries(p.request.headers).filter(([k]) => k.toLowerCase() !== "idempotency-key").map(([name, value]) => ({ name, value }));
    }
    cdp.send("Fetch.continueRequest", params).catch(() => {});
    return;
  }
  if (create && loseNextAnswer) {                                                       // on its way back
    loseNextAnswer = false; lost += 1;
    cdp.send("Fetch.failRequest", { requestId: p.requestId, errorReason: "ConnectionReset" }).catch(() => {});
    return;
  }
  cdp.send("Fetch.continueRequest", { requestId: p.requestId }).catch(() => {});
}

const stored = async () => (await (await fetch(BASE + "/api/ris/orders")).json()).orders || [];
const fill = (name, pid, desc) => cdp.eval(`(function () {
  document.getElementById('ordPatient').value = ${JSON.stringify(name)};
  document.getElementById('ordPid').value = ${JSON.stringify(pid)};
  document.getElementById('ordDesc').value = ${JSON.stringify(desc)};
})()`);
const form = () => cdp.eval(`({ patient: document.getElementById('ordPatient').value, pid: document.getElementById('ordPid').value,
  toast: document.getElementById('toast').className, said: document.getElementById('toast').textContent.trim(), busy: document.getElementById('ordAdd').disabled })`);
/* Press Queue and wait until the page has dealt with the answer (or the lack of one). */
async function pressQueue() {
  const before = posts.length;
  await cdp.eval("document.getElementById('ordAdd').click()");
  const deadline = Date.now() + 10000;
  while (posts.length === before || (await form()).busy) {
    if (Date.now() > deadline) throw new Error("Queue was pressed and nothing came of it");
    await sleep(100);
  }
  await sleep(150);
}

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
  cdp.onPaused = intercept;
  await cdp.send("Fetch.enable", { patterns: [
    { urlPattern: "*/api/ris/orders", requestStage: "Request" },
    { urlPattern: "*/api/ris/orders", requestStage: "Response" },
  ] });

  await cdp.goto(BASE + "/");
  await cdp.waitFor("document.getElementById('navOrders') && document.getElementById('navOrders').offsetParent !== null", 10000, "the dashboard");
  await cdp.eval("document.getElementById('navOrders').click()");
  await cdp.waitFor("!document.getElementById('dlgOrders').hidden && document.getElementById('ordAdd').offsetParent !== null", 10000, "the Orders panel");
  check((await stored()).length === 0, "the engine starts with no orders");

  // 1. The answer is lost.
  await fill("SYNTHETIC^UNA", "E2E-TWICE-1", "Queue twice");
  loseNextAnswer = true;
  await pressQueue();
  let f = await form();
  check(lost === 1 && posts.length === 1, "the first Queue reached the engine and its answer was lost: " + JSON.stringify({ lost, posts: posts.length }));
  check(/\bbad\b/.test(f.toast) && !/queued/i.test(f.said), "the page says the call failed and does not say queued: " + JSON.stringify(f.said.slice(0, 60)));
  check(f.patient === "SYNTHETIC^UNA" && f.pid === "E2E-TWICE-1", "and the form still holds what was typed");
  check((await stored()).length === 1, "the engine has the order all the same: " + (await stored()).length);

  // 2. Queue again.
  await pressQueue();
  f = await form();
  const after = await stored();
  check(after.length === 1, "Queue pressed again: the engine still has ONE order, got " + after.length);
  check(posts.length === 2 && posts[0].key && posts[0].key === posts[1].key, "both presses carried the same Idempotency-Key: " + JSON.stringify(posts.map((p) => p.key)));
  check(JSON.stringify(posts[0].body) === JSON.stringify(posts[1].body), "and the same order");
  // No worklist runs in this fixture, so "queued" comes in the warning colour ("Order queued, but
  // no Modality Worklist is enabled"). The sentence tells a queued order from a refused one.
  check(/^Order queued/.test(f.said) && f.patient === "" && f.pid === "", "the second press reads as queued and clears the form: " + JSON.stringify(f.said.slice(0, 60)));
  check(await cdp.eval("document.querySelectorAll('#ordersList .order-row').length") === 1, "the Open list shows one row");

  // 3. The same details typed again after a success are a new order.
  await fill("SYNTHETIC^UNA", "E2E-TWICE-1", "Queue twice");
  await pressQueue();
  check((await stored()).length === 2, "the same details typed again after a success are a second order: " + (await stored()).length);
  check(posts[2].key && posts[2].key !== posts[0].key, "under a new key");

  // 4. A form changed after a lost answer is a different order, not a refused repeat.
  await fill("SYNTHETIC^DOS", "E2E-TWICE-2", "Queue twice");
  loseNextAnswer = true;
  await pressQueue();
  await fill("SYNTHETIC^DOS", "E2E-TWICE-2", "Queue twice, corrected");
  await pressQueue();
  f = await form();
  check(posts.length === 5 && posts[4].key !== posts[3].key, "a form changed after a lost answer goes out under a new key: " + JSON.stringify(posts.slice(3).map((p) => p.key)));
  check(/^Order queued/.test(f.said) && f.patient === "", "and is queued, not refused as a reused key: " + JSON.stringify(f.said.slice(0, 60)));
  check((await stored()).length === 4, "so the engine holds both versions, four orders in all: " + (await stored()).length);

  check(new Set(posts.map((p) => p.key)).size === 4 && posts.every((p) => /^[\x21-\x7e]{1,255}$/.test(p.key)), "five presses, four keys, each one the engine accepts");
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
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll queue-twice checks passed.");
process.exit(failures ? 1 : 0);
