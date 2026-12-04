"use strict";

// Read-only Phase 0 host status. The collector receives trusted local CLI output.
// A report or a correlation tag is not authentication or approval authority.
const { createHash, createHmac } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { homedir } = require("node:os");
const { join } = require("node:path");
const fs = require("node:fs");

const SLOTS = Object.freeze(["host-a", "host-b"]);
const TTL_MS = 60_000;
const SKEW_MS = 2_000;
const MAX_RECORD = 4_096;
const MAX_NATIVE = 8_192;
const APP_CLI = "/Applications/Paseo.app/Contents/Resources/bin/paseo";
const EXACT = ["version", "slot", "scan", "observedAt", "state", "release", "identityTag"];
const releasePattern = /^\d{1,4}\.\d{1,4}\.\d{1,4}$/;
const idPattern = /^[A-Za-z0-9_-]{8,96}$/;
const hex64 = v => typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
const finiteTime = v => Number.isSafeInteger(v) && v >= 0;
const record = v => v && typeof v === "object" && !Array.isArray(v);
const scanId = seed => createHash("sha256").update("ade-status-scan-v1\0").update(Buffer.from(seed, "hex")).digest("hex");
const identityTag = (seed, id) => createHmac("sha256", Buffer.from(seed, "hex")).update("paseo-status-id-v1\0" + id).digest("hex");

function readBounded(path, limit) {
  const fd = fs.openSync(path, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
  try {
    const f = fs.fstatSync(fd);
    if (!f.isFile() || f.size > limit) throw Error("file bound");
    const buf = Buffer.alloc(limit + 1);
    let count = 0, n;
    while (count < buf.length && (n = fs.readSync(fd, buf, count, buf.length - count, null)) > 0) count += n;
    if (count > limit) throw Error("file bound");
    return buf.subarray(0, count);
  } finally { fs.closeSync(fd); }
}

function decode(bytes, limit) {
  if (!(bytes instanceof Uint8Array) || bytes.byteLength > limit) throw Error("input bound");
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
}

function acceptNative(d, { home, storedId }) {
  const loopback = typeof d?.listen === "string" && /^127\.0\.0\.1:[1-9]\d{0,4}$/.test(d.listen)
    && Number(d.listen.split(":")[1]) <= 65535;
  if (!record(d) || !loopback || d.home !== home || d.localDaemon !== "running"
      || d.connectedDaemon !== "reachable" || typeof d.daemonVersion !== "string"
      || !releasePattern.test(d.daemonVersion) || typeof storedId !== "string" || !idPattern.test(storedId) || d.serverId !== storedId) {
    return null;
  }
  return { release: d.daemonVersion, identity: storedId };
}

function nativeProbe(expectedHost) {
  const env = Object.fromEntries(["HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "TMPDIR"]
    .filter(k => typeof process.env[k] === "string").map(k => [k, process.env[k]]));
  const run = (bin, args) => execFileSync(bin, args, {
    env, timeout: 8_000, maxBuffer: MAX_NATIVE, stdio: ["ignore", "pipe", "pipe"],
  });
  if (run("/usr/sbin/scutil", ["--get", "LocalHostName"]).toString("utf8").trim() !== expectedHost) return null;
  const home = join(homedir(), ".paseo");
  const options = { home, storedId: readBounded(join(home, "server-id"), 128).toString("utf8").trim() };
  const rawStatus = run(APP_CLI, ["daemon", "status", "--home", home, "--json"]);
  return acceptNative(decode(rawStatus, MAX_NATIVE), options);
}

function probe(slot, seed, collect = () => null, now = Date.now) {
  if (!SLOTS.includes(slot) || !hex64(seed)) throw Error("local pin");
  let observed = null;
  try { observed = collect(slot); } catch { /* no CLI error text is rendered */ }
  const observedAt = now();
  if (!finiteTime(observedAt)) throw Error("invalid clock");
  const ready = observed && typeof observed.release === "string" && releasePattern.test(observed.release)
    && typeof observed.identity === "string" && idPattern.test(observed.identity);
  return {
    version: 1, slot, scan: scanId(seed), observedAt,
    state: ready ? "ready" : "unknown",
    release: ready ? observed.release : null,
    identityTag: ready ? identityTag(seed, observed.identity) : null,
  };
}

function acceptReport(v, slot, scan, now) {
  if (!record(v) || Object.keys(v).length !== EXACT.length || !EXACT.every(k => Object.hasOwn(v, k))
      || v.version !== 1 || v.slot !== slot || v.scan !== scan || !finiteTime(v.observedAt)
      || v.observedAt - now > SKEW_MS || now - v.observedAt >= TTL_MS || v.state !== "ready"
      || typeof v.release !== "string" || !releasePattern.test(v.release) || !hex64(v.identityTag)) {
    return null;
  }
  return v;
}

function overview(bytesByTrustedSlot, scan, now) {
  if (!hex64(scan) || !finiteTime(now)) throw Error("controller options");
  const accepted = SLOTS.map(slot => {
    try { return acceptReport(decode(bytesByTrustedSlot[slot], MAX_RECORD), slot, scan, now); }
    catch { return null; }
  });
  const duplicate = accepted[0] !== null && accepted[1] !== null
    && accepted[0].identityTag === accepted[1].identityTag;
  return SLOTS.map((host, i) => ({
    host,
    connection: duplicate ? "identity conflict" : accepted[i] ? "reachable" : "unknown",
    release: !duplicate && accepted[i] ? accepted[i].release : null,
    agents: "unknown", questions: "unknown", eta: "unknown", resource: "unknown",
  }));
}

function render(rows, label) {
  if (!["fixture", "live sample"].includes(label)) throw Error("render mode");
  return [
    "ADE questions · Paseo host status (" + label + ")",
    ...rows.map(r => r.host + ": " + r.connection + (r.release ? " · Paseo " + r.release : "")),
    "Questions, agent activity, ETAs and resource pressure: unknown",
    "No trusted question feed is connected. Unknown does not mean none.",
    "Read-only. No local answer drafts were read or changed.",
  ].join("\n");
}

const toBytes = value => Buffer.from(JSON.stringify(value));
function main(args) {
  if (args.length === 4 && args[0] === "probe" && /^[A-Za-z0-9][A-Za-z0-9-]{0,62}$/.test(args[2])) {
    process.stdout.write(JSON.stringify(probe(args[1], args[3], () => nativeProbe(args[2]))) + "\n");
  } else if (args.length === 1 && args[0] === "fixture") {
    const seed = "1".repeat(64), now = Date.now();
    const a = probe("host-a", seed, () => ({ release: "0.19.1", identity: "fixture-daemon-a" }), () => now);
    process.stdout.write(render(overview({ "host-a": toBytes(a) }, scanId(seed), now), "fixture") + "\n");
  } else if (args.length === 4 && args[0] === "report" && hex64(args[1])) {
    const bytes = Object.fromEntries(SLOTS.map((slot, i) => {
      try { return [slot, args[i + 2] === "-" ? null : readBounded(args[i + 2], MAX_RECORD)]; }
      catch { return [slot, null]; }
    }));
    process.stdout.write(render(overview(bytes, scanId(args[1]), Date.now()), "live sample") + "\n");
  } else {
    throw Error("expected: fixture | probe <host-a|host-b> <expected-local-name> <scan-seed> | report <scan-seed> <host-a.json|-> <host-b.json|->");
  }
}

if (require.main === module) {
  try { main(process.argv.slice(2)); }
  catch { process.stderr.write("Invalid overview command or local pin.\n"); process.exitCode = 2; }
}
module.exports = { acceptNative, overview, probe, render, scanId, TTL_MS, readBounded };
