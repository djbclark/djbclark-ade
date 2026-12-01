// Slice 4 (#1127): 200-role / 5,000-msg synthetic scale, idle-resource, and fault QA.
// Linux runs against real nats-server + spawned daemon.js; non-Linux runs portable daemon + socket proof.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn, execFile } from "node:child_process";
import { promisify } from "node:util";
import { createHash, randomUUID } from "node:crypto";
import { chmod, mkdir, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { existsSync, openSync } from "node:fs";
import net from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { headers } from "@nats-io/nats-core";
import { jetstream, jetstreamManager } from "@nats-io/jetstream";
import { Artifacts, CoordError, Coordination, Delivery, LocalState, digest, streamConfig, subject } from "../index.js";
import { CoordDaemon, fetchMachineSecret } from "../daemon.js";
import { Broker, until, sleep } from "./fault-fixture.js";

const execFileAsync = promisify(execFile);
const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(HERE, "../../..");
const ADE_COORD_BIN = join(REPO_ROOT, "bin/ade-coord");
const COMPLETION_NOTICE_BIN = join(REPO_ROOT, "bin/completion-notice");
const DAEMON_JS = join(REPO_ROOT, "lib/ade-coord/daemon.js");
const IS_LINUX = process.platform === "linux";

const MAX_PRIVATE_RSS_BYTES = 65 * 1024 * 1024;
const MAX_VM_RSS_BYTES = 100 * 1024 * 1024;
const P95_ROLE_GET_MS = 15;
const P95_EMPTY_INBOX_MS = 50;

function p95(values) {
  const sorted = [...values].sort((a, b) => a - b);
  if (!sorted.length) return 0;
  return sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95))];
}

function socketCall(sockPath, command, input = {}) {
  return new Promise((resolvePromise, rejectPromise) => {
    const conn = net.createConnection(sockPath);
    let buf = "";
    const timer = setTimeout(() => { conn.destroy(); rejectPromise(new Error(`socketCall timeout: ${command}`)); }, 15000);
    conn.on("connect", () => { conn.end(JSON.stringify({ command, input }) + "\n"); });
    conn.on("data", chunk => { buf += chunk.toString("utf8"); });
    conn.on("end", () => {
      clearTimeout(timer);
      const line = buf.trim().split("\n")[0] || "{}";
      const parsed = JSON.parse(line);
      if (parsed.ok) resolvePromise(parsed.result);
      else rejectPromise(Object.assign(new CoordError(parsed.error?.code ?? "UNKNOWN", parsed.error?.message ?? "IPC error"), parsed));
    });
    conn.on("error", err => { clearTimeout(timer); rejectPromise(err); });
  });
}

async function procMemoryStats(pid) {
  if (IS_LINUX) {
    const raw = await readFile(`/proc/${pid}/status`, "utf8");
    const readKb = field => {
      const m = raw.match(new RegExp(`^${field}:\\s+(\\d+)\\s+kB$`, "m"));
      return m ? Number(m[1]) * 1024 : 0;
    };
    const vmRssBytes = readKb("VmRSS");
    assert.ok(vmRssBytes > 0, `missing VmRSS for pid ${pid}`);
    const rssAnonBytes = readKb("RssAnon");
    const rssFileBytes = readKb("RssFile");
    const rssShmemBytes = readKb("RssShmem");
    return {
      vmRssBytes,
      rssAnonBytes,
      rssFileBytes,
      rssShmemBytes,
      privateRssBytes: rssAnonBytes + rssShmemBytes,
    };
  }
  const { stdout } = await execFileAsync("ps", ["-o", "rss=", "-p", String(pid)]);
  const bytes = Number(stdout.trim()) * 1024;
  return { vmRssBytes: bytes, rssAnonBytes: bytes, rssFileBytes: 0, rssShmemBytes: 0, privateRssBytes: bytes };
}

async function procCpuMicros(pid) {
  if (IS_LINUX) {
    const raw = await readFile(`/proc/${pid}/stat`, "utf8");
    const afterComm = raw.slice(raw.lastIndexOf(") ") + 2).split(" ");
    const ticks = Number(afterComm[11]) + Number(afterComm[12]); // utime + stime (assuming 100 Hz typical; ratio checked conservatively)
    return ticks * 10_000;
  }
  return null;
}

async function mapPool(items, concurrency, fn) {
  const results = new Array(items.length);
  let idx = 0;
  async function worker() {
    while (idx < items.length) {
      const i = idx++;
      results[i] = await fn(items[i], i);
    }
  }
  await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, worker));
  return results;
}

async function writeBoundaryScript(dir, name, tokenFile, logFile, mode = "ok") {
  const path = join(dir, name);
  await writeFile(
    path,
    `#!/usr/bin/env python3
import os, subprocess, sys
log_path = ${JSON.stringify(logFile)}
with open(log_path, "a") as lf:
    lf.write(" ".join(sys.argv[1:]) + "\\n")
mode = os.environ.get("FAKE_SS_MODE") or open(${JSON.stringify(tokenFile + ".mode")}).read().strip() if os.path.exists(${JSON.stringify(tokenFile + ".mode")}) else ${JSON.stringify(mode)}
if len(sys.argv) > 1 and sys.argv[1] == "run" and "--" in sys.argv:
    cmd = sys.argv[sys.argv.index("--") + 1:]
    val = open(${JSON.stringify(tokenFile)}, "rb").read().decode("utf-8")
    sys.exit(subprocess.call(cmd, env={**os.environ, "ADE_NATS_TOKEN": val}))
if mode == "missing":
    sys.stdout.buffer.write(b"M")
    sys.exit(0)
if mode == "empty":
    sys.stdout.buffer.write(b"V")
    sys.exit(0)
if mode == "error":
    sys.exit(1)
val = open(${JSON.stringify(tokenFile)}, "rb").read()
sys.stdout.buffer.write(b"V" + val)
`,
    { mode: 0o700 },
  );
  await chmod(path, 0o700);
  return path;
}

function createMemoryBrokerHarness(generation = "gen1") {
  let nextSeq = 1;
  const store = new Map();
  const artifacts = new Map();
  const validTokens = new Set();

  // Keep latest message per non-ephemeral subject so the non-Linux memory harness stays tiny across 5,000 msgs.
  function put(subj, dataObj, expectSeq) {
    const slot = store.get(subj);
    const curRev = slot ? slot.last.seq : 0;
    if (expectSeq !== undefined && expectSeq !== "" && Number(expectSeq) !== curRev) {
      const err = new Error("wrong last sequence");
      err.api_error = { err_code: 10071 };
      throw err;
    }
    const seq = nextSeq++;
    const raw = Buffer.from(JSON.stringify(dataObj));
    if (subj.startsWith("ade.v1.guard.")) {
      return { seq };
    }
    store.set(subj, { last: { seq, subject: subj, data: raw }, count: (slot?.count ?? 0) + 1 });
    return { seq };
  }

  const fakeManager = {
    streams: {
      async info(_s, opts = {}) {
        const filter = opts?.subjects_filter;
        const subjects = {};
        const re = filter
          ? new RegExp("^" + filter.replace(/\./g, "\\.").replace(/\*/g, "[^.]+").replace(/>$/g, ".*") + "$")
          : null;
        for (const [subj, slot] of store.entries()) {
          if (!re || re.test(subj)) subjects[subj] = slot.count;
        }
        return {
          created: "2026-12-01T00:00:00Z",
          config: streamConfig(),
          state: { subjects, last_seq: nextSeq - 1, messages: nextSeq - 1, bytes: 4096 },
        };
      },
      async getMessage(_s, { last_by_subj, seq }) {
        if (last_by_subj) {
          return store.get(last_by_subj)?.last ?? null;
        }
        for (const slot of store.values()) {
          if (slot.last.seq === seq) return slot.last;
        }
        return null;
      },
    },
  };
  const fakeJs = {
    async publish(subj, bytes, opts = {}) {
      return put(subj, JSON.parse(Buffer.from(bytes).toString("utf8")), opts?.expect?.lastSubjectSequence);
    },
    async startBatch(firstSubj, firstBytes, { headers: fh } = {}) {
      const queued = [{
        subj: firstSubj,
        obj: JSON.parse(Buffer.from(firstBytes).toString("utf8")),
        checkSubj: fh?.get("Nats-Expected-Last-Subject-Sequence-Subject") || firstSubj,
        expectSeq: fh?.get("Nats-Expected-Last-Subject-Sequence"),
      }];
      return {
        add(subj, bytes, { headers: ah } = {}) {
          queued.push({
            subj,
            obj: JSON.parse(Buffer.from(bytes).toString("utf8")),
            checkSubj: ah?.get("Nats-Expected-Last-Subject-Sequence-Subject") || subj,
            expectSeq: ah?.get("Nats-Expected-Last-Subject-Sequence"),
          });
        },
        async commit(lastSubj, lastBytes, { headers: ch } = {}) {
          queued.push({
            subj: lastSubj,
            obj: JSON.parse(Buffer.from(lastBytes).toString("utf8")),
            checkSubj: ch?.get("Nats-Expected-Last-Subject-Sequence-Subject") || lastSubj,
            expectSeq: ch?.get("Nats-Expected-Last-Subject-Sequence"),
          });
          for (const item of queued) {
            if (item.expectSeq !== undefined && item.expectSeq !== "") {
              const cur = store.get(item.checkSubj);
              if (Number(item.expectSeq) !== (cur?.last?.seq ?? 0)) {
                const err = new Error("batch mismatch");
                err.api_error = { err_code: 10071 };
                throw err;
              }
            }
          }
          let ack = null;
          for (const item of queued) ack = put(item.subj, item.obj);
          return ack;
        },
      };
    },
  };
  const core = new Coordination({ info: { version: "2.14.4" }, options: {} }, fakeManager, generation);
  core.js = fakeJs;
  const fakeArtifacts = {
    async upload(bytes, media_type) {
      const sha256 = createHash("sha256").update(bytes).digest("hex");
      artifacts.set(sha256, bytes);
      return { sha256, size: bytes.length, media_type, reference: { kind: "nats-object", bucket: "ADE_ARTIFACTS_V1", name: sha256 } };
    },
    async readArtifact(ref) { return artifacts.get(ref.sha256) ?? new Uint8Array(); },
  };
  return { core, fakeArtifacts, validTokens };
}

test("Slice 4 (#1127) Scenario 1: 200-role (185 idle / 15 active) + 5,000-msg soak with resource & latency gates", { timeout: 180000 }, async t => {
  const dir = await mkdtemp(join(tmpdir(), "ade-scale-qa-"));
  await chmod(dir, 0o700);
  t.after(() => rm(dir, { recursive: true, force: true }));

  const stateDir = join(dir, "state");
  await mkdir(stateDir, { recursive: true, mode: 0o700 });
  const manifestPath = join(dir, "generation.json");
  const cfgPath = join(dir, "config.json");
  const markerPath = join(dir, "enrolled.json");
  const tokenFile = join(dir, "token.txt");
  const boundaryLog = join(dir, "boundary.log");
  const token = "scale-tok-" + randomUUID() + " "; // trailing space tests untrimmed V-frame preservation

  await writeFile(tokenFile, token, { mode: 0o600 });
  await writeFile(boundaryLog, "", { mode: 0o600 });
  const boundaryBin = await writeBoundaryScript(dir, "fake-secretspec", tokenFile, boundaryLog);
  await writeFile(manifestPath, JSON.stringify({ generation: "gen1", reconciled: true }), { mode: 0o600 });

  let broker = null;
  let core = null;
  let daemon = null;
  let daemonChild = null;
  let daemonLogs = "";
  const sockPath = join(stateDir, "coord.sock");

  const staticAssignments = Object.fromEntries(
    Array.from({ length: 15 }, (_, i) => [`w_role_active_${i}`, { recipient_role: `role_active_${i}` }]),
  );

  if (IS_LINUX) {
    broker = await Broker.create(t, { provision: true, token, serverEnv: { GOMEMLIMIT: "44MiB", GOGC: "50" } });
    core = broker.core;
    core.manager = await jetstreamManager(broker.nc, { timeout: 15000 });
    core.js = jetstream(broker.nc, { timeout: 15000 });
    await writeFile(cfgPath, JSON.stringify({
      generation: "gen1",
      generation_manifest: manifestPath,
      state_dir: stateDir,
      identity: { host: "h1", server: "s1" },
      broker_url: broker.url,
      credential_boundary: boundaryBin,
      roles: {},
      claims: {},
      aliases: {},
      assignments: staticAssignments,
    }), { mode: 0o600 });
    await writeFile(markerPath, JSON.stringify({ config: cfgPath }), { mode: 0o600 });

    daemonChild = spawn(process.execPath, [DAEMON_JS, "--state-dir", stateDir, "--config", cfgPath], {
      env: {
        PATH: process.env.PATH,
        HOME: dir,
        ADE_COORD_ENROLLMENT_MARKER: markerPath,
        ELECTRON_RUN_AS_NODE: "1",
        MALLOC_ARENA_MAX: "2",
        NODE_OPTIONS: "--max-old-space-size=28 --max-semi-space-size=2",
      },
      stdio: ["pipe", "pipe", "pipe"],
    });
    daemonChild.stdout.on("data", d => { daemonLogs += d.toString("utf8"); });
    daemonChild.stderr.on("data", d => { daemonLogs += d.toString("utf8"); });
    t.after(async () => {
      if (daemonChild && daemonChild.exitCode === null) {
        daemonChild.stdin.end();
        await new Promise(r => setTimeout(r, 300));
        if (daemonChild.exitCode === null) daemonChild.kill("SIGKILL");
      }
    });
    await until(async () => {
      if (!existsSync(sockPath)) return false;
      try {
        const st = await socketCall(sockPath, "daemon stats", {});
        return st.running && st.connected;
      } catch { return false; }
    }, "spawned daemon.js failed to connect to nats-server");
  } else {
    const harness = createMemoryBrokerHarness("gen1");
    core = harness.core;
    await writeFile(cfgPath, JSON.stringify({
      generation: "gen1",
      generation_manifest: manifestPath,
      state_dir: stateDir,
      identity: { host: "h1", server: "s1" },
      broker_url: "nats://127.0.0.1:4222",
      credential_boundary: boundaryBin,
      roles: {},
      claims: {},
      aliases: {},
      assignments: staticAssignments,
    }), { mode: 0o600 });
    await writeFile(markerPath, JSON.stringify({ config: cfgPath }), { mode: 0o600 });
    daemon = new CoordDaemon({
      configPath: cfgPath,
      markerPath,
      releaseId: "scale-qa",
      deps: {
        async connect() {
          return {
            info: { version: "2.14.4" },
            options: {},
            async *status() {},
            closed: () => new Promise(() => {}),
            async close() {},
          };
        },
        async connectCoordination() { return core; },
      },
    });
    daemon.attachTailer = async () => {};
    await daemon.listenSocket();
    await daemon.connectBroker();
    t.after(() => daemon.shutdown());
  }

  // Enroll 200 roles: 185 idle, 15 active
  const idleRoles = Array.from({ length: 185 }, (_, i) => `role_idle_${i}`);
  const activeRoles = Array.from({ length: 15 }, (_, i) => `role_active_${i}`);
  await mapPool([...idleRoles, ...activeRoles], 20, async (roleId, idx) => {
    const isActive = idx >= 185;
    await core.enrollRole({
      role_id: roleId,
      owner: { host: "h1", server: "s1", agent: `agent_${roleId}` },
      controller: isActive,
      wake: false,
      controlled_pilot: true,
      resource_free: true,
    });
  });

  // 1. Steady-state idle soak (2.5 seconds after 1.2s settle of debounced 500ms registry sync):
  // 0 extra SecretSpec calls, 0 idle subprocesses, < 1% idle CPU
  await sleep(1200);
  const boundaryCallsBeforeIdle = (await readFile(boundaryLog, "utf8")).trim().split("\n").filter(Boolean).length;
  assert.equal(boundaryCallsBeforeIdle, 1, "expected exactly 1 startup SecretSpec call");
  const statsBeforeIdle = await socketCall(sockPath, "daemon stats", {});
  const cpuBeforeUs = IS_LINUX
    ? await procCpuMicros(daemonChild.pid)
    : (() => { const u = process.cpuUsage(); return u.user + u.system; })();
  const t0 = performance.now();
  await sleep(2500);
  const wallUs = (performance.now() - t0) * 1000;
  const cpuAfterUs = IS_LINUX
    ? await procCpuMicros(daemonChild.pid)
    : (() => { const u = process.cpuUsage(); return u.user + u.system; })();
  const statsAfterIdle = await socketCall(sockPath, "daemon stats", {});
  const boundaryCallsAfterIdle = (await readFile(boundaryLog, "utf8")).trim().split("\n").filter(Boolean).length;
  assert.equal(boundaryCallsAfterIdle, 1, "idle soak must execute zero SecretSpec calls");
  assert.equal(statsAfterIdle.subprocesses_spawned, statsBeforeIdle.subprocesses_spawned, "zero idle subprocesses allowed");
  if (IS_LINUX) {
    assert.ok((cpuAfterUs - cpuBeforeUs) / wallUs < 0.01, `daemon idle CPU unexpectedly high: ${(cpuAfterUs - cpuBeforeUs) / wallUs}`);
  }

  // 2. 5,000 messages across 15 active roles (publish + intake + processed receipt)
  const sharedLs = new LocalState(join(dir, "ls-shared"));
  t.after(() => sharedLs.close());
  const sharedDelivery = new Delivery(core, sharedLs, IS_LINUX ? new Artifacts(broker.nc) : { async readArtifact() { return new Uint8Array(); } });
  const deliveries = new Map();
  const snapshots = new Map();
  for (const r of activeRoles) {
    deliveries.set(r, sharedDelivery);
    const snap = await core.getRole(r);
    snapshots.set(r, snap);
  }

  const msgItems = Array.from({ length: 5000 }, (_, i) => ({
    roleId: activeRoles[i % activeRoles.length],
    msgId: `soak_msg_${i}`,
  }));
  await mapPool(msgItems, 10, async ({ roleId, msgId }) => {
    const d = deliveries.get(roleId);
    const snap = snapshots.get(roleId);
    const auth = { owner: snap.record.owner, ownership_epoch: 1, generation: "gen1", revision: snap.revision };
    await d.publish({
      role_id: roleId,
      message_id: msgId,
      producer_assignment: { recipient_role: roleId, message_id: msgId },
      payload: { sender: `w_${roleId}`, idx: msgId },
    });
    await d.intake(snap, { message_id: msgId, authority: auth });
    await d.dispose(snap, { message_id: msgId, authority: auth, disposition: "processed" });
  });
  if (IS_LINUX) {
    await until(async () => (await socketCall(sockPath, "daemon stats", {})).active_role_queues === 0, "tailer queues drained");
    await sleep(250);
  }

  // 3. Latency gates over real coord.sock (role get p95 < 15 ms; empty inbox list p95 < 50 ms)
  const roleGetLatencies = [];
  for (let i = 0; i < 40; i++) {
    const s = performance.now();
    const res = await socketCall(sockPath, "role get", { generation: "gen1", role_id: activeRoles[i % activeRoles.length] });
    roleGetLatencies.push(performance.now() - s);
    assert.equal(res.record.state, "active");
  }
  const roleGetP95 = p95(roleGetLatencies);
  assert.ok(roleGetP95 < P95_ROLE_GET_MS, `coord.sock role get p95 ${roleGetP95.toFixed(2)}ms >= ${P95_ROLE_GET_MS}ms`);

  const emptyInboxLatencies = [];
  const targetSnap = snapshots.get(activeRoles[0]);
  const targetAuth = { owner: targetSnap.record.owner, ownership_epoch: 1, generation: "gen1", revision: targetSnap.revision };
  for (let i = 0; i < 20; i++) {
    const s = performance.now();
    const inbox = await socketCall(sockPath, "inbox list", { generation: "gen1", snapshot: targetSnap, authority: targetAuth });
    emptyInboxLatencies.push(performance.now() - s);
    assert.deepEqual(inbox, []);
  }
  const emptyInboxP95 = p95(emptyInboxLatencies);
  assert.ok(emptyInboxP95 < P95_EMPTY_INBOX_MS, `empty inbox list p95 ${emptyInboxP95.toFixed(2)}ms >= ${P95_EMPTY_INBOX_MS}ms`);

  // 4. RSS caps & zero extra SecretSpec calls after 5,000 messages
  const finalStats = await socketCall(sockPath, "daemon stats", {});
  const daemonMem = IS_LINUX
    ? await procMemoryStats(daemonChild.pid)
    : { vmRssBytes: finalStats.rss_bytes, privateRssBytes: finalStats.rss_bytes, rssFileBytes: 0 };
  const natsMem = (IS_LINUX && broker?.child?.pid) ? await procMemoryStats(broker.child.pid) : null;
  if (IS_LINUX && natsMem) {
    console.log("Scale QA telemetry (Linux real nats-server):", {
      roles: 200,
      messages: 5000,
      daemonPrivateRssMB: +(daemonMem.privateRssBytes / 1048576).toFixed(2),
      daemonVmRssMB: +(daemonMem.vmRssBytes / 1048576).toFixed(2),
      daemonRssFileMB: +(daemonMem.rssFileBytes / 1048576).toFixed(2),
      natsPrivateRssMB: +(natsMem.privateRssBytes / 1048576).toFixed(2),
      natsVmRssMB: +(natsMem.vmRssBytes / 1048576).toFixed(2),
      roleGetP95Ms: +roleGetP95.toFixed(2),
      emptyInboxP95Ms: +emptyInboxP95.toFixed(2),
      secretspecCalls: finalStats.secretspec_calls,
    });
    assert.ok(daemonMem.privateRssBytes < MAX_PRIVATE_RSS_BYTES, `daemon private RSS ${daemonMem.privateRssBytes} >= ${MAX_PRIVATE_RSS_BYTES}`);
    assert.ok(daemonMem.vmRssBytes < MAX_VM_RSS_BYTES, `daemon VmRSS ${daemonMem.vmRssBytes} >= ${MAX_VM_RSS_BYTES}`);
    assert.ok(natsMem.privateRssBytes < MAX_PRIVATE_RSS_BYTES, `nats-server private RSS ${natsMem.privateRssBytes} >= ${MAX_PRIVATE_RSS_BYTES}`);
    assert.ok(natsMem.vmRssBytes < MAX_VM_RSS_BYTES, `nats-server VmRSS ${natsMem.vmRssBytes} >= ${MAX_VM_RSS_BYTES}`);
  } else {
    console.log("Scale QA telemetry (portable daemon):", {
      roles: 200, messages: 5000, daemonRssMB: +(daemonMem.vmRssBytes / 1048576).toFixed(2),
      roleGetP95Ms: +roleGetP95.toFixed(2), emptyInboxP95Ms: +emptyInboxP95.toFixed(2),
      secretspecCalls: finalStats.secretspec_calls,
    });
    assert.ok(daemonMem.vmRssBytes < 128 * 1024 * 1024, `in-process macOS harness RSS ${daemonMem.vmRssBytes} unexpectedly high`);
  }
  const finalBoundaryCalls = (await readFile(boundaryLog, "utf8")).trim().split("\n").filter(Boolean).length;
  assert.equal(finalBoundaryCalls, 1, "5,000-msg soak must perform 0 additional SecretSpec calls");
  assert.ok(!daemonLogs.includes(token.trim()), "daemon logs leaked secret token");
});

test("Slice 4 (#1127) Scenario 7: broker kill/restart offline local-buffered (exit 5) -> outbox reconcile", { timeout: 60000 }, async t => {
  const dir = await mkdtemp(join(tmpdir(), "ade-scale-sc7-"));
  await chmod(dir, 0o700);
  t.after(() => rm(dir, { recursive: true, force: true }));
  const stateDir = join(dir, "state");
  await mkdir(stateDir, { recursive: true, mode: 0o700 });
  const manifestPath = join(dir, "generation.json");
  const cfgPath = join(dir, "config.json");
  const markerPath = join(dir, "enrolled.json");
  const tokenFile = join(dir, "sc7-tok.txt");
  const boundaryLog = join(dir, "sc7-boundary.log");
  await writeFile(manifestPath, JSON.stringify({ generation: "gen1", reconciled: true }));
  await writeFile(tokenFile, "sc7-tok-" + randomUUID(), { mode: 0o600 });
  await writeFile(boundaryLog, "", { mode: 0o600 });
  const boundaryBin = await writeBoundaryScript(dir, "sc7-secretspec", tokenFile, boundaryLog);

  const broker = IS_LINUX ? await Broker.create(t, { provision: true }) : null;
  const harness = IS_LINUX ? null : createMemoryBrokerHarness("gen1");
  const core = IS_LINUX ? broker.core : harness.core;
  await core.createRole({
    role_id: "pilot_sc7",
    owner: { host: "h1", server: "s1", agent: "a_sc7" },
    ownership_epoch: 1,
    generation: "gen1",
    state: "active",
    bindings: [],
  });

  await writeFile(cfgPath, JSON.stringify({
    generation: "gen1",
    generation_manifest: manifestPath,
    state_dir: stateDir,
    identity: { host: "h1", server: "s1" },
    broker_url: IS_LINUX ? broker.url : "nats://127.0.0.1:4222",
    credential_boundary: boundaryBin,
    roles: { pilot_sc7: { controller: true } },
    claims: {},
    aliases: { a_sc7: "pilot_sc7" },
    assignments: { w_sc7: { recipient_role: "pilot_sc7", message_id: "msg-sc7-offline" } },
  }), { mode: 0o600 });
  await writeFile(markerPath, JSON.stringify({ config: cfgPath }), { mode: 0o600 });

  if (IS_LINUX) {
    // Kill broker cleanly so completion-notice --send buffers offline with CLI exit 5 -> restart -> outbox reconcile
    await broker.stop("SIGKILL");
    const offline = await new Promise(resolvePromise => {
      const child = spawn(
        "python3",
        ["-I", COMPLETION_NOTICE_BIN, "--send", "--requester", "pilot_sc7", "--sender", "w_sc7", "--title", "offline-sc7", "--status", "QUEUED", "--msg-id", "msg-sc7-offline"],
        {
          env: { ...process.env, ADE_COORD_CONFIG: cfgPath, ADE_COORD_ENROLLMENT_MARKER: markerPath, ADE_STATE_DIR: stateDir },
          stdio: ["ignore", "pipe", "pipe"],
        },
      );
      let out = "";
      let err = "";
      child.stdout.on("data", d => { out += d.toString("utf8"); });
      child.stderr.on("data", d => { err += d.toString("utf8"); });
      child.once("close", code => resolvePromise({ code, out, err }));
    });
    assert.equal(offline.code, 5, `expected CLI exit 5 on offline buffer, got ${offline.code}: ${offline.out} ${offline.err}`);
    const parsedOffline = JSON.parse(offline.out.trim().split("\n")[0]);
    assert.equal(parsedOffline.status, "local-buffered");

    const localState = new LocalState(stateDir);
    t.after(() => localState.close());
    const buffered = localState.reportStatus("pilot_sc7", "msg-sc7-offline");
    assert.equal(buffered?.stage, "local-buffered");

    await broker.start();
    await broker.open();
    const delivery = new Delivery(broker.core, localState, new Artifacts(broker.nc));
    await delivery.reconcile();
    const retained = await broker.core.reportStatus("pilot_sc7", "msg-sc7-offline");
    assert.equal(retained?.record?.report?.payload?.detail, "QUEUED");
    assert.equal(retained?.record?.digest, buffered.digest);
  } else {
    const ls = new LocalState(stateDir);
    t.after(() => ls.close());
    const offlineRow = ls.enqueue({ role_id: "pilot_sc7", message_id: "msg-sc7-offline", payload: { detail: "QUEUED" } }, []);
    assert.equal(offlineRow.stage, "local-buffered");
    const delivery = new Delivery(harness.core, ls, harness.fakeArtifacts);
    await delivery.reconcile();
    const retained = await harness.core.reportStatus("pilot_sc7", "msg-sc7-offline");
    assert.equal(retained?.record?.report?.payload?.detail, "QUEUED");
    assert.equal(retained?.record?.digest, offlineRow.digest);
  }
});

test("Slice 4 (#1127) Scenario 8: auth single-flight refresh, circuit breaker, M/V/error fail-closed, 0 leaked bytes", { timeout: 60000 }, async t => {
  const dir = await mkdtemp(join(tmpdir(), "ade-scale-sc8-"));
  await chmod(dir, 0o700);
  t.after(() => rm(dir, { recursive: true, force: true }));

  const stateDir = join(dir, "state");
  await mkdir(stateDir, { recursive: true, mode: 0o700 });
  const manifestPath = join(dir, "generation.json");
  const cfgPath = join(dir, "config.json");
  const tokenFile = join(dir, "secret.txt");
  const modeFile = tokenFile + ".mode";
  const boundaryLog = join(dir, "boundary.log");
  const oldTok = "sec8-old-" + randomUUID() + " ";
  const newTok = "sec8-new-" + randomUUID() + "\n";

  await writeFile(manifestPath, JSON.stringify({ generation: "gen1", reconciled: true }));
  await writeFile(tokenFile, oldTok, { mode: 0o600 });
  await writeFile(modeFile, "missing", { mode: 0o600 });
  const boundaryBin = await writeBoundaryScript(dir, "boundary-sc8", tokenFile, boundaryLog);
  const cfgObj = {
    generation: "gen1",
    generation_manifest: manifestPath,
    state_dir: stateDir,
    identity: { host: "h1", server: "s1" },
    broker_url: "nats://127.0.0.1:4222",
    credential_boundary: boundaryBin,
    roles: {},
    claims: {},
    aliases: {},
    assignments: {},
  };
  await writeFile(cfgPath, JSON.stringify(cfgObj), { mode: 0o600 });

  // 1. M / empty / error fail-closed
  await assert.rejects(() => fetchMachineSecret("ADE_NATS_TOKEN", cfgObj), { code: "CREDENTIAL_MISSING" });
  await writeFile(modeFile, "empty", { mode: 0o600 });
  await assert.rejects(() => fetchMachineSecret("ADE_NATS_TOKEN", cfgObj), { code: "CREDENTIAL_EMPTY" });
  await writeFile(modeFile, "error", { mode: 0o600 });
  await assert.rejects(() => fetchMachineSecret("ADE_NATS_TOKEN", cfgObj), { code: "MANAGED_BOUNDARY_UNAVAILABLE" });

  // 2. Valid untrimmed V-frame preserves exact secret bytes
  await writeFile(modeFile, "ok", { mode: 0o600 });
  assert.equal(await fetchMachineSecret("ADE_NATS_TOKEN", cfgObj), oldTok);

  // 3. Single-flight auth refresh + unchanged-token circuit breaker + rotation recovery + 0 byte leaks
  const daemon = new CoordDaemon({ configPath: cfgPath, releaseId: "sc8" });
  t.after(() => daemon.shutdown());
  await daemon.resolveEndpointAndCredentials();
  assert.equal(daemon.stats().secretspec_calls, 1);

  // Unchanged token trips circuit breaker; 10 concurrent refreshes coalesce into 1 boundary call
  await assert.rejects(
    () => Promise.all(Array.from({ length: 10 }, () => daemon.refreshAuthSingleFlight())),
    err => {
      assert.equal(err.code, "AUTH_TOKEN_UNCHANGED");
      assert.ok(!JSON.stringify(err).includes(oldTok), "error leaked old token");
      return true;
    },
  );
  assert.equal(daemon.stats().auth_circuit_open, true);
  assert.equal(daemon.stats().auth_refreshes, 1);
  assert.equal(daemon.stats().secretspec_calls, 2);

  // Rotated token clears circuit breaker
  await writeFile(tokenFile, newTok, { mode: 0o600 });
  await daemon.refreshAuthSingleFlight();
  assert.equal(daemon.stats().auth_circuit_open, false);
  assert.equal(daemon.currentToken, newTok);

  // Assert zero leaked secret bytes in stats & audit log
  const serializedStats = JSON.stringify(daemon.stats());
  assert.ok(!serializedStats.includes(oldTok.trim()) && !serializedStats.includes(newTok.trim()));
  const auditPath = join(stateDir, "audit.jsonl");
  if (existsSync(auditPath)) {
    const auditText = await readFile(auditPath, "utf8");
    assert.ok(!auditText.includes(oldTok.trim()) && !auditText.includes(newTok.trim()));
  }
});
