"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { createProducerOverview, MAX_FRAME, MAX_RECORDS } = require("./producer-contract.cjs");
const hex = c => c.repeat(64);
const pack = e => Buffer.from(JSON.stringify(e));

function fixture() {
  let clock = 100_000;
  const a = {}, b = {};
  const p1 = { source: a, host: "mac", producer: hex("a"), producerSession: hex("b"),
    owner: hex("c"), ownerEpoch: 2, categories: ["clarification", "scope"] };
  const p2 = { ...p1, source: b, host: "vm", producer: hex("d"), owner: hex("e") };
  const now = () => clock;
  const build = (pins = [p1, p2], restored = null) => createProducerOverview(pins, { now, restored });
  const env = (fields = {}) => ({ host: p1.host, producer: p1.producer,
    producerSession: p1.producerSession, owner: p1.owner, ownerEpoch: p1.ownerEpoch,
    version: 1, occurrence: hex("f"), revision: 1, createdAt: 99_000, expiresAt: 105_000,
    contentDigest: hex("0"), category: "scope", state: "pending", ...fields });
  const model = build();
  return { model, build, env, a, b, p1, p2, advance: delta => { clock += delta; },
    send: (fields, source = a) => model.observe(source, pack(env(fields))) };
}

test("only policy-registered transport may assert the exact approved producer and category", () => {
  const f = fixture();
  assert.equal(f.send({}, {}), "untrusted_source");
  assert.equal(f.send({ producer: f.p2.producer }), "binding_mismatch");
  assert.equal(f.send({ category: "priority" }), "binding_mismatch");
  assert.equal(f.send({ metadata: { producer: f.p1.producer }, title: "do not retain this" }), "invalid");
  assert.equal(f.model.observe(f.a, new Uint8Array(MAX_FRAME + 1)), "invalid");
  assert.equal(f.send({}), "recorded");
  assert.deepEqual(f.model.overview().pending, [{
    host: "mac", occurrence: hex("f"), revision: 1, category: "scope", expiresAt: 105_000,
  }]);
});

test("replay, duplicate and conflicting revisions are separate and never rewrite a newer observation", () => {
  const f = fixture();
  assert.equal(f.send({ revision: 2 }), "unknown_occurrence");
  assert.equal(f.send({}), "recorded");
  assert.equal(f.send({}), "duplicate");
  assert.equal(f.send({ contentDigest: hex("1") }), "conflict");
  assert.equal(f.send({ revision: 3 }), "revision_gap");
  assert.equal(f.send({ revision: 2, expiresAt: 105_001 }), "changed_occurrence");
  assert.equal(f.send({ revision: 2, contentDigest: hex("1") }), "recorded");
  assert.equal(f.send({}), "replay");
  assert.equal(f.model.overview().pending[0].revision, 2);
  assert.equal(f.send({ revision: 3, state: "retired" }), "recorded");
  assert.equal(f.send({ revision: 4 }), "closed_occurrence");
  assert.deepEqual(f.model.overview().pending, []);
});

test("reattach with authenticated new transport and an exact trusted checkpoint", () => {
  const f = fixture();
  assert.equal(f.send({}), "recorded");
  const checkpoint = f.model.checkpoint();
  assert.doesNotMatch(JSON.stringify(checkpoint), /source|title|input|metadata/);
  const newSource = {};
  const restored = f.build([{ ...f.p1, source: newSource }], JSON.parse(JSON.stringify(checkpoint)));
  assert.equal(restored.observe(f.a, pack(f.env())), "untrusted_source");
  assert.equal(restored.observe(newSource, pack(f.env())), "duplicate");
  assert.equal(restored.observe(newSource, pack(f.env({ revision: 2 }))), "recorded");
  restored.disconnect(newSource);
  assert.deepEqual(restored.overview(), { freshness: "unknown", pending: null });
});

test("stale session and owner epoch cannot bind or revive an occurrence after policy rotates", () => {
  const f = fixture();
  assert.equal(f.send({ producerSession: hex("2") }), "binding_mismatch");
  assert.equal(f.send({ ownerEpoch: 1 }), "binding_mismatch");
  assert.equal(f.send({}), "recorded");
  const cp = f.model.checkpoint();
  const moved = f.build([{ ...f.p1, producerSession: hex("2"), ownerEpoch: 3 }], cp);
  assert.deepEqual(moved.overview().pending, []);
  assert.equal(moved.observe(f.a, pack(f.env())), "binding_mismatch");
  assert.equal(moved.observe(f.a, pack(f.env({ producerSession: hex("2"), ownerEpoch: 3, revision: 2 }))), "changed_occurrence");
  assert.equal(moved.observe(f.a, pack(f.env({ producerSession: hex("2"), ownerEpoch: 3, occurrence: hex("3") }))), "recorded");
});

test("pending records on one backend never wait for another and unknown is not resolution", () => {
  const f = fixture();
  assert.equal(f.send({}), "recorded");
  assert.equal(f.send({ host: "vm", producer: f.p2.producer, owner: f.p2.owner }, f.b), "recorded");
  assert.equal(f.model.overview().freshness, "partial");
  assert.deepEqual(f.model.overview().pending.map(r => r.host), ["mac", "vm"]);
  f.model.disconnect(f.a);
  assert.deepEqual(f.model.overview().pending.map(r => r.host), ["vm"]);
  f.advance(5000);
  assert.deepEqual(f.model.overview().pending, []);
  f.advance(-1);
  assert.deepEqual(f.model.overview(), { freshness: "unknown", pending: null });
});

test("a full bounded checkpoint keeps expired fences and doesn't silently evict", () => {
  const f = fixture();
  const occurrence = n => n.toString(16).padStart(64, "0");
  for (let i = 0; i < MAX_RECORDS; i++) assert.equal(f.send({ occurrence: occurrence(i) }), "recorded");
  assert.equal(f.send({ occurrence: occurrence(MAX_RECORDS) }), "capacity");
  f.advance(5000);
  assert.deepEqual(f.model.overview().pending, []);
  assert.equal(f.send({ occurrence: occurrence(0), revision: 2, createdAt: 104_000, expiresAt: 110_000 }), "closed_occurrence");
  const cp = f.model.checkpoint();
  assert.equal(cp.records.length, MAX_RECORDS);
  assert.throws(() => f.build([f.p1], { ...cp, records: [cp.records[0], cp.records[0]] }));
});
