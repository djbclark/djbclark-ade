"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { makeSourceObservation } = require("./source-binding.cjs");
const { MAX_FRAME, MAX_QUESTIONS } = require("./projection.cjs");
const hash = s => createHash("sha256").update(s).digest("hex");
const encode = m => Buffer.from(JSON.stringify(m));

function fixture() {
  let now = 100_000;
  const source = {};
  const seam = makeSourceObservation({
    source, serverIdDigest: hash("daemon-1"), agentIdDigest: hash("agent-1"),
    epoch: "timeline-1", requestId: "read-1", issuedAt: now,
  }, () => now);
  const hello = (changes = {}) => ({ type: "status", payload: {
    status: "server_info", serverId: "daemon-1", version: "0.18.2",
    hostname: "discarded hostname", sourceId: "discarded registration source", ...changes,
  } });
  const question = { id: "native-permission-1", kind: "question", provider: "claude", name: "stub",
    title: "private title", input: { text: "private input" },
    metadata: { producerId: "unproven", revision: 2, ownerEpoch: 3, contextDigest: "unproven" } };
  const agent = { id: "agent-1", status: "running", pendingPermissions: [question],
    title: "discarded title", usageScopeKey: "not-resource-proof", lastUsage: { remaining: 0 } };
  const reply = (changes = {}) => ({ type: "fetch_agent_timeline_response", payload: {
    requestId: "read-1", agentId: "agent-1", epoch: "timeline-1", agent, direction: "tail",
    projection: "canonical", reset: false, staleCursor: false, gap: false, error: null,
    window: { minSeq: 0, maxSeq: 0, nextSeq: 1 }, startCursor: null, endCursor: null,
    hasOlder: false, hasNewer: false, entries: [], ...changes,
  } });
  return { seam, source, hello, reply, question, agent, advance: delta => { now += delta; },
    receive: (msg, from = source) => seam.receive(from, encode(msg)) };
}

test("requires same transport, daemon digest, read ticket, agent and epoch", () => {
  const f = fixture();
  assert.equal(f.receive(f.reply()), "not_bound");
  assert.equal(f.receive(f.hello(), {}), "foreign_source");
  assert.equal(f.receive(f.hello()), "server_bound");
  assert.equal(f.receive(f.reply(), {}), "foreign_source");
  assert.equal(f.receive(f.reply({ requestId: f.question.id })), "unrelated");
  assert.deepEqual(f.receive(f.reply()), {
    status: "working", questionHint: "unbound", questions: null, eta: null, resource: "unknown",
  });
  assert.equal(f.receive(f.reply()), "closed");
});

test("a wrong daemon or repeated greeting closes the ticket", () => {
  const f = fixture();
  assert.equal(f.receive(f.hello({ serverId: "daemon-2", sourceId: "daemon-1" })), "identity_mismatch");
  assert.equal(f.receive(f.hello()), "closed");
  const g = fixture();
  assert.equal(g.receive(g.hello()), "server_bound");
  assert.equal(g.receive(g.hello()), "connection_changed");
  assert.equal(g.receive(g.reply()), "closed");
});

test("epoch, agent and discontinuity mismatches never learn new pins", () => {
  for (const [changes, outcome] of [
    [{ epoch: "other" }, "continuity_unknown"], [{ gap: true }, "continuity_unknown"],
    [{ staleCursor: true }, "continuity_unknown"], [{ reset: true }, "continuity_unknown"],
    [{ error: "discarded reason" }, "continuity_unknown"],
    [{ agentId: "agent-2" }, "agent_mismatch"], [{ agent: null }, "agent_mismatch"],
  ]) {
    const f = fixture();
    f.receive(f.hello());
    assert.equal(f.receive(f.reply(changes)), outcome);
    assert.equal(f.receive(f.reply()), "closed");
  }
});

test("replacement, restore, error, and disconnect close an observation", () => {
  for (const type of ["agent.timeline.replacement", "agent.timeline.subscription_restored", "agent.timeline.error"]) {
    const f = fixture();
    f.receive(f.hello());
    const event = agentId => ({ type, payload: { agentId, epoch: "timeline-2" } });
    assert.equal(f.receive(event("other-agent")), "unrelated");
    assert.equal(f.receive(event("agent-1")), "continuity_unknown");
    assert.equal(f.receive(f.reply()), "closed");
  }
  const g = fixture();
  g.receive(g.hello());
  g.seam.dispose();
  assert.equal(g.receive(g.reply()), "closed");
});

test("never emits a draft binding or raw data, and usage is not a resource alert", () => {
  const f = fixture();
  f.receive(f.hello());
  const out = f.receive(f.reply());
  assert.deepEqual(Object.keys(out), ["status", "questionHint", "questions", "eta", "resource"]);
  assert.equal(out.questionHint, "unbound");
  assert.equal(out.questions, null);
  assert.equal(out.resource, "unknown");
  assert.doesNotMatch(JSON.stringify(out), /private|daemon|agent-1|permission-1|unproven/);
  for (const permissions of [[], [{ ...f.question, kind: "tool" }]]) {
    const g = fixture();
    g.receive(g.hello());
    const nobody = g.receive(g.reply({ agent: { ...g.agent, status: "idle", pendingPermissions: permissions } }));
    assert.equal(nobody.status, "idle");
    assert.equal(nobody.questionHint, "none_observed");
    assert.equal(nobody.questions, null);
  }
});

test("invalid bytes, unknown or duplicate permissions, and an expired ticket fail closed", () => {
  const f = fixture();
  assert.equal(f.seam.receive(f.source, new Uint8Array(MAX_FRAME + 1)), "invalid_frame");
  assert.equal(f.receive(f.hello()), "closed");
  for (const pendingPermissions of [null, [f.question, f.question], Array(MAX_QUESTIONS + 1).fill(f.question)]) {
    const g = fixture();
    g.receive(g.hello());
    assert.equal(g.receive(g.reply({ agent: { ...g.agent, pendingPermissions } })), "permissions_unknown");
  }
  for (const delta of [-1, 10_001]) {
    const g = fixture();
    g.advance(5);
    g.receive(g.hello());
    g.advance(delta);
    assert.equal(g.receive(g.reply()), "expired");
  }
});
