/* End-to-end: dashboard behaviours a code review found wrong, against a REAL
 * engine in a REAL browser.
 *   node pacs/web/tests/review-ui.e2e.mjs
 *
 * Each block below is one finding, and each check failed before its fix:
 *   1. a #devpeer link (reload, bookmark) landed on Home on a --dev-peer build;
 *   2. the log view went quiet after an engine restart (its line numbers start again);
 *   3. two log polls in flight at once drew every line twice (and the log is polled fast only
 *      while it is on screen);
 *   4. a failed background Pending refresh wiped the rows being typed into;
 *   5. a language switch mid-edit relabelled "Save changes" back to "Queue order";
 *   6. a failed worklist Clear said nothing (an unhandled rejection);
 *   7. a folder drop said "Storage folder → …" in green when the Save had failed;
 *   8. a wrong password at the picker unpicked the profile and hid the field;
 *   9. Reception polled /api/log all day: one "denied" audit record every 1.5 s;
 *  10. the navbar said a red "offline" to every profile without config.read;
 *  11. the Clear buttons showed for a profile without services.control;
 *  12. the "list profiles" box never reverted after a refused save;
 *  13. signing in again after a 401 threw away unsaved Settings and Destinations edits.
 *
 * Drives headless Chromium over the DevTools protocol (no puppeteer, no npm:
 * node 22 has a WebSocket client built in). Needs python3 with flask/pydicom/
 * pynetdicom on PATH and a chromium binary; set CHROME= to point at one. */

import { spawn, spawnSync } from "child_process";
import fs from "fs";
import net from "net";
import os from "os";
import path from "path";
import { fileURLToPath } from "url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");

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
    return targetId;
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
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-review-ui-"));
const cfgPath = path.join(tmp, "config.json");
const received = path.join(tmp, "received");
fs.mkdirSync(received, { recursive: true });
const [webPort, scpPort, devPort] = await freePorts(3);

const CONFIG = {
  scp: { enabled: true, aet: "REVIEWPACS", bind: "127.0.0.1", port: scpPort, storage_dir: received },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing") },
  destinations: [
    { name: "Ward PACS", host: "10.99.0.5", port: 11199, aet: "WARDAET", enabled: true },
  ],
  ris: { enabled: false, store_dir: path.join(tmp, "ris") },
  web: { host: "127.0.0.1", port: webPort },
  audit: { enabled: true, dir: path.join(tmp, "audit") },
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));

const BASE = "http://127.0.0.1:" + webPort;
let engine = null, chrome = null, cdp = null;

async function waitForEngine() {
  for (let i = 0; i < 100; i += 1) {
    try { if ((await fetch(BASE + "/api/status")).ok) return; } catch (e) { /* not up yet */ }
    await sleep(200);
  }
  throw new Error("engine did not come up on " + BASE);
}

function startEngine() {
  // --dev-peer only offers the bench archive; nothing is created unless asked.
  engine = spawn("python3", ["-m", "pacs", "-c", cfgPath, "serve", "--dev-peer"],
                 { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"] });
  engine.stdout.on("data", () => {});
  engine.stderr.on("data", (d) => { if (process.env.VERBOSE) process.stderr.write(d); });
  return waitForEngine();
}

async function stopEngine() {
  if (!engine) return;
  engine.kill("SIGTERM");
  for (let i = 0; i < 50 && engine.exitCode === null; i += 1) await sleep(100);
  if (engine.exitCode === null) engine.kill("SIGKILL");
  engine = null;
  await sleep(200);
}

const pageFetch = (url, init) =>
  cdp.eval(`fetch(${JSON.stringify(url)}, ${JSON.stringify(init || {})}).then(r => r.text())`).then(JSON.parse);
const W = { "Content-Type": "application/json", "X-Carino": "1" };

async function signInAs(name, password) {
  await cdp.eval("(async () => { try { await fetch('/api/logout', {method:'POST',headers:{'X-Carino':'1'}}); } catch(e){} })()");
  await cdp.goto(BASE + "/");
  await cdp.waitFor("!document.getElementById('authGate').hidden", 15000, "the sign-in gate");
  await cdp.waitFor("document.querySelectorAll('#authPeople .person').length > 0", 10000, "the profile picker");
  await pickPerson(name);
  if (password !== undefined) {
    await cdp.waitFor("!document.getElementById('authPwWrap').hidden", 5000, "the password field");
    await cdp.eval(`(function () {
      document.getElementById('authPassword').value = ${JSON.stringify(password)};
      document.getElementById('authLogin').click();
    })()`);
  }
  await cdp.waitFor("document.getElementById('authGate').hidden", 15000, "the dashboard after sign-in");
  await sleep(600);
}

async function pickPerson(name) {
  const clicked = await cdp.eval(`(function () {
    const b = [].slice.call(document.querySelectorAll('#authPeople .person'))
      .filter((e) => e.querySelector('b').textContent.trim() === ${JSON.stringify(name)})[0];
    if (!b) return false;
    b.click();
    return true;
  })()`);
  if (!clicked) throw new Error("no picker button for " + name);
}

const toast = () => cdp.eval(`(function () {
  const t = document.getElementById('toast');
  return { shown: !t.hidden, ok: t.classList.contains('ok'), text: t.textContent };
})()`);

async function main() {
  await startEngine();
  chrome = spawn(findChrome(), [
    "--headless=new", "--disable-dev-shm-usage", "--disable-gpu", "--no-sandbox",
    "--remote-debugging-port=" + devPort,
    "--user-data-dir=" + path.join(tmp, "chrome"),
    "about:blank",
  ], { stdio: ["ignore", "pipe", "pipe"] });
  chrome.stderr.on("data", () => {});

  let wsUrl = null;
  for (let i = 0; i < 100 && !wsUrl; i += 1) {
    try {
      const r = await fetch("http://127.0.0.1:" + devPort + "/json/version");
      if (r.ok) wsUrl = (await r.json()).webSocketDebuggerUrl;
    } catch (e) { /* not up yet */ }
    if (!wsUrl) await sleep(200);
  }
  if (!wsUrl) throw new Error("chromium devtools did not come up");
  cdp = await CDP.attach(wsUrl);
  await cdp.open();

  /* ---- 1. #devpeer deep link ------------------------------------------ */
  await cdp.goto(BASE + "/#devpeer");
  await cdp.waitFor("document.getElementById('authGate').hidden", 15000, "the token-less dashboard");
  await sleep(2500);       // the first status poll, which is what says the panel exists
  const dp = await cdp.eval("({ panel: activePanel, hash: location.hash, shown: !document.getElementById('dlgDevPeer').hidden })");
  check(dp.panel === "dlgDevPeer" && dp.shown, "a #devpeer link opens the Dev peer panel on a --dev-peer build: " + JSON.stringify(dp));

  // The rest drives functions directly; the pollers would race them.
  await cdp.eval("stopPollers(); 1");
  await sleep(300);

  // The log is fetched fast only while it is on screen (js/06-logs.js logInView): read it there.
  await cdp.eval("goTo('dlgActivity', 'logs'); 1");
  await sleep(800);

  /* ---- 2. log after an engine restart --------------------------------- */
  // A restart is a newest line number below ours; a huge logSeq is exactly that state.
  const before = await cdp.eval("document.querySelectorAll('#log .line').length");
  await cdp.eval("logSeq = 100000; pollLog()");
  const after = await cdp.eval("({ seq: logSeq, lines: document.querySelectorAll('#log .line').length })");
  const last = (await pageFetch("/api/log?since=0")).last_seq;
  check(after.seq > 0 && after.seq <= last && after.lines > before,
        "after a restart the log starts again from the new process's first line: " + JSON.stringify({ before, after, last }));

  /* ---- 3. overlapping log polls --------------------------------------- */
  await cdp.eval(`(function () {
    document.getElementById('log').textContent = '';
    logSeq = 0;
    window.__logReqs = 0; window.__seqs = new Set();
    window.__realFetch = window.__realFetch || window.fetch;
    window.fetch = async (url, init) => {
      if (String(url).indexOf('/api/log?') === 0) {
        window.__logReqs += 1;
        await new Promise((r) => setTimeout(r, 800));      // slower than the timer
        const res = await window.__realFetch(url, init);
        const body = await res.clone().json();
        (body.entries || []).forEach((e) => window.__seqs.add(e.seq));
        return res;
      }
      return window.__realFetch(url, init);
    };
    return 1;
  })()`);
  await cdp.eval("Promise.all([pollLog(), pollLog()]).then(() => 1)");
  const dup = await cdp.eval("({ reqs: window.__logReqs, lines: document.querySelectorAll('#log .line').length, distinct: window.__seqs.size })");
  check(dup.lines === dup.distinct && dup.lines > 0,
        "two log polls in flight draw each line once: " + JSON.stringify(dup));
  await cdp.eval("window.fetch = window.__realFetch; 1");

  /* ---- 3b. no fast log poll while nobody can see the log -------------- */
  // Home with Recent activity folded: nothing within 15 s of the last fetch; unfolding fetches at once.
  const quiet = await cdp.eval(`(async function () {
    goTo('dlgServices');
    document.getElementById('ovMore').open = false;
    await new Promise((r) => setTimeout(r, 300));
    let n = 0;
    const real = window.fetch;
    window.fetch = (url, init) => { if (String(url).indexOf('/api/log?') === 0) n += 1; return real(url, init); };
    logPolledAt = Date.now();
    await pollLog(); await pollLog(); await pollLog();
    const hidden = n;
    document.getElementById('ovMore').open = true;
    await new Promise((r) => setTimeout(r, 600));
    const shown = n;
    window.fetch = real;
    return { hidden, shown };
  })()`);
  check(quiet.hidden === 0 && quiet.shown >= 1,
        "the log is not polled while folded away, and is fetched when Recent activity opens: " + JSON.stringify(quiet));

  /* ---- 4. Pending: a failed background refresh keeps the typed rows ---- */
  await cdp.eval(`(function () {
    goTo('dlgStudies', 'pending');
    window.__pend = [];       // queued answers for /api/pending: {delay, status, body}
    window.fetch = async (url, init) => {
      if (String(url) === '/api/pending') {
        const a = window.__pend.shift() || { status: 503, body: { error: 'busy' } };
        await new Promise((r) => setTimeout(r, a.delay || 0));
        return new Response(JSON.stringify(a.body), { status: a.status, headers: { 'Content-Type': 'application/json' } });
      }
      return window.__realFetch(url, init);
    };
    return 1;
  })()`);
  const ITEM = { id: "pend-1", kind: "pdf", filename: "scan.pdf", source: "", patient: "", patient_id: "",
                 accession: "", study_date: "", study_desc: "", series_desc: "" };
  await cdp.eval(`window.__pend.push({ status: 200, body: { ok: true, items: [${JSON.stringify(ITEM)}] } }); loadPending().then(() => 1)`);
  await cdp.eval("document.querySelector('#pendingList .pend-row .pf-patient').value = 'Typed^Name'; 1");
  await cdp.eval("window.__pend.push({ status: 503, body: { error: 'busy' } }); loadPending({ merge: true }).then(() => 1)");
  const kept = await cdp.eval(`(function () {
    const i = document.querySelector('#pendingList .pend-row .pf-patient');
    return i ? i.value : null;
  })()`);
  check(kept === "Typed^Name", "a failed background refresh leaves the row and what was typed: " + JSON.stringify(kept));
  // An older request that fails after a newer one drew must not replace the list.
  await cdp.eval(`(function () {
    window.__pend.push({ delay: 600, status: 503, body: { error: 'busy' } });
    window.__pend.push({ delay: 0, status: 200, body: { ok: true, items: [${JSON.stringify(ITEM)}] } });
    const slow = loadPending();
    const fast = loadPending();
    return Promise.all([slow, fast]).then(() => 1);
  })()`);
  check(await cdp.eval("document.querySelectorAll('#pendingList .pend-row').length === 1"),
        "a stale failure does not overwrite the newer list with 'Could not load'");
  await cdp.eval("window.fetch = window.__realFetch; 1");

  /* ---- 5. language switch while editing an order ----------------------- */
  const made = await pageFetch("/api/ris/orders", { method: "POST", headers: W,
    body: JSON.stringify({ accession: "ACC-1", patient: "Ana Ruiz", patient_id: "P-1", modality: "CT" }) });
  check(made.ok === true, "an order to edit");
  const orders = await pageFetch("/api/ris/orders");
  const order = (orders.orders || orders.items || []).filter((o) => o.accession === "ACC-1")[0];
  await cdp.eval(`goTo('dlgOrders'); editOrder(${JSON.stringify(order)}); 1`);
  await cdp.eval("window.CarinoLang.set('es'); 1");
  await sleep(700);
  const lbl = await cdp.eval("({ btn: document.getElementById('ordAdd').textContent.trim(), want: t('Save changes'), banner: document.getElementById('ordEditing').textContent })");
  check(lbl.btn === lbl.want && lbl.want !== "Save changes",
        "the button still says Save changes after a language switch: " + JSON.stringify(lbl));
  await cdp.eval("endOrderEdit(); window.CarinoLang.set('en'); 1");
  await sleep(500);
  check(await cdp.eval("document.getElementById('ordAdd').textContent.trim() === 'Queue order'"),
        "…and Queue order once the edit ends");

  /* ---- 6. a worklist Clear that fails says so -------------------------- */
  const errsBefore = cdp.errors.length;
  await cdp.eval(`(function () {
    window.confirm = () => true;
    window.fetch = (url, init) => String(url) === '/api/worklist/caught/clear'
      ? Promise.reject(new TypeError('Failed to fetch')) : window.__realFetch(url, init);
    location.hash = '#log/trouble';
    return 1;
  })()`);
  await sleep(500);
  await cdp.eval("document.getElementById('caughtClear').click(); 1");
  await sleep(500);
  const ct = await toast();
  check(ct.shown && !ct.ok, "a failed Clear shows a red note: " + JSON.stringify(ct));
  check(cdp.errors.length === errsBefore, "…and leaves no unhandled rejection" +
        (cdp.errors.length > errsBefore ? ": " + cdp.errors[errsBefore] : ""));
  await cdp.eval("window.fetch = window.__realFetch; 1");

  /* ---- 7. folder drop when the Save fails ------------------------------ */
  // Somebody else saved since this tab loaded: the Save is refused with 409.
  await pageFetch("/api/config", { method: "POST", headers: W,
    body: JSON.stringify(Object.assign({}, CONFIG, { scu: Object.assign({}, CONFIG.scu, { enabled: false, watch_dir: path.join(tmp, "out2") }) })) });
  await cdp.eval("goTo('dlgServices'); 1");
  await sleep(300);
  await cdp.eval(`(function () {
    document.getElementById('toast').hidden = true;      // the last check's note
    const ev = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(ev, 'dataTransfer', { value: { items: [], files: [{ path: ${JSON.stringify(path.join(tmp, "elsewhere"))} }] } });
    document.getElementById('receiverCard').dispatchEvent(ev);
    return 1;
  })()`);
  await sleep(1200);
  const dropped = await toast();
  const onDisk = JSON.parse(fs.readFileSync(cfgPath, "utf8")).scp.storage_dir;
  check(onDisk === received, "the refused drop did not change the stored folder");
  check(!(dropped.shown && dropped.ok && /→/.test(dropped.text)),
        "…and no green 'Storage folder →' note claims it did: " + JSON.stringify(dropped));
  check(await cdp.eval("!document.getElementById('cfgStale').hidden"), "…the stale-config banner says why");
  await cdp.eval("loadConfig().then(() => 1)");

  /* ---- profiles on ---------------------------------------------------- */
  const seeded = await pageFetch("/api/profiles/seed", { method: "POST", headers: { "X-Carino": "1" } });
  check(seeded.ok === true, "profiles seeded");
  const profiles = (await (await fetch(BASE + "/api/profiles")).json()).profiles;
  const idOf = (n) => profiles.filter((p) => p.name === n)[0].id;
  const pw = await pageFetch("/api/profiles/save", { method: "POST", headers: W,
    body: JSON.stringify({ id: idOf("Reception"), password: { action: "set", value: "front-desk-2026" } }) });
  check(pw.ok === true, "a password on Reception");
  // IT keeps config.read and loses services.control: it reads the probes and may not clear them.
  const it = await pageFetch("/api/profiles/save", { method: "POST", headers: W,
    body: JSON.stringify({ id: idOf("IT"), capabilities: ["studies.read", "routing.read", "logs.read", "audit.read", "config.read"] }) });
  check(it.ok === true, "IT without services.control");

  /* ---- 8. a wrong password keeps the profile and the field ------------- */
  await cdp.eval("(async () => { try { await fetch('/api/logout', {method:'POST',headers:{'X-Carino':'1'}}); } catch(e){} })()");
  await cdp.goto(BASE + "/");
  await cdp.waitFor("document.querySelectorAll('#authPeople .person').length > 0", 10000, "the picker");
  await pickPerson("Reception");
  await cdp.waitFor("!document.getElementById('authPwWrap').hidden", 5000, "the password field");
  await cdp.eval("document.getElementById('authPassword').value = 'wrong'; document.getElementById('authLogin').click(); 1");
  await cdp.waitFor("!/Checking/.test(document.getElementById('authMsg').textContent) && document.getElementById('authMsg').textContent", 8000, "the refusal");
  await sleep(500);
  const gate = await cdp.eval(`({
    pwShown: !document.getElementById('authPwWrap').hidden,
    chosen: [].slice.call(document.querySelectorAll('#authPeople .person.chosen')).map((b) => b.querySelector('b').textContent.trim()),
    focus: document.activeElement && document.activeElement.id,
  })`);
  check(gate.pwShown && gate.chosen.join() === "Reception" && gate.focus === "authPassword",
        "after a wrong password the profile stays picked and the field stays, focused: " + JSON.stringify(gate));
  await cdp.eval("document.getElementById('authPassword').value = 'front-desk-2026'; document.getElementById('authLogin').click(); 1");
  await cdp.waitFor("document.getElementById('authGate').hidden", 10000, "the right password gets in at once");
  ok("…and the right password gets in without picking again");

  /* ---- 9 + 10. Reception: no log polling, no false "offline" ----------- */
  await sleep(4000);       // two status polls and, before the fix, two or three log polls
  const ni = await cdp.eval("({ text: document.getElementById('netInfo').textContent, offline: document.getElementById('netInfo').classList.contains('offline') })");
  check(!ni.offline && ni.text.indexOf("REVIEWPACS:" + scpPort) >= 0,
        "Reception's navbar shows the receiver, not a red 'offline': " + JSON.stringify(ni));
  await signInAs("Administrator");
  const trail = await pageFetch("/api/audit?limit=1000");
  const logDenials = (trail.records || []).filter((r) => r.action === "denied" && JSON.stringify(r).indexOf("/api/log") >= 0);
  check(logDenials.length === 0, "a profile without logs.read never asks for the log (denied records: " + logDenials.length + ")");

  /* ---- 12. the "list profiles" box reverts after a refused save -------- */
  await cdp.eval("goTo('dlgConfig', 'people'); 1");
  await cdp.waitFor("!document.getElementById('peopleListing').closest('[hidden]')", 5000, "the People pane");
  const errs2 = cdp.errors.length;
  const was = await cdp.eval(`(function () {
    window.__realFetch = window.__realFetch || window.fetch;
    window.fetch = (url, init) => String(url) === '/api/profiles/listing'
      ? Promise.resolve(new Response(JSON.stringify({ ok: false, error: 'disk full' }), { status: 400 }))
      : window.__realFetch(url, init);
    const b = document.getElementById('peopleListing');
    const was = b.checked;
    b.click();
    return was;
  })()`);
  await sleep(500);
  check(await cdp.eval("document.getElementById('peopleListing').checked") === was,
        "a refused 'list profiles' change puts the box back");
  check(cdp.errors.length === errs2, "…without a page exception" + (cdp.errors.length > errs2 ? ": " + cdp.errors[errs2] : ""));
  await cdp.eval("window.fetch = window.__realFetch; 1");

  /* ---- 13. signing in again keeps unsaved config edits ----------------- */
  await cdp.eval(`(function () {
    goTo('dlgConfig', 'settings');
    const i = document.getElementById('idxPath');
    i.value = '/srv/edited-index.db';
    i.dispatchEvent(new Event('input', { bubbles: true }));
    goTo('dlgConfig', 'destinations');
    const n = document.querySelector('#destBody tr .d-name');
    n.value = 'Renamed node';
    n.dispatchEvent(new Event('input', { bubbles: true }));
    return 1;
  })()`);
  // The session ends under the operator (expiry, restart): the next poll gets 401.
  await cdp.eval("fetch('/api/logout', {method:'POST',headers:{'X-Carino':'1'}}).then(() => pollStatus()).then(() => 1)");
  await cdp.waitFor("!document.getElementById('authGate').hidden", 8000, "the gate after the 401");
  await cdp.waitFor("document.querySelectorAll('#authPeople .person').length > 0", 8000, "the picker");
  await pickPerson("Administrator");
  await cdp.waitFor("document.getElementById('authGate').hidden", 10000, "signed in again");
  await sleep(800);
  const kept2 = await cdp.eval("({ idx: document.getElementById('idxPath').value, dest: document.querySelector('#destBody tr .d-name').value })");
  check(kept2.idx === "/srv/edited-index.db" && kept2.dest === "Renamed node",
        "signing in again as the same person keeps the unsaved edits: " + JSON.stringify(kept2));

  // A different person signing in on the same page gets the stored config, not those edits.
  await cdp.eval("fetch('/api/logout', {method:'POST',headers:{'X-Carino':'1'}}).then(() => pollStatus()).then(() => 1)");
  await cdp.waitFor("document.querySelectorAll('#authPeople .person').length > 0", 8000, "the picker again");
  await pickPerson("IT");
  await cdp.waitFor("document.getElementById('authGate').hidden", 10000, "IT signed in");
  await sleep(800);
  check(await cdp.eval("document.getElementById('idxPath').value !== '/srv/edited-index.db'"),
        "…and somebody else signing in does not inherit the previous person's unsaved edits");

  /* ---- 11. Clear buttons follow services.control ----------------------- */
  await cdp.eval("location.hash = '#log/trouble'; 1");
  await sleep(700);
  const clears = await cdp.eval(`({
    probes: !document.getElementById('dlgCaught').hidden,
    caught: !document.getElementById('caughtClear').hidden,
    asks: !document.getElementById('asksClear').hidden,
  })`);
  check(clears.probes && !clears.caught && !clears.asks,
        "IT (config.read, no services.control) reads the probes without the Clear buttons: " + JSON.stringify(clears));

  check(cdp.errors.length === 0,
        "no uncaught page exceptions" + (cdp.errors.length ? ": " + cdp.errors[0] : ""));
}

try {
  await main();
} catch (e) {
  bad("harness: " + (e && e.stack ? e.stack : e));
} finally {
  try { if (cdp) cdp.ws.close(); } catch (e) { /* already gone */ }
  if (chrome) chrome.kill("SIGKILL");
  await stopEngine();
  fs.rmSync(tmp, { recursive: true, force: true });
}
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll review-ui checks passed.");
process.exit(failures ? 1 : 0);
