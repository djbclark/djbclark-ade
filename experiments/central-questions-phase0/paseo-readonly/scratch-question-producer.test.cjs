"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { openScratchProducer, openScratchConsole } = require("./scratch-question-producer.cjs");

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
  const listeners = new Set(), authListeners = new Set();
  const viewer = {}, viewer2 = {}, outsider = {};
  let inventory = "matching", grant = true;
  const authority = {
    authorize(v, scope) { return grant && (v === viewer || v === viewer2) && scope.agentId === base.agentId; },
    subscribe(f) { authListeners.add(f); return () => authListeners.delete(f); },
  };
  const changes = () => { for (const listener of [...authListeners]) listener(); };
  const current = {
    id: base.agentId, workspaceId: base.workspaceId, provider: "mock",
    session: { id: "fixture-execution", getPendingPermissions() {
      if (inventory === "failed") throw Error("synthetic inventory failure");
      if (inventory === "mismatched") return [];
      return [...current.pendingPermissions.values()];
    } }, pendingPermissions: new Map(),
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
  const open = () => openScratchProducer(daemon, base.agentId, () => policy, () => time, { authority });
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
  return { open, read, current, stream, request, resolve, viewer, viewer2, outsider, changes,
    policy: p => { policy = p; changes(); }, grant: value => { grant = value; changes(); },
    inventory: value => { inventory = value; }, clock: t => { time = t; }, subscriptions: () => listeners.size };
}

test("scope mismatch, unavailable ACL, or late subscriber do not attach or infer readiness", () => {
  for (const why of ["policy", "scope", "pending"]) {
    const r = setup(false);
    if (why === "policy") r.policy(null);
    if (why === "scope") r.current.workspaceId = "another-workspace";
    if (why === "pending") r.current.pendingPermissions.set("pending", question());
    const view = r.open();
    assert.deepEqual(view.view(r.viewer), unknown);
    assert.equal(r.subscriptions(), 0);
  }
});

test("manager event from another seat cannot attest an exact local pending object", () => {
  const r = setup(), q = question();
  r.request(q, true, "outside-scope");
  assert.deepEqual(r.read.view(r.viewer), unknown);
  assert.equal(r.read.evidence(r.viewer).minted, 0);
  r.request(q);
  assert.equal(r.read.view(r.viewer).pending?.length, 1);
});

test("registered callback alone cannot promote a forged event object not in pending map", () => {
  const r = setup(), q = question();
  r.current.pendingPermissions.set(q.id, q);
  r.request(structuredClone(q), false);
  assert.deepEqual(r.read.view(r.viewer), unknown);
  assert.equal(r.subscriptions(), 0);
});

test("duplicate exact event has one occurrence; same id with changed data fails closed", () => {
  const r = setup(), q = question();
  r.request(q); const [first] = r.read.view(r.viewer).pending;
  r.request(q); assert.deepEqual(r.read.view(r.viewer).pending, [first]);
  r.request(question("changed question, same ID"));
  assert.deepEqual(r.read.view(r.viewer), unknown);
  assert.equal(r.read.evidence(r.viewer).minted, 1);
});

test("retirement is accepted only after the authoritative pending inventory removes the exact request", () => {
  const r = setup(), q = question();
  r.request(q); r.resolve(q, false);
  assert.deepEqual(r.read.view(r.viewer), unknown);
  assert.equal(r.read.evidence(r.viewer).retired, 0);

  const v = setup(), qq = question();
  v.request(qq); v.resolve(qq);
  assert.deepEqual(v.read.view(v.viewer).pending, []);
  assert.equal(v.read.evidence(v.viewer).maxRetiredRevision, 2);
  v.request(qq);
  assert.deepEqual(v.read.view(v.viewer), unknown, "cannot reuse retired native request id");
});

test("missed disappearance never reads as verified empty, even after expiry", () => {
  const r = setup(), q = question();
  r.request(q);
  r.current.pendingPermissions.delete(q.id);
  assert.deepEqual(r.read.view(r.viewer), unknown);
  r.clock(31_000);
  assert.deepEqual(r.read.view(r.viewer), unknown);
});

test("replacement session, owner generation, or explicit disconnect independently invalidates", () => {
  for (const why of ["session", "owner", "close"]) {
    const r = setup(); r.request(question());
    assert.equal(r.read.view(r.viewer).pending?.length, 1);
    if (why === "session") r.current.session = { id: r.current.session.id };
    if (why === "owner") r.policy({ ...base, ownerEpoch: base.ownerEpoch + 1 });
    if (why === "close") r.read.close();
    assert.deepEqual(r.read.view(r.viewer), unknown);
    assert.equal(r.subscriptions(), 0);
  }
});

test("oversized input and accessors are withheld, not copied, evaluated, or logged", () => {
  const r = setup(), q = question("x".repeat(3_000)); r.request(q);
  assert.deepEqual(r.read.view(r.viewer), unknown);
  const s = setup(), q2 = question(); let called = false;
  Object.defineProperty(q2.input, "hidden", { enumerable: true, get: () => { called = true; return "hidden"; } });
  s.request(q2);
  assert.deepEqual(s.read.view(s.viewer), unknown);
  assert.equal(called, false);
});

test("no authority allows startup, unrelated, ungranted or interrupted inventory to claim known empty", () => {
  const r = setup(), q = question();
  assert.deepEqual(r.read.view(r.viewer), unknown, "manager's default empty map is not enough");
  r.request(q);
  assert.equal(r.read.view(r.viewer).pending?.length, 1);
  assert.deepEqual(r.read.view(r.outsider), unknown, "producer enrollment does not authorize the viewer");
  assert.equal(r.read.evidence(r.outsider), null, "unverified viewer cannot read diagnostics counts either");
  r.inventory("mismatched");
  assert.deepEqual(r.read.view(r.viewer), unknown, "native and manager inventories must agree");
  r.inventory("matching");
  r.resolve(q);
  assert.deepEqual(r.read.view(r.viewer).pending, [], "scope only: verified empty after witnessed lifecycle");
  r.inventory("failed");
  assert.deepEqual(r.read.view(r.viewer), unknown, "refusing inventory isn't empty");
  r.inventory("matching");
  r.grant(false);
  assert.deepEqual(r.read.view(r.viewer), unknown, "even empty/count metadata needs a viewer grant");
});

test("console uses leased presentation and owner/viewer changes clear the paint without access", () => {
  const r = setup();
  const paints = [];
  const verified = openScratchConsole(r.read, r.viewer, { paint: txt => paints.push(txt), schedule: () => 1, cancelTimer() {} });
  const denied = openScratchConsole(r.read, r.outsider, { schedule: () => 1, cancelTimer() {} });
  assert.equal(verified.refresh(), null, "unwitnessed startup");
  r.request(question("never render this raw text"));
  assert.equal(denied.refresh(), null);
  const lease = verified.refresh();
  assert(lease);
  assert.equal(lease.version, 1);
  assert.equal(typeof verified.rows(lease)[0].handle, "object");
  assert.match(paints.at(-1), /Enrolled scratch seat: 1 pending/);
  assert.match(verified.text(lease), /Clarification \(revision 1\)/);
  assert(!verified.text(lease).includes("never render this raw text"));
  r.grant(false);
  assert.match(paints.at(-1), /Questions: unknown/);
  assert.equal(verified.rows(lease), null);
  verified.close();
  denied.close();
});

test("two independently authorized viewers cannot cross-read drafts in a shared local store", () => {
  const r = setup(), drafts = new Map();
  const flags = {
    storage: { setItem: (k, v) => drafts.set(k, v), getItem: k => drafts.get(k) ?? null },
    schedule: () => 1, cancelTimer() {},
  };
  const a = openScratchConsole(r.read, r.viewer, flags), b = openScratchConsole(r.read, r.viewer2, flags);
  r.request(question());
  const al = a.refresh(), bl = b.refresh();
  assert.equal(a.saveDraft(al, a.rows(al)[0].handle, "first viewer draft"), true);
  assert.equal(b.readDraft(bl, b.rows(bl)[0].handle), "");
  assert.equal(a.readDraft(al, a.rows(al)[0].handle), "first viewer draft");
  a.close(); b.close();
});
