"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const { execFileSync } = require("node:child_process");
const { test } = require("node:test");
const { acceptNative, overview, probe, render, scanId, TTL_MS, readBounded } = require("./live-host-status.cjs");
const { saveDraft, restoreDraft } = require("../drafts.js");

const seed = "a".repeat(64), otherSeed = "b".repeat(64);
const now = 1760000000000, scan = scanId(seed);
const collect = key => () => ({ release: "0.19.1", identity: "synthetic-paseo-" + key });
const packet = (slot, key, t = now, s = seed) => probe(slot, s, collect(key), () => t);
const bytes = v => Buffer.from(JSON.stringify(v));
const view = (a, b) => overview({ "host-a": a && bytes(a), "host-b": b && bytes(b) }, scan, now);

test("accepts only the verified default home and loopback-bound same-ID local CLI status", () => {
  const home = "/example/.paseo", storedId = "synthetic-id";
  const native = { home, listen: "127.0.0.1:6767", localDaemon: "running", connectedDaemon: "reachable", daemonVersion: "0.19.1", serverId: storedId, secret: "private ignored" };
  assert.deepEqual(acceptNative(native, { home, storedId }), { release: "0.19.1", identity: storedId });
  for (const delta of [
    { home: "/a/different/home" }, { listen: "0.0.0.0:6767" }, { listen: "127.0.0.1:65536" },
    { localDaemon: "not_ready" }, { connectedDaemon: "not_probed" }, { serverId: "untrusted-id" },
    { daemonVersion: "0.19.1 terminal control" },
  ]) assert.equal(acceptNative({ ...native, ...delta }, { home, storedId }), null);
});

test("two independently sourced hosts both appear without claiming empty questions", () => {
  const a = view(packet("host-a", "A"), packet("host-b", "B"));
  for (const row of a) {
    assert.equal(row.connection, "reachable");
    assert.equal(row.release, "0.19.1");
    for (const key of ["agents", "questions", "eta", "resource"]) assert.equal(row[key], "unknown");
  }
  assert.match(render(a, "live sample"), /Unknown does not mean none/);
});

test("same claimed daemon identity suppresses both readiness rows", () => {
  const a = view(packet("host-a", "clone"), packet("host-b", "clone"));
  assert.deepEqual(a.map(x => x.connection), ["identity conflict", "identity conflict"]);
  assert(a.every(x => x.release === null && x.questions === "unknown"));
});

test("missing, swapped, stale, future, and wrong-scan observations cannot refresh the other slot", () => {
  const first = packet("host-a", "A");
  for (const b of [null, first, packet("host-b", "B", now - TTL_MS),
    packet("host-b", "B", now + 2_001), packet("host-b", "B", now, otherSeed)]) {
    assert.deepEqual(view(first, b).map(x => x.connection), ["reachable", "unknown"]);
  }
  assert.deepEqual(view(packet("host-b", "B"), packet("host-a", "A")).map(x => x.connection),
    ["unknown", "unknown"]);
});

test("native failure becomes unknown without reflecting an error containing sensitive strings", () => {
  const unknown = probe("host-b", seed, () => { throw Error("PRIVATE-ERROR"); }, () => now);
  assert.equal(unknown.state, "unknown");
  assert(!JSON.stringify(unknown).includes("PRIVATE-ERROR"));
  assert.deepEqual(view(packet("host-a", "A"), unknown).map(x => x.connection), ["reachable", "unknown"]);
});

test("unknown fields, bytes beyond the cap, bad UTF-8 and malformed packets do not surface remote data", () => {
  const first = packet("host-a", "A"), second = packet("host-b", "B");
  for (const b of [bytes({ ...second, notes: "SECRET" }), Buffer.alloc(4097), Buffer.from([255]),
    bytes({ ...second, release: "0.19.1\nSECRET" }), Buffer.from("not json")]) {
    const a = overview({ "host-a": bytes(first), "host-b": b }, scan, now);
    assert.equal(a[1].connection, "unknown");
    assert(!render(a, "live sample").includes("SECRET"));
  }
});

test("correlation data is seed scoped and never rendered or exported by overview", () => {
  const a = packet("host-a", "A"), b = packet("host-b", "B");
  assert.notEqual(a.identityTag, packet("host-a", "A", now, otherSeed).identityTag);
  const safe = JSON.stringify(view(a,b)) + render(view(a,b), "live sample");
  for (const x of [a.identityTag, b.identityTag, a.scan, "synthetic-paseo-A", "identityTag", "observedAt"])
    assert(!safe.includes(x));
});

test("adding a host, losing it, or suppressing duplicates leaves existing answer drafts alone", () => {
  const store = new Map();
  const storage = { setItem: (k, v) => store.set(k, v), getItem: k => store.get(k) ?? null };
  const a = { host: "host-a", incarnation: "a", questionId: "q", ownerEpoch: 1, revision: 0, contextDigest: "d" };
  const b = { ...a, host: "host-b" };
  saveDraft(storage, a, "local-only one"); saveDraft(storage, b, "local-only two");
  for (const second of [packet("host-b", "B"), null, packet("host-b", "A")]) {
    const rendered = render(view(packet("host-a", "A"), second), "live sample");
    assert(!rendered.includes("local-only"));
    assert.equal(restoreDraft(storage, a), "local-only one");
    assert.equal(restoreDraft(storage, b), "local-only two");
  }
});

test("bounded file reader accepts a regular file and rejects a symlink and oversized file", () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "ade-console-host-test-"));
  try {
    const p = path.join(d, "p"), s = path.join(d, "s");
    fs.writeFileSync(p, "1234"); fs.symlinkSync(p, s);
    assert.equal(readBounded(p, 4).toString(), "1234");
    assert.throws(() => readBounded(p, 3)); assert.throws(() => readBounded(s, 8));
  } finally { fs.rmSync(d, { recursive: true, force: true }); }
});

test("fixture CLI is explicitly marked and callable without local daemon or extra tools", () => {
  const output = execFileSync(process.execPath, [path.join(__dirname, "live-host-status.cjs"), "fixture"], { encoding: "utf8" });
  assert.match(output, /\(fixture\)/);
  assert.match(output, /host-a: reachable/);
  assert.match(output, /host-b: unknown/);
});
