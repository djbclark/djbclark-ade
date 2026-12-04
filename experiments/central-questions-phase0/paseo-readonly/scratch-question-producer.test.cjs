"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { openScratchProducer, renderScratchQuestions } = require("./scratch-question-producer.cjs");

const base = Object.freeze({
  host: "test-host", daemonId: "mock-daemon", workspaceId: "fixture-workspace", agentId: "fixture-seat",
  owner: "a".repeat(64), ownerEpoch: 1, category: "clarification",
});
const question = (input = "SYNTHETIC CONTENT") => ({
  id: "fixture-question", provider: "mock", kind: "question", name: "MockQuestions",
  input: { questions: [{ question: input }] },
});
const unknown = { coverage: "unknown", pending: null };

function setup(openImmediately = true) {
  let policy = { ...base }, time = 1000;
  const listeners = new Set();
  const current = {
    id: base.agentId, workspaceId: base.workspaceId, provider: "mock",
    session: { id: "fixture-execution" }, pendingPermissions: new Map(),
  };
  const daemon = {
    getServerId: () => base.daemonId,
    agentManager: {
      getAgent: id => id === base.agentId ? { ...current } : null,
      subscribe(fn, options) {
        assert.deepEqual(options, { agentId: base.agentId, replayState: false });
        listeners.add(fn);
        return () => listeners.delete(fn);
      },
    },
  };
  const open = () => openScratchProducer(daemon, base.agentId, () => policy, () => time);
  const read = openImmediately ? open() : null;
  const stream = (event, agentId = base.agentId) => {
    for (const cb of listeners) cb({ type: "agent_stream", agentId, event });
  };
  const request = (q, store = true, agentId = base.agentId) => {
    if (store) current.pendingPermissions.set(q.id, q);
    stream({ type: "permission_requested", provider: "mock", request: q }, agentId);
  };
  const resolve = (q, remove = true) => {
    if (remove) current.pendingPermissions.delete(q.id);
    stream({ type: "permission_resolved", provider: "mock", requestId: q.id });
  };
  return { open, read, current, stream, request, resolve,
    policy: p => { policy = p; }, clock: t => { time = t; }, subscriptions: () => listeners.size };
}

test("scope mismatch, unavailable ACL, or late subscriber do not attach or infer readiness", () => {
  for (const why of ["policy", "scope", "pending"]) {
    const r = setup(false);
    if (why === "policy") r.policy(null);
    if (why === "scope") r.current.workspaceId = "another-workspace";
    if (why === "pending") r.current.pendingPermissions.set("pending", question());
    const view = r.open();
    assert.deepEqual(view.view(), unknown);
    assert.equal(r.subscriptions(), 0);
  }
});

test("manager event from another seat cannot attest an exact local pending object", () => {
  const r = setup(), q = question();
  r.request(q, true, "outside-scope");
  assert.deepEqual(r.read.view(), unknown);
  assert.equal(r.read.evidence().minted, 0);
  r.request(q);
  assert.equal(r.read.view().pending?.length, 1);
});

test("registered callback alone cannot promote a forged event object not in pending map", () => {
  const r = setup(), q = question();
  r.current.pendingPermissions.set(q.id, q);
  r.request(structuredClone(q), false);
  assert.deepEqual(r.read.view(), unknown);
  assert.equal(r.subscriptions(), 0);
});

test("duplicate exact event has one occurrence; same id with changed data fails closed", () => {
  const r = setup(), q = question();
  r.request(q); const [first] = r.read.view().pending;
  r.request(q); assert.deepEqual(r.read.view().pending, [first]);
  r.request(question("changed question, same ID"));
  assert.deepEqual(r.read.view(), unknown);
  assert.equal(r.read.evidence().minted, 1);
});

test("retirement is accepted only after the authoritative pending inventory removes the exact request", () => {
  const r = setup(), q = question();
  r.request(q); r.resolve(q, false);
  assert.deepEqual(r.read.view(), unknown);
  assert.equal(r.read.evidence().retired, 0);

  const v = setup(), qq = question();
  v.request(qq); v.resolve(qq);
  assert.deepEqual(v.read.view().pending, []);
  assert.equal(v.read.evidence().maxRetiredRevision, 2);
  v.request(qq);
  assert.deepEqual(v.read.view(), unknown, "cannot reuse retired native request id");
});

test("missed disappearance never reads as verified empty, even after expiry", () => {
  const r = setup(), q = question();
  r.request(q);
  r.current.pendingPermissions.delete(q.id);
  assert.deepEqual(r.read.view(), unknown);
  r.clock(31_000);
  assert.deepEqual(r.read.view(), unknown);
});

test("replacement session, owner generation, or explicit disconnect independently invalidates", () => {
  for (const why of ["session", "owner", "close"]) {
    const r = setup(); r.request(question());
    assert.equal(r.read.view().pending?.length, 1);
    if (why === "session") r.current.session = { id: r.current.session.id };
    if (why === "owner") r.policy({ ...base, ownerEpoch: base.ownerEpoch + 1 });
    if (why === "close") r.read.close();
    assert.deepEqual(r.read.view(), unknown);
    assert.equal(r.subscriptions(), 0);
  }
});

test("oversized input and accessors are withheld, not copied, evaluated, or logged", () => {
  const r = setup(), q = question("x".repeat(3_000)); r.request(q);
  assert.deepEqual(r.read.view(), unknown);
  const s = setup(), q2 = question(); let called = false;
  Object.defineProperty(q2.input, "hidden", { enumerable: true, get: () => { called = true; return "hidden"; } });
  s.request(q2);
  assert.deepEqual(s.read.view(), unknown);
  assert.equal(called, false);
});

test("operator view never renders untrusted content or marks an unknown source empty", () => {
  assert.match(renderScratchQuestions(unknown), /Questions: unknown/);
  assert.match(renderScratchQuestions({ coverage: "enrolled_mock_seat_only", pending: [{ category: "remote-text", revision: 1 }] }), /Questions: unknown/);
  const r = setup(); r.request(question("never render this raw text"));
  const txt = renderScratchQuestions(r.read.view());
  assert.match(txt, /Enrolled scratch seat: 1 pending/);
  assert.match(txt, /Clarification \(revision 1\)/);
  assert(!txt.includes("never render this raw text"));
});
