"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { makeProjection, MAX_FRAME, MAX_QUESTIONS, FRESH_MS } = require("./projection.cjs");
const { saveDraft, restoreDraft } = require("../drafts.js");
const hex = x => x.repeat(64);

function harness() {
  let t = 200_000;
  const now = () => t;
  const reader = makeProjection([{ host: "mac", epoch: "a" }, { host: "vm", epoch: "b" }], now);
  const question = {
    kind: "question", label: "scope", incarnation: hex("a"), questionId: hex("b"),
    ownerEpoch: 2, revision: 3, contextDigest: hex("c"),
  };
  const packet = (changes = {}) => ({
    version: 1, type: "snapshot", host: "mac", epoch: "a", sequence: 1, observedAt: t,
    questions: [question], status: "working", eta: { minMinutes: 2, maxMinutes: 6 },
    resource: "low_capacity", ...changes,
  });
  const encode = value => Buffer.from(JSON.stringify(value));
  const accept = (changes, host = "mac") => reader.accept(host, encode(packet(changes)));
  return { reader, now, question, packet, encode, accept, advance: d => { t += d; } };
}

test("two backend hosts keep drafts separate while read status changes", () => {
  const { reader, accept, question } = harness();
  const store = new Map();
  const storage = { setItem: store.set.bind(store), getItem: store.get.bind(store) };
  assert.equal(accept(), "snapshot");
  assert.equal(accept({ host: "vm", epoch: "b", eta: null, resource: "depleted" }, "vm"), "snapshot");
  const mac = () => reader.view("mac").questions[0];
  const vm = () => reader.view("vm").questions[0];
  saveDraft(storage, mac(), "mac draft");
  saveDraft(storage, vm(), "vm draft");
  assert.equal(accept({ sequence: 2, eta: { minMinutes: 1, maxMinutes: 9 } }), "snapshot");
  assert.equal(restoreDraft(storage, mac()), "mac draft");
  assert.equal(restoreDraft(storage, vm()), "vm draft");
  assert.equal(reader.view("vm").resource, "depleted");
  assert.equal(accept({ sequence: 3, questions: [{ ...question, revision: 4 }] }), "snapshot");
  assert.equal(restoreDraft(storage, mac()), "");
  assert.equal(restoreDraft(storage, vm()), "vm draft");
  assert.equal(reader.view("mac").questions[0].label, "Scope decision");
});

test("replay, cross-source identity, and old observation cannot supersede current state", () => {
  const { reader, accept, now } = harness();
  assert.equal(accept({ sequence: 4 }), "snapshot");
  assert.equal(accept({ sequence: 3 }), "replay");
  assert.equal(accept({ sequence: 4, resource: "depleted" }), "replay");
  assert.equal(accept({ sequence: 5, observedAt: now() - 1 }), "old_observation");
  assert.equal(accept({ sequence: 5, epoch: "new" }), "identity_mismatch");
  assert.equal(accept({ sequence: 5, host: "vm", epoch: "b" }), "identity_mismatch");
  assert.equal(accept({}, "unknown"), "unknown_host");
  assert.equal(reader.view("mac").resource, "low_capacity");
  assert.equal(accept({ sequence: 9, questions: [] }), "snapshot");
  assert.deepEqual(reader.view("mac").questions, []);
});

test("invalidation and stale age are unknown, not an empty question list", () => {
  const { reader, accept, advance, now, encode } = harness();
  assert.equal(accept(), "snapshot");
  assert.equal(reader.accept("mac", encode({
    version: 1, host: "mac", epoch: "a", type: "invalidate", sequence: 4, observedAt: now(),
  })), "invalidated");
  assert.equal(accept({ sequence: 3 }), "replay");
  assert.equal(reader.view("mac").questions, null);
  assert.equal(accept({ sequence: 5 }), "snapshot");
  advance(FRESH_MS);
  assert.equal(accept({ sequence: 6, observedAt: now() - FRESH_MS }), "invalid");
  assert.deepEqual(reader.view("mac"), {
    host: "mac", freshness: "unknown", questions: null, status: "unknown", eta: null, resource: "unknown",
  });
});

test("trusted checkpoint preserves per-source fences without saving any content", () => {
  const { reader, accept, now, encode, packet } = harness();
  assert.equal(accept({ sequence: 5 }), "snapshot");
  const checkpoint = reader.checkpoint();
  assert.deepEqual(Object.keys(checkpoint[0]), ["host", "epoch", "sequence", "observedAt"]);
  const reopened = makeProjection(checkpoint, now);
  assert.equal(reopened.view("mac").questions, null);
  assert.equal(reopened.accept("mac", encode(packet({ sequence: 5 }))), "replay");
  assert.equal(reopened.accept("mac", encode(packet({ sequence: 6, observedAt: now() - 1 }))), "old_observation");
  assert.equal(reopened.accept("mac", encode(packet({ sequence: 6 }))), "snapshot");
});

test("malformed, oversized, opaque ID and untrusted label cases leak nothing", () => {
  const { reader, accept, question, now } = harness();
  assert.equal(accept(), "snapshot");
  const invalid = [
    { questions: [{ ...question, kind: "tool" }] },
    { questions: [{ ...question, label: "<b>Approve me</b>" }] },
    { questions: [{ ...question, description: "private prose" }] },
    { questions: [{ ...question, questionId: "private-prose" }] },
    { questions: [question, { ...question, revision: 4 }] },
    { questions: Array(MAX_QUESTIONS + 1).fill(question) },
    { eta: { minMinutes: 1, maxMinutes: 1 } }, { observedAt: now() + 1 },
    { version: 2 }, { event: "unrecognized" },
  ];
  for (const change of invalid) assert.equal(accept({ sequence: 2, ...change }), "invalid");
  assert.equal(reader.accept("mac", new Uint8Array(MAX_FRAME + 1)), "invalid");
  assert.equal(reader.accept("mac", Uint8Array.of(0xc3)), "invalid");
  assert.equal(reader.accept("mac", Buffer.from("{")), "invalid");
  assert.equal(reader.view("mac").questions[0].label, "Scope decision");
  assert.equal(reader.checkpoint()[0].sequence, 1);
  const snapshot = reader.view("mac");
  snapshot.questions[0].label = "changed";
  assert.equal(reader.view("mac").questions[0].label, "Scope decision");
});

test("an expired view cannot resurrect on clock regression", () => {
  const { reader, accept, advance } = harness();
  assert.equal(accept(), "snapshot");
  advance(FRESH_MS);
  assert.equal(reader.view("mac").freshness, "unknown");
  advance(-1);
  assert.equal(reader.view("mac").freshness, "unknown");
  assert.equal(accept({ sequence: 2 }), "invalid");
  advance(2);
  assert.equal(accept({ sequence: 2 }), "snapshot");
});

test("the mock reporter preserves the distinction between no questions and unknown", () => {
  const { execFileSync } = require("node:child_process");
  const path = require("node:path");
  const report = JSON.parse(execFileSync(process.execPath, [path.join(__dirname, "mock-report.cjs")]));
  assert.deepEqual(report.current[0].questions, ["Scope decision"]);
  assert.deepEqual(report.current[1].questions, []);
  assert.deepEqual(report.current[0].eta, { minMinutes: 2, maxMinutes: 7 });
  assert.equal(report.current[1].resource, "depleted");
  for (const row of report.expired) {
    assert.equal(row.questions, null);
    assert.equal(row.resource, "unknown");
  }
});
