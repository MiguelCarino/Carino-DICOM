/* End-to-end: Settings → People → Turn on profiles on a proxied dashboard.
 *   node pacs/web/tests/people-seed.e2e.mjs
 *
 * Behind the reverse proxy in deploy/ (web.behind_proxy on) the engine counts as
 * reachable from the network, so it refuses to seed the presets with an open
 * Administrator and asks for {"admin_password": ...}. The button used to post {}
 * and show that API message, so profiles could not be turned on from the
 * dashboard. It must instead show a password field, refuse a short password,
 * and seed with a locked Administrator once a good one is typed.
 *
 * Needs a Python with the engine's requirements (set PYTHON=, default python3)
 * and a chromium binary (set CHROME=). Harness copied from worklist-asks.e2e.mjs. */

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

/* The smallest CDP client that can drive a page (as in worklist-asks.e2e.mjs). */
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
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-seed-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort] = await freePorts(2);
const TOKEN = "people-seed-e2e-token-0123456789";
const PASSWORD = "seed-e2e-Passw0rd";
const CONFIG = {
  scp: { enabled: false, storage_dir: path.join(tmp, "received") },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing"),
         sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  ris: { store_dir: path.join(tmp, "ris") },
  index: { enabled: false },
  web: { host: "127.0.0.1", port: webPort, behind_proxy: true, auth_token: TOKEN },
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));
const BASE = "http://127.0.0.1:" + webPort;

let engine = null, chrome = null, cdp = null;

async function startEngine() {
  engine = spawn(PY, ["-m", "pacs", "-c", cfgPath, "serve"], { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"] });
  engine.stdout.on("data", () => {});
  engine.stderr.on("data", (d) => { if (process.env.VERBOSE) process.stderr.write(d); });
  for (let i = 0; i < 150; i += 1) {
    try { if ((await fetch(BASE + "/api/auth")).ok) return; } catch (e) { /* not up yet */ }
    await sleep(200);
  }
  throw new Error("engine did not come up on " + BASE);
}

const SHOWN = (id) => `(function () { const e = document.getElementById(${JSON.stringify(id)});
  return !!(e && !e.hidden && e.getClientRects().length); })()`;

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

  await cdp.goto(BASE + "/#settings/people");
  await cdp.waitFor("document.getElementById('authGate') && !document.getElementById('authGate').hidden", 10000, "the token prompt");
  await cdp.eval(`(() => { document.getElementById('authToken').value = ${JSON.stringify(TOKEN)};
                           document.getElementById('authLogin').click(); })()`);
  await cdp.waitFor("document.getElementById('authGate').hidden", 10000, "the prompt to close");
  await cdp.eval("goTo('dlgConfig', 'people')");
  await cdp.waitFor(SHOWN("peopleSeed"), 10000, "the Turn on profiles button");
  // Confirming is the operator's part; the dialog would block the page.
  await cdp.eval("window.confirm = () => true");
  check(!(await cdp.eval(SHOWN("peopleSeedPwWrap"))), "no password field before the engine asks for one");

  await cdp.eval("document.getElementById('peopleSeed').click()");
  await cdp.waitFor(SHOWN("peopleSeedPwWrap"), 10000, "the password field after the refusal");
  ok("a proxied dashboard asks for the Administrator's password");
  check(await cdp.eval("document.activeElement === document.getElementById('peopleSeedPw')"), "the field has the focus");
  check(await cdp.eval("document.getElementById('peopleSeedPw').type") === "password", "it is a password field");
  check(!(await cdp.eval(SHOWN("peopleOn"))), "profiles are still off");

  await cdp.eval("document.getElementById('peopleSeedPw').value = 'short'; document.getElementById('peopleSeed').click()");
  await sleep(1200);
  check(!(await cdp.eval(SHOWN("peopleOn"))), "a short password is refused, profiles stay off");
  check(await cdp.eval(SHOWN("peopleSeedPwWrap")), "and the field stays");

  await cdp.eval(`document.getElementById('peopleSeedPw').value = ${JSON.stringify(PASSWORD)}; document.getElementById('peopleSeed').click()`);
  await cdp.waitFor(SHOWN("peopleOn"), 10000, "profiles to turn on");
  ok("a good password turns profiles on");
  check(await cdp.eval("document.getElementById('peopleSeedPw').value") === "", "the field is cleared afterwards");
  const admin = await cdp.eval("(peopleState.profiles || []).filter((p) => p.admin).map((p) => ({ locked: p.locked, enabled: p.enabled }))");
  check(admin.length === 1 && admin[0].locked && admin[0].enabled,
        "the Administrator is created with a password: " + JSON.stringify(admin));
  const login = await fetch(BASE + "/api/login", { method: "POST",
    headers: { "Content-Type": "application/json", "X-Carino": "1" },
    body: JSON.stringify({ profile: (await cdp.eval("(peopleState.profiles || []).filter((p) => p.admin)[0].id")), password: PASSWORD }) });
  check(login.ok, "the Administrator signs in with that password (" + login.status + ")");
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
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll Turn on profiles checks passed.");
process.exit(failures ? 1 : 0);
