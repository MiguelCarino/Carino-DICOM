/* End-to-end: the rows of the Orders and Studies lists keep everything inside the
 * panel, against a REAL engine.
 *   node pacs/web/tests/list-rows-layout.e2e.mjs
 *
 * A row is the patient's name and details on the left and its buttons on the
 * right. An order row can show five buttons, 500 to 700px of them depending on
 * the language. Two rules keyed to the WINDOW's width decided when the row
 * wraps, and each failed where the other began:
 *
 *   621 to 1000px   the button group could not shrink or wrap, so it ran up to
 *                   374px past the panel: at 700px in Spanish, Edit, Cancel and
 *                   Delete were out of sight;
 *   over 1000px     nothing wrapped, and the name was squeezed to nothing
 *                   (0px wide at 1024px in Spanish and Portuguese);
 *   620px and under the 260px meant for the name's WIDTH was read as a height,
 *                   and every row carried a blank gap above its buttons.
 *
 * The row now wraps from its own width. Checked at thirteen widths in all five
 * languages: every button is inside its row, the name keeps 260px or the whole
 * line, no blank gap opens, the list and the page do not scroll sideways, and
 * the row menu of a study opens inside the panel. A series description as long
 * as DICOM allows wraps inside its chip.
 *
 * BREAK=1 puts the old rules back with a <style> tag and should make this FAIL.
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
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "carino-dicom-rows-"));
const cfgPath = path.join(tmp, "config.json");
const [webPort, devPort] = await freePorts(2);
// An eye-photo room, so an OP order shows the fifth button; 64 characters is all LO holds.
const LONG_SERIES = "Synthetic series, described at the full length DICOM allows, 64c";
const CONFIG = {
  scp: { enabled: false, storage_dir: path.join(tmp, "received") },
  scu: { enabled: false, watch_dir: path.join(tmp, "outgoing"), sent_dir: path.join(tmp, "sent"), pending_dir: path.join(tmp, "pending") },
  ris: { store_dir: path.join(tmp, "ris") },
  index: { enabled: false },
  web: { host: "127.0.0.1", port: webPort },
  modalities: [{ name: "Eye photo room", aet: "OP_ROOM1", modality: "OP", enabled: true }],
  logs_dir: path.join(tmp, "logs"),
  setup_completed: "2026-01-01T00:00:00Z",
};
fs.writeFileSync(cfgPath, JSON.stringify(CONFIG, null, 2));
const BASE = "http://127.0.0.1:" + webPort;
const wr = { "Content-Type": "application/json", "X-Carino": "1" };
const WIDTHS = [320, 360, 390, 480, 620, 660, 700, 768, 900, 1000, 1024, 1100, 1280];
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

const post = async (url, body) => (await fetch(BASE + url, { method: "POST", headers: wr, body: JSON.stringify(body) })).json();

/* One stored instance, written where the receiver would have put it: the History list walks the
   folder, so no association is needed. A grey 8x8 square with nobody's name on it. */
function storeSyntheticStudy() {
  const dir = path.join(tmp, "received", "E2E-ROWS", "study", "series");
  return spawnSync(PY, ["-c", `
import os, sys
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
out, desc = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
meta = FileMetaDataset()
meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.7"
meta.MediaStorageSOPInstanceUID = generate_uid()
meta.TransferSyntaxUID = ExplicitVRLittleEndian
ds = FileDataset(None, {}, file_meta=meta, preamble=bytes(128))
ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
ds.PatientName, ds.PatientID, ds.AccessionNumber = "SYNTHETIC^PERSONA", "E2E-ROWS", "E2EROWS1"
ds.StudyInstanceUID, ds.SeriesInstanceUID = generate_uid(), generate_uid()
ds.StudyDate, ds.Modality, ds.StudyDescription, ds.SeriesDescription = "20260101", "OT", "Layout check", desc
ds.Rows = ds.Columns = 8
ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
ds.BitsAllocated = ds.BitsStored = 8
ds.HighBit, ds.PixelRepresentation, ds.PixelData = 7, 0, bytes(64)
ds.save_as(os.path.join(out, "synthetic.dcm"), enforce_file_format=True)
print("stored")
`, dir, LONG_SERIES], { cwd: ROOT });
}

/* What is measured, for the rows of one list. Buttons and chips are what must stay inside; text that
   its own line clips with an ellipsis is the design, so it is not counted. */
const MEASURE = (listId) => `(function () {
  const list = document.getElementById('${listId}'), d = document.documentElement;
  let past = 0, name = Infinity, gap = 0, rows = 0, first = '';
  for (const row of list.querySelectorAll('.hist-row')) {
    rows += 1;
    const r = row.getBoundingClientRect(), cs = getComputedStyle(row);
    const inner = r.width - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight) - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
    const main = row.querySelector('.hist-main').getBoundingClientRect(), acts = row.querySelector('.hist-actions').getBoundingClientRect();
    for (const el of row.querySelectorAll('.hist-actions > button, .hist-actions > details > summary, .hist-chip')) {
      if (el.offsetParent === null) continue;
      const b = el.getBoundingClientRect(), by = Math.max(b.right - r.right, r.left - b.left);
      if (by > past) { past = by; first = (el.textContent || '').trim().slice(0, 24); }
    }
    // The name block has 260px, or the line to itself.
    name = Math.min(name, main.width - Math.min(260, inner));
    // Wrapped under the name, the buttons follow its last line directly. Measured from the text and
    // not from the block: the old blank space was inside the block, which had been made 260px tall.
    const text = Math.max.apply(null, [].filter.call(row.querySelector('.hist-main').children, (c) => c.offsetParent !== null).map((c) => c.getBoundingClientRect().bottom));
    if (acts.top >= text) gap = Math.max(gap, acts.top - text);
  }
  return { rows, past: Math.round(past), first, name: Math.round(name), gap: Math.round(gap),
           list: list.scrollWidth - list.clientWidth, page: d.scrollWidth - d.clientWidth };
})()`;
const setWidth = async (w) => {
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: w, height: 1200, deviceScaleFactor: 1, mobile: false });
  await sleep(120);
};

/* Every width, for the list now showing. Returns what went wrong as text, or '' when nothing did. */
async function sweep(listId, minRows) {
  const misses = [];
  for (const w of WIDTHS) {
    await setWidth(w);
    const m = await cdp.eval(MEASURE(listId));
    const wrong = [];
    if (m.rows < minRows) wrong.push("only " + m.rows + " row(s)");
    if (m.past > 0) wrong.push(JSON.stringify(m.first) + " is " + m.past + "px outside its row");
    if (m.list > 0 || m.page > 0) wrong.push("sideways scroll (list +" + m.list + ", page +" + m.page + ")");
    if (m.name < -1) wrong.push("the name block is " + (-m.name) + "px short");
    if (m.gap > 20) wrong.push("a " + m.gap + "px gap above the buttons");
    if (wrong.length) misses.push(w + "px: " + wrong.join(", "));
  }
  return misses.join("; ");
}
const setLang = async (lang) => {
  await cdp.eval(`window.CarinoLang.set('${lang}')`);
  await cdp.waitFor(`document.documentElement.lang === '${lang}'`, 5000, "the switch to " + lang);
  await sleep(200);
};

async function main() {
  const stored = storeSyntheticStudy();
  check(String(stored.stdout).trim() === "stored", "a synthetic study is in the storage folder: " + JSON.stringify(String(stored.stderr).slice(-200)));
  await startEngine();
  // OP, so the row shows all five buttons: capture, eye photos, edit, cancel, delete.
  const five = await post("/api/ris/orders", { patient_name: "SYNTHETIC^FIVE BUTTONS", patient_id: "E2E-5", accession: "E2EROW5", modality: "OP",
    study_desc: "A description long enough to fill the line of the row and be cut", referring: "Synthetic physician", indication: "Layout check" });
  const four = await post("/api/ris/orders", { patient_name: "SYNTHETIC^FOUR BUTTONS", patient_id: "E2E-4", accession: "E2EROW4", modality: "US" });
  const shut = await post("/api/ris/orders", { patient_name: "SYNTHETIC^CLOSED", patient_id: "E2E-1", accession: "E2EROW1" });
  await post("/api/ris/orders/cancel", { id: shut.order.id });
  check(five.ok !== false && four.ok !== false, "three orders exist, one of them closed");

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
  if (process.env.BREAK) {
    await cdp.eval(`(function () {
      const s = document.createElement('style');
      s.textContent = '.hist-row { flex-wrap: nowrap !important; } .hist-main { flex: 1 1 0% !important; }' +
        '.hist-actions { flex-wrap: nowrap !important; max-width: none !important; margin-left: 0 !important; }' +
        '.hist-series .hist-chip { white-space: nowrap !important; max-width: none !important; }' +
        '@media (max-width: 1000px) { .hist-row { flex-wrap: wrap !important; } .hist-main { flex-basis: 260px !important; } .hist-actions { flex-wrap: wrap !important; } }' +
        '@media (max-width: 620px) { .hist-row { flex-direction: column !important; align-items: stretch !important; } }';
      document.head.appendChild(s);
    })()`);
    console.log("  BREAK: the old row rules are back in — the checks below should fail");
  }

  console.log("\n── Orders, open: a five-button row and a four-button row ──");
  await cdp.eval("document.getElementById('navOrders').click()");
  await cdp.waitFor("!document.getElementById('dlgOrders').hidden && document.querySelectorAll('#ordersList .order-row').length === 2", 10000, "the two open orders");
  const buttons = await cdp.eval("[].map.call(document.querySelectorAll('#ordersList .order-row'), (r) => [].filter.call(r.querySelectorAll('.hist-actions > button'), (b) => b.offsetParent !== null).length)");
  check(buttons.slice().sort().join() === "4,5", "the rows show five and four buttons: " + JSON.stringify(buttons));
  for (const lang of LANGS) {
    await setLang(lang);
    const misses = await sweep("ordersList", 2);
    check(!misses, lang + ": every button inside its row at " + WIDTHS.length + " widths from " + WIDTHS[0] + " to " + WIDTHS[WIDTHS.length - 1] + "px" + (misses ? " — " + misses : ""));
  }

  console.log("\n── Orders, closed ──");
  await setLang("en");
  await setWidth(1280);
  await cdp.eval("document.getElementById('tab_ordClosed').click()");
  await cdp.waitFor("document.querySelectorAll('#ordersList .order-row').length === 1 && document.querySelector('#ordersList .order-row').textContent.indexOf('CLOSED') >= 0", 8000, "the closed order");
  for (const lang of ["en", "ru"]) {
    await setLang(lang);
    const misses = await sweep("ordersList", 1);
    check(!misses, lang + ": the closed row fits too" + (misses ? " — " + misses : ""));
  }

  console.log("\n── Studies → History: the same row, a different set of buttons ──");
  await setLang("en");
  await setWidth(1280);
  await cdp.eval(`document.querySelector('.navbtn[data-panel="dlgStudies"]').click()`);
  await cdp.waitFor("!document.getElementById('dlgStudies').hidden && document.querySelector('#histList .hist-row .hist-chip')", 15000, "the stored study and its series chip");
  const chip = await cdp.eval("document.querySelector('#histList .hist-row .hist-chip').textContent");
  check(chip === LONG_SERIES + " (1)", "its series chip carries the whole description and the count: " + JSON.stringify(chip));
  for (const lang of LANGS) {
    await setLang(lang);
    const misses = await sweep("histList", 1);
    check(!misses, lang + ": the study row fits at " + WIDTHS.length + " widths" + (misses ? " — " + misses : ""));
  }
  await setLang("en");
  for (const w of [360, 700, 1280]) {
    await setWidth(w);
    await cdp.eval("(function () { const d = document.querySelector('#histList .hist-row .row-menu'); d.open = true; })()");
    const pop = await cdp.eval(`(function () {
      const p = document.querySelector('#histList .hist-row .row-menu[open] .row-menu-pop').getBoundingClientRect(), panel = document.getElementById('dlgStudies').getBoundingClientRect();
      return { left: Math.round(p.left - panel.left), right: Math.round(panel.right - p.right) };
    })()`);
    check(pop.left >= 0 && pop.right >= 0, "at " + w + "px the row menu opens inside the panel: " + JSON.stringify(pop));
    await cdp.eval("document.querySelector('#histList .hist-row .row-menu').open = false");
  }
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
console.log(failures ? "\n" + failures + " FAILURE(S)" : "\nAll list-row layout checks passed.");
process.exit(failures ? 1 : 0);
