"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { openLeaseConsole, TTL_MS } = require("./scratch-console-lease.cjs");

const occurrence = "1".repeat(64), key = "2".repeat(64), scope = "a".repeat(64);
const row = options => ({
  occurrence, category: "clarification", revision: 1, expiresAt: 30_000, draftKey: key, ...options,
});
const report = (rows, options) => ({ version: 1, scopeTag: scope, watermark: 2, rows, ...options });

function rig(initial, { backend = new Map(), sourceWired = true } = {}) {
  let current = initial, time = 1000;
  const timers = new Map(), listeners = new Set(), paints = [];
  let reads = 0, writes = 0, next = 0, onRead = () => {};
  const o = openLeaseConsole({
    capture: () => current,
    subscribe(f) {
      if (!sourceWired) return null;
      listeners.add(f);
      return () => listeners.delete(f);
    },
  }, {
    storage: {
      getItem(k) { reads++; onRead(); return backend.get(k) ?? null; },
      setItem(k, v) { writes++; backend.set(k, v); },
    },
    now: () => time, paint: text => paints.push(text),
    schedule(fn, ms) { const id = ++next; timers.set(id, [time + ms, fn]); return id; },
    cancelTimer(id) { timers.delete(id); },
  });
  return { o, backend, paints,
    sample(v) { current = v; for (const f of [...listeners]) f(); },
    now(t) { time = t; },
    advance(ms) {
      time += ms;
      for (const [id, [at, fn]] of [...timers]) {
        if (at <= time && timers.delete(id)) fn();
      }
    },
    onRead(f) { onRead = f; },
    accesses: () => [reads,writes],
  };
}
const unknown = /Questions: unknown/;
const select = (r, l) => r.o.rows(l)[0].handle;

test("the empty scoped view has a versioned bounded lease, not unconditional empty", () => {
  const r = rig(null);
  assert.equal(r.o.refresh(), null);
  assert.match(r.paints.at(-1), unknown);
  r.sample(report([]));
  const lease = r.o.refresh();
  assert.equal(lease.version, 1);
  assert.deepEqual(r.o.rows(lease), []);
  assert.match(r.paints.at(-1), /Enrolled scratch seat: 0 pending. Outside this scope: unknown/);
  r.advance(TTL_MS);
  assert.match(r.paints.at(-1), unknown, "timer alone revokes already-painted empty");
  assert.equal(r.o.rows(lease), null);
});

test("a shorter trusted row expiry clears prior paint even if the caller does not poll", () => {
  const r = rig(report([row({ expiresAt: 1200 })]));
  const lease = r.o.refresh(), handle = select(r, lease);
  r.advance(200);
  assert.match(r.paints.at(-1), unknown);
  assert.match(r.o.text(lease), unknown);
  assert.equal(r.o.readDraft(lease, handle), null);
  assert.deepEqual(r.accesses(), [0, 0]);
});

test("readonly fresh check refuses missed removal/failure before accessing storage", () => {
  const r = rig(report([row()]));
  const lease = r.o.refresh(), handle = select(r, lease);
  r.sample(null);
  assert.match(r.paints.at(-1), unknown);
  assert.equal(r.o.rows(lease), null);
  assert.equal(r.o.saveDraft(lease, handle, "not allowed"), false);
  assert.equal(r.o.readDraft(lease, handle), null);
  assert.deepEqual(r.accesses(), [0, 0]);
});

test("disconnect and resume require a new lease and row; same exact binding keeps local text", () => {
  const r = rig(report([row()]));
  const old = r.o.refresh(), handle = select(r, old);
  assert(r.o.saveDraft(old, handle, "local text"));
  r.o.disconnect();
  assert.match(r.paints.at(-1), unknown);
  assert.equal(r.o.refresh(), null);
  r.o.resume();
  assert.match(r.paints.at(-1), unknown, "resume never resurrects cached screen");
  const fresh = r.o.refresh(), freshHandle = select(r, fresh);
  assert.notEqual(fresh, old);
  assert.equal(r.o.readDraft(old, handle), null);
  assert.equal(r.o.readDraft(fresh, handle), null);
  assert.equal(r.o.readDraft(fresh, freshHandle), "local text");
  assert(!r.paints.join("\n").includes("local text"));
});

test("current occurrence drafts survive matching-watermark status changes and isolate other rows", () => {
  const second = row({ occurrence: "3".repeat(64), draftKey: "4".repeat(64), category: "priority" });
  const r = rig(report([row(), second]));
  const a = r.o.refresh();
  const [first, other] = r.o.rows(a);
  assert(r.o.saveDraft(a, first.handle, "first draft"));
  assert(r.o.saveDraft(a, other.handle, "other draft"));
  const n = r.paints.length;
  r.sample(report([row(), second], { watermark: 4 }));
  assert.equal(r.paints.length, n, "no repaint on a matching scope and rows");
  const b = r.o.refresh();
  assert.equal(r.o.readDraft(b, r.o.rows(b)[0].handle), "first draft");
  assert.equal(r.o.readDraft(b, r.o.rows(b)[1].handle), "other draft");
});

test("scope, occurrence, revision and context changes do not revive a stored draft", () => {
  for (const variant of [
    report([row()], { scopeTag: "b".repeat(64) }),
    report([row({ occurrence: "3".repeat(64) })], { watermark: 3 }),
    report([row({ revision: 2 })], { watermark: 3 }),
    report([row({ draftKey: "3".repeat(64) })], { watermark: 3 }),
  ]) {
    const r = rig(report([row()]));
    const a = r.o.refresh(), ah = select(r, a);
    assert(r.o.saveDraft(a, ah, "inert draft"));
    r.sample(variant);
    assert.match(r.paints.at(-1), unknown);
    assert.equal(r.o.readDraft(a, ah), null);
    const b = r.o.refresh(), bh = select(r, b);
    assert.equal(r.o.readDraft(b, bh), "");
    assert.equal(r.backend.size, 1, "old draft may be retained inert, no auto-delete");
  }
});

test("fabricated, cloned, cross-controller and incomplete handles never hit storage", () => {
  const r = rig(report([row()]));
  const s = rig(report([row()]));
  const a = r.o.refresh(), h = select(r, a);
  const b = s.o.refresh(), sh = select(s, b);
  for (const [l, k] of [[{ version: 1 }, h], [structuredClone(a), h], [b, sh], [a, {}],
    [a, sh], [a, null]]) {
    assert.equal(r.o.readDraft(l, k), null);
    assert.equal(r.o.saveDraft(l, k, "no"), false);
  }
  assert.deepEqual(r.accesses(), [0, 0]);
});

test("rejects data accessors, incomplete binders, duplicates, unsupported revisions, and missing update wiring", () => {
  let sideEffect = false;
  const bad = Object.defineProperty(report([]), "scopeTag", { enumerable: true, get() {
    sideEffect = true;
    return scope;
  } });
  const rows = [row()];
  Object.defineProperty(rows, "0", { enumerable: true, get() { sideEffect = true; return row(); } });
  for (const value of [bad, report(rows), report([row({ draftKey: null })]), report([row(), row()]),
    report([row({ revision: -1 })]), report([row()], { version: 2 })]) {
    const r = rig(value);
    assert.equal(r.o.refresh(), null);
    assert.match(r.paints.at(-1), unknown);
    assert.deepEqual(r.accesses(), [0, 0]);
  }
  assert(!sideEffect);
  assert.equal(rig(report([row()]), { sourceWired: false }).o.refresh(), null);
});

test("volatile inventory watermark regression and clock rollback revoke copied leases", () => {
  const r = rig(report([row()]));
  const lease = r.o.refresh();
  r.sample(report([row()], { watermark: 1 }));
  assert.match(r.paints.at(-1), unknown);
  assert.equal(r.o.rows(lease), null);
  assert.equal(r.o.refresh(), null, "refresh cannot rewind the scope watermark");
  r.sample(report([row()], { watermark: 3 }));
  const l = r.o.refresh();
  assert(l);
  r.now(999);
  assert.equal(r.o.rows(l), null);
  assert.match(r.paints.at(-1), unknown);
});

test("revalidates after storage read before returning private draft text", () => {
  const r = rig(report([row()]));
  const lease = r.o.refresh(), handle = select(r, lease);
  assert(r.o.saveDraft(lease, handle, "private local draft"));
  r.onRead(() => r.sample(null));
  assert.equal(r.o.readDraft(lease, handle), null);
  assert.match(r.paints.at(-1), unknown);
});

test("one watermark cannot attest conflicting current rows, even after replay", () => {
  const r = rig(report([row()]));
  const old = r.o.refresh(), h = select(r, old);
  r.sample(report([])); // changed data without a source-watermark advance
  assert.match(r.paints.at(-1), unknown);
  assert.equal(r.o.readDraft(old, h), null);
  r.sample(report([row()])); // replay of the prior shape can't revive its watermark
  assert.equal(r.o.refresh(), null);
  r.sample(report([], { watermark: 3 }));
  assert.deepEqual(r.o.rows(r.o.refresh()), []);
});
