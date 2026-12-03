// ade-pin-workspaces.mjs: the node half of bin/ade-pin-workspaces. Runs inside Paseo's bundled
// Electron node (ELECTRON_RUN_AS_NODE=1) and talks to the daemon through the bundled CLI's own
// client, the same way bin/paseo-set-model.mjs does.
//
//   pin [--check | --dry-run] [--unpin]     pin every non-worker window (LEAD, OTHER, and any window not a WORKER box),
//                     so leads and operator-started agents sort to the top of the sidebar.
//                     --check prints what would be pinned and pins nothing.
//
// Legacy fallback for builds without `paseo workspace pin`. The bundled client's
// setWorkspacePinned sends the same RPC as the Paseo sidebar and the new CLI.
//
// Registry boxes and daemon archive/background flags govern pinning.
import { pathToFileURL } from "node:url";
import { closeSync, constants as fsConstants, fstatSync, lstatSync, openSync, readdirSync, readSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";

const DIST = process.env.PASEO_SET_MODEL_CLI_DIST;
if (!DIST) { console.error("error: PASEO_SET_MODEL_CLI_DIST is not set"); process.exit(1); }
const load = (rel) => import(pathToFileURL(path.join(DIST, rel)).href);

const [cmd, ...rest] = process.argv.slice(2);
if (cmd !== "pin" || rest.some((x) => !["--check", "--dry-run", "--unpin"].includes(x))) {
  console.error("usage: ade-pin-workspaces.mjs pin [--check | --dry-run] [--unpin]");
  process.exit(2);
}
const check = rest.includes("--check") || rest.includes("--dry-run");
const desired = !rest.includes("--unpin");
const action = desired ? "pin" : "unpin";
const completed = `${action}ned`;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const WKS_RE = /^wks_[A-Za-z0-9]+$/;
const REPO_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const BOX_OF = Object.freeze({ LEAD: "LEAD", WORKER: "WORKER", OTHER: "OTHER", MAIN: "LEAD", WORKERS: "WORKER", USER: "OTHER" });
const MAX_REGISTRY_BYTES = 1_048_576;
const UTF8_DECODER = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const fullMatch = (re, s) => typeof s === "string" && !/[\r\n]/.test(s) && re.test(s);

function readRegularUtf8(filePath, anchorReal) {
  if (realpathSync(path.dirname(filePath)) !== anchorReal) {
    throw new Error("registry path escapes state dir");
  }
  const flags = fsConstants.O_RDONLY | (fsConstants.O_NOFOLLOW || 0) | (fsConstants.O_NONBLOCK || 0);
  const fd = openSync(filePath, flags);
  try {
    const st = fstatSync(fd);
    if (!st.isFile()) throw new Error("not a regular file");
    if (st.size > MAX_REGISTRY_BYTES) throw new Error("registry file too large");
    const chunks = [];
    let total = 0;
    const buf = Buffer.allocUnsafe(65536);
    for (;;) {
      const n = readSync(fd, buf, 0, Math.min(buf.length, MAX_REGISTRY_BYTES - total + 1), null);
      if (n === 0) break;
      total += n;
      if (total > MAX_REGISTRY_BYTES) throw new Error("registry file too large");
      chunks.push(Buffer.from(buf.subarray(0, n)));
    }
    return UTF8_DECODER.decode(Buffer.concat(chunks, total));
  } finally {
    closeSync(fd);
  }
}

function parseRegistryBoxes(text) {
  const data = JSON.parse(text);
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("root not object");
  if (!Array.isArray(data.windows) || !data.windows.every((w) => fullMatch(WKS_RE, w))) {
    throw new Error("bad windows list");
  }
  const idSet = new Set(data.windows);
  const parsed = new Map([...idSet].map((wid) => [wid, null]));
  if (!Object.prototype.hasOwnProperty.call(data, "entries")) {
    return parsed;
  }
  if (!data.entries || typeof data.entries !== "object" || Array.isArray(data.entries)) {
    throw new Error("bad entries map");
  }
  for (const [wid, raw] of Object.entries(data.entries)) {
    if (!fullMatch(WKS_RE, wid) || !idSet.has(wid)) throw new Error(`orphan entry ${wid}`);
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error(`bad entry ${wid}`);
    if (Object.prototype.hasOwnProperty.call(raw, "windowId") && raw.windowId !== wid) {
      throw new Error(`mismatched windowId ${wid}`);
    }
    if (Object.prototype.hasOwnProperty.call(raw, "repo")) {
      if (typeof raw.repo !== "string" || /[\r\n]/.test(raw.repo) || !fullMatch(REPO_RE, raw.repo.trim())) {
        throw new Error(`bad repo ${wid}`);
      }
    }
    if (Object.prototype.hasOwnProperty.call(raw, "lead")) {
      if (typeof raw.lead !== "string" || /[\r\n]/.test(raw.lead) || !fullMatch(UUID_RE, raw.lead.trim())) {
        throw new Error(`bad lead ${wid}`);
      }
    }
    for (const k of ["cwd", "work"]) {
      if (Object.prototype.hasOwnProperty.call(raw, k)) {
        if (typeof raw[k] !== "string" || !raw[k].trim()) throw new Error(`bad ${k} ${wid}`);
      }
    }
    if (Object.prototype.hasOwnProperty.call(raw, "box")) {
      if (typeof raw.box !== "string" || /[\r\n]/.test(raw.box)) throw new Error(`bad box ${wid}`);
      const box = raw.box.trim().toUpperCase();
      if (!Object.hasOwn(BOX_OF, box)) throw new Error(`unknown box ${wid}`);
      parsed.set(wid, BOX_OF[box]);
    }
  }
  return parsed;
}

function loadRegisteredBoxes() {
  const dir = process.env.ADE_WORKER_RUN_STATE || path.join(homedir(), ".local", "state", "ade", "worker-run");
  const out = new Map();
  let anchorReal;
  let files = [];
  try {
    anchorReal = realpathSync(dir);
    files = readdirSync(anchorReal)
      .filter((f) => f.endsWith(".windows.json") && fullMatch(UUID_RE, f.slice(0, -".windows.json".length)))
      .sort();
  } catch {
    return out;
  }
  for (const f of files) {
    try {
      const parsed = parseRegistryBoxes(readRegularUtf8(path.join(anchorReal, f), anchorReal));
      for (const [wid, box] of parsed.entries()) {
        if (!out.has(wid)) out.set(wid, box);
      }
    } catch {
      // skip unreadable or malformed registry files (aligned with Python all_registered_windows)
    }
  }
  return out;
}

const WORKER_TITLE_PREFIXES = ["WORKER ", "WORKERS ", "workers ", "RETIRED "];
const WORKER_TITLE_EXACT = new Set(["WORKER", "WORKERS", "RETIRED"]);
const WATCHER_ROLES = new Set(["watch-all", "watcher", "load-watch", "load_watch", "load-watcher", "controller", "operator"]);
const MAX_AGENT_RECORD_BYTES = 262_144;

function isWorkerAgentRecord(rec) {
  const labels = rec && typeof rec.labels === "object" && rec.labels && !Array.isArray(rec.labels) ? rec.labels : {};
  if (typeof labels["ade.box"] === "string") {
    const upper = labels["ade.box"].trim().toUpperCase();
    if (upper === "LEAD") return false;
    if (upper === "WORKER") return true;
  }
  if (labels["ade.placement"] === "main") return false;
  if (typeof labels["ade.role"] === "string" && WATCHER_ROLES.has(labels["ade.role"].trim().toLowerCase())) return false;
  if (labels["ade.lead"] || labels["paseo.parent-agent-id"] || rec.parentAgentId) return true;
  if (labels["baton-writer"] || labels["herald.role"]) return true;
  return false;
}

function loadWorkspaceAgentClasses() {
  const paseoHome = process.env.PASEO_HOME || path.join(homedir(), ".paseo");
  const agentsDir = path.join(paseoHome, "agents");
  const byWsLive = new Map();
  const byWsAll = new Map();
  let projects = [];
  let agentsReal;
  try {
    if (lstatSync(agentsDir).isSymbolicLink()) return new Map();
    agentsReal = realpathSync(agentsDir);
    projects = readdirSync(agentsReal).sort();
  } catch {
    return new Map();
  }
  for (const proj of projects) {
    const projDir = path.join(agentsReal, proj);
    let projReal;
    let files = [];
    try {
      if (lstatSync(projDir).isSymbolicLink()) continue;
      projReal = realpathSync(projDir);
      if (path.dirname(projReal) !== agentsReal) continue;
      files = readdirSync(projReal).filter((f) => f.endsWith(".json")).sort();
    } catch {
      continue;
    }
    for (const f of files) {
      try {
        const text = readRegularUtf8(path.join(projReal, f), projReal);
        if (Buffer.byteLength(text, "utf8") > MAX_AGENT_RECORD_BYTES) continue;
        const rec = JSON.parse(text);
        if (!rec || typeof rec !== "object" || Array.isArray(rec)) continue;
        const wid = rec.workspaceId;
        if (typeof wid !== "string" || !wid) continue;
        const worker = isWorkerAgentRecord(rec);
        if (!byWsAll.has(wid)) byWsAll.set(wid, []);
        byWsAll.get(wid).push(worker);
        if (!rec.archivedAt) {
          if (!byWsLive.has(wid)) byWsLive.set(wid, []);
          byWsLive.get(wid).push(worker);
        }
      } catch {
        // skip unreadable or malformed agent records
      }
    }
  }
  const out = new Map();
  for (const [wid, allFlags] of byWsAll.entries()) {
    const flags = byWsLive.get(wid) || allFlags;
    out.set(wid, flags.length > 0 && flags.every(Boolean) ? "WORKER" : "NON_WORKER");
  }
  return out;
}

const effectiveName = (w) => typeof w.title === "string" ? w.title : typeof w.name === "string" ? w.name : "";
function isExcluded(w, boxes, agentClasses) {
  const wid = w.id || w.workspaceId;
  if (typeof wid === "string" && boxes.has(wid)) {
    const box = boxes.get(wid);
    if (box === "LEAD" || box === "OTHER") return false;
    return true;
  }
  if (typeof wid === "string" && agentClasses?.has(wid)) {
    return agentClasses.get(wid) === "WORKER";
  }
  const name = effectiveName(w).trim();
  return WORKER_TITLE_EXACT.has(name) || WORKER_TITLE_PREFIXES.some((prefix) => name.startsWith(prefix));
}

let client;
let code = 1;

async function work() {
  const { connectToDaemon } = await load("utils/client.js");
  const { selectDaemonTarget } = await load("utils/daemon-target.js");
  client = await connectToDaemon({ target: selectDaemonTarget({}) });
  if (typeof client.setWorkspacePinned !== "function") {
    console.error("error: the daemon client exposes no setWorkspacePinned; pinning is not available in this Paseo build");
    return 1;
  }
  const boxes = loadRegisteredBoxes();
  const agentClasses = loadWorkspaceAgentClasses();
  const ws = await client.fetchWorkspaces({});
  const entries = Array.isArray(ws?.entries) ? ws.entries : [];
  const targets = entries.filter((w) =>
    !w.background && !w.archivingAt && !w.archivedAt && !isExcluded(w, boxes, agentClasses));
  const todo = targets.filter((w) => Boolean(w.pinnedAt) !== desired);
  if (check) {
    for (const w of targets) {
      console.log(`${Boolean(w.pinnedAt) === desired ? `already-${completed}` : `would-${action}`} ${w.id}  ${effectiveName(w).slice(0, 50)}`);
    }
    console.log(`${todo.length}/${targets.length} window(s) to ${action}`);
    return 0;
  }
  let changed = 0;
  for (const w of todo) {
    try {
      await client.setWorkspacePinned(w.id, desired);
      console.log(`${completed} ${w.id}  ${effectiveName(w).slice(0, 50)}`);
      changed += 1;
    } catch (e) {
      console.error(`${action} failed ${w.id}: ${e?.message ?? e}`);
    }
  }
  console.log(`${completed} ${changed}/${todo.length} window(s)`);
  return changed === todo.length ? 0 : 1;
}

try {
  code = await work();
} catch (e) {
  console.error(`error: ${e?.message ?? e}`);
  code = 1;
} finally {
  if (client) await client.close().catch(() => {});
}
await new Promise((resolve) => process.stdout.write("", resolve));
await new Promise((resolve) => process.stderr.write("", resolve));
process.exit(code);
