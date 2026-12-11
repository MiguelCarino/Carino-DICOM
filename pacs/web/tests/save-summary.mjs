/* What a Settings Save says when it is stored but does not all apply.
 *   node pacs/web/tests/save-summary.mjs [copy-of-pacs/web]
 *
 * POST /api/config stores the document before it applies it, so a Save whose
 * apply step fails part-way (a worklist serving outage orders that cannot bind
 * its new port, a re-point that throws) is answered 200 with `failed` and a
 * `warning`. That answer is the only signal the operator gets for a service
 * nothing else on the dashboard draws, and the dashboard used to read only
 * stopped/started/restarted from it and flash a green "Saved.".
 *
 * Like alert-state.mjs this runs the real saveConfig() and savedSummary() cut
 * out of js/*.js, not a paraphrase, with fakes for everything around them. */

import fs from "fs";
import path from "path";
import vm from "vm";
import { fileURLToPath } from "url";

const WEB = process.argv[2]
  ? path.resolve(process.argv[2])
  : path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const APP_SRC = [...fs.readFileSync(path.join(WEB, "index.html"), "utf8")
  .matchAll(/<script src="(js\/[^"]+)"><\/script>/g)]
  .map((m) => fs.readFileSync(path.join(WEB, m[1]), "utf8")).join("");

let failures = 0;
const check = (cond, m) => {
  if (cond) console.log("  ok    " + m);
  else { failures += 1; console.log("  FAIL  " + m); }
};

// A brace counter that knows what a string and a comment are: the labels in
// these functions are full of "{services}".
function blockAfter(src, from) {
  const open = src.indexOf("{", from);
  if (open < 0) return -1;
  let depth = 0, i = open, quote = null, line = false, block = false;
  while (i < src.length) {
    const c = src[i], d = src[i + 1];
    if (line) { if (c === "\n") line = false; i += 1; continue; }
    if (block) { if (c === "*" && d === "/") { block = false; i += 2; continue; } i += 1; continue; }
    if (quote) { if (c === "\\") { i += 2; continue; } if (c === quote) quote = null; i += 1; continue; }
    if (c === "/" && d === "/") { line = true; i += 2; continue; }
    if (c === "/" && d === "*") { block = true; i += 2; continue; }
    if (c === '"' || c === "'" || c === "`") { quote = c; i += 1; continue; }
    if (c === "{") depth += 1;
    else if (c === "}") { depth -= 1; if (depth === 0) return i + 1; }
    i += 1;
  }
  return -1;
}
function region(label, anchor) {
  const hits = [...APP_SRC.matchAll(new RegExp(anchor.source, "gm"))];
  if (hits.length !== 1) { check(false, `${label}: ${hits.length} matches for ${anchor}`); return ""; }
  const end = blockAfter(APP_SRC, hits[0].index);
  if (end < 0) { check(false, `${label}: unterminated block`); return ""; }
  return APP_SRC.slice(hits[0].index, end) + ";";
}

const SRC = [
  region("ENGINE_SERVICE_LABEL", /^const ENGINE_SERVICE_LABEL = /),
  region("savedSummary", /^function savedSummary\(/),
  region("saveConfig", /^async function saveConfig\(/),
].join("\n");
if (failures) process.exit(1);

function run(answer) {
  const notes = [];
  const ctx = {
    T: (s) => "«" + s + "»",
    TF: (s, vals) => ("«" + s + "»").replace(/\{(\w+)\}/g, (m, k) => (vals && vals[k] != null ? vals[k] : m)),
    clearFieldProblems() {}, configProblem: () => null, collectConfig: () => ({}),
    configReadOnly: false, configEtag: "", settingsDirty: true,
    api: async (_url, opts) => { opts.onResponse({ headers: { get: () => "\"e2\"" } }); return answer; },
    refreshEtagAfterOwnWrite: async () => {}, showStale() {}, pollStatus() {},
    flashNote: (msg, ok, opts) => notes.push({ msg, ok, warn: !!(opts && opts.warn) }),
    showFieldProblem() {}, problemForField() {},
  };
  vm.createContext(ctx);
  vm.runInContext(SRC + "\nthis.__save = saveConfig;", ctx);
  return ctx.__save().then((saved) => ({ saved, notes, dirty: ctx.settingsDirty }));
}

// A plain Save is still a green "Saved.".
let r = await run({ ok: true, restarted: [], started: [], stopped: [], failed: [] });
check(r.saved && r.notes.length === 1 && r.notes[0].ok === true && r.notes[0].msg === "«Saved.»",
  "a Save that applied says a green Saved.");

// Stored, then applying stopped part-way: the server's except branch.
r = await run({
  ok: true, restarted: [], started: [], stopped: [],
  failed: [{ service: "configuration", error: "[Errno 98] Address already in use" }],
  warning: "saved, but applying it did not finish: [Errno 98] Address already in use",
});
const n = r.notes[0] || {};
check(n.ok === false, "a Save stored but not applied is not a green note");
check(n.warn === true, "…and it is announced as a warning");
check(/Saved, but not everything applied/.test(n.msg || ""), "…saying it was saved but not applied");
check(/Address already in use/.test(n.msg || ""), "…naming what failed");
check(/«Applying the settings»/.test(n.msg || ""), "…through a translated label");
check(r.saved === true && r.dirty === false, "…and the stored Save still counts as saved");

// A listener that did not come back on an otherwise applied Save.
r = await run({
  ok: true, restarted: ["receiver"], started: [], stopped: [],
  failed: [{ service: "receiver", error: "port 11112 in use" }],
});
const m = r.notes[0] || {};
check(m.ok === false && /«Receiver»: port 11112 in use/.test(m.msg || ""),
  "a listener that did not come back is named in red");
check(/«\{services\} restarted»|«Receiver» restarted|restarted/.test(m.msg || ""),
  "…next to what the Save did change");

// A warning with no `failed` list still reaches the operator.
r = await run({ ok: true, restarted: [], started: [], stopped: [], warning: "it broke" });
check((r.notes[0] || {}).ok === false && /it broke/.test((r.notes[0] || {}).msg || ""),
  "a bare warning is shown, not swallowed");

if (failures) { console.log(`\n${failures} failing`); process.exit(1); }
console.log("\nall ok");
