import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { openCanaryLedger, openCanaryMirror } from "./canary-ledger.mts";
import type { Port } from "./canary-ledger.mts";
import {
  parseFrame, MAX_FRAME_BYTES, MAX_LOG, MAX_ROWS, OCCURRENCE_TTL, VIEW_GRANT_TTL, VIEW_TTL,
} from "./canary-ledger-protocol.mts";

const origin = {
  scope: "scope-a", owner: "fixture-private-owner", ownerEpoch: 1,
  producer: "fixture-private-producer", incarnation: "fixture-private-launch-a",
};
const other = { ...origin, scope: "scope-b", owner: "fixture-other-owner", incarnation: "fixture-other-launch-a" };
const unknown = { kind: "unknown" };
const ready = (...labels: string[]) => ({ kind: "ready", labels });
const requireValue = <T,>(x: T | null | undefined): T => { assert(x != null); return x; };
type Ticket = Parameters<Port["owns"]>[0];
const kindOf = (x: Readonly<{ payload: string }>) => requireValue(parseFrame(x.payload)).type;
const titles = (frames: ReadonlyArray<Readonly<{ payload: string }>>) => frames.map(kindOf);

function rig(t: TestContext, path = ":memory:") {
  let ts = 1_000, afterReads: number[] = [], hooks: (() => void)[] = [];
  const now = () => { hooks.shift()?.(); return afterReads.shift() ?? ts; };
  const ledger = openCanaryLedger(path, { now });
  t.after(() => ledger.close());
  const seed = (facts = origin) => {
    const handle = requireValue(ledger.enroll(facts));
    assert(ledger.witness(handle));
    return handle;
  };
  const grant = (scope = "scope-a") => requireValue(ledger.grantViewer(scope));
  const connect = (operator = grant()) => {
    const port = requireValue(ledger.open(operator));
    const mirror = openCanaryMirror(port, { now });
    const push = (tickets: readonly Ticket[]) => { for (const ticket of tickets) assert(mirror.accept(ticket)); };
    return { port, mirror, push, init() { push(requireValue(port.start())); } };
  };
  return { now, ledger, seed, grant, connect, time(n: number) { ts = n; },
    reads(...times: number[]) { afterReads = times; },
    clockHooks(...f: (() => void)[]) { hooks = f; } };

}
function dbFile(t: TestContext) {
  const d = mkdtempSync(join(tmpdir(), "ade-canary-ledger-test-"));
  t.after(() => rmSync(d, { recursive: true, force: true }));
  return join(d, "fixture.sqlite");
}

test("successful full inventory is required before even a zero count, and Ready is required before paint", t => {
  const r = rig(t);
  assert.equal(r.ledger.grantViewer("scope-a"), null, "no owner/producer exists to bind an admission");
  const producer = requireValue(r.ledger.enroll(origin));
  assert.equal(r.ledger.grantViewer("scope-a"), null, "session registration alone isn't an inventory witness");
  assert.equal(r.ledger.enqueue(producer, { sample: "scope", retryKey: "too-early" }), null);
  assert(r.ledger.witness(producer));
  const v = r.connect();
  const frames = requireValue(v.port.start());
  assert.deepEqual(titles(frames), ["snapshot", "ready"]);
  assert.deepEqual(v.mirror.view(), unknown);
  v.push(frames.slice(0, 1));
  assert.deepEqual(v.mirror.view(), unknown);
  v.push(frames.slice(1));
  assert.deepEqual(v.mirror.view(), ready());
});

test("unredeemed viewer grant expires at equality and after a half hour, with explicit regrant only", t => {
  const r = rig(t);
  r.seed();
  const almost = r.grant(), equal = r.grant(), unused = r.grant();
  r.time(1_000 + VIEW_GRANT_TTL - 1);
  const valid = r.connect(almost);
  valid.init();
  assert.deepEqual(valid.mirror.view(), ready(), "fresh access is usable until its original deadline");
  r.time(1_000 + VIEW_GRANT_TTL);
  assert.equal(r.ledger.open(equal), null);
  assert.equal(r.ledger.open(equal), null, "failed attempt does not mint or extend admission");
  r.time(1_000 + 30 * 60_000);
  assert.equal(r.ledger.open(unused), null, "a never-used earlier operator proof cannot open after 30 minutes");
  const next = r.connect();
  next.init();
  assert.deepEqual(next.mirror.view(), ready());
});

test("new owner epoch or a replacement launch with the same owner both require a fresh grant", t => {
  const r = rig(t);
  r.seed();
  const first = r.grant();
  r.seed({ ...origin, incarnation: "fixture-replacement" });
  assert.equal(r.ledger.open(first), null, "cannot redeem against a different producer launch");
  const second = r.grant();
  r.seed({ ...origin, owner: "fixture-next-owner", ownerEpoch: 2, incarnation: "fixture-next-run" });
  assert.equal(r.ledger.open(second), null, "even unused operator permission is attached to the original owner");
  const current = r.connect();
  current.init();
  assert.deepEqual(current.mirror.view(), ready());
});

test("admission cannot finish when its original issuance/redeem deadline elapses during the check", t => {
  const r = rig(t);
  r.seed();
  r.reads(1_000, 1_000 + VIEW_GRANT_TTL);
  assert.equal(r.ledger.grantViewer("scope-a"), null, "a slow issuance cannot slide the deadline");
  r.time(1_000 + VIEW_GRANT_TTL);
  const grant = r.grant();
  r.reads(1_000 + VIEW_GRANT_TTL + 1, 1_000 + VIEW_GRANT_TTL * 2);
  assert.equal(r.ledger.open(grant), null, "expired during atomic full-inventory capture");
  r.time(1_000 + VIEW_GRANT_TTL * 2);
  const fresh = r.connect();
  fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready());
});

test("revoking a viewer or losing the producer during the post-capture sample blocks port issuance", t => {
  const r = rig(t);
  const producer = r.seed();
  const revoked = r.grant();
  r.clockHooks(() => {}, () => { r.ledger.revokeViewer(revoked); });
  assert.equal(r.ledger.open(revoked), null);
  const lost = r.grant();
  // Even with the database transaction open and the durable mark unavailable,
  // local producer loss must fence the snapshot before it is returned.
  r.clockHooks(() => {}, () => { r.ledger.loseProducer(producer); });
  assert.equal(r.ledger.open(lost), null);
  assert.equal(r.ledger.grantViewer("scope-a"), null);
  r.seed({ ...origin, incarnation: "new-after-loss" });
  const fresh = r.connect();
  fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready());
});

test("writer takeover while opening fences the unused grant before a snapshot is issued", t => {
  const path = dbFile(t), r = rig(t, path);
  r.seed();
  const grant = r.grant();
  let replaced = false;
  r.clockHooks(() => { rig(t, path).seed({ ...origin, incarnation: "new-writer-race" }); replaced = true; });
  assert.equal(r.ledger.open(grant), null);
  assert(replaced, "takeover committed between open's initial lookup and full-inventory admission");
  assert.equal(r.ledger.grantViewer("scope-a"), null);
});

test("admission checks exact owner and launch, not just an equal numeric SQLite generation", t => {
  const path = dbFile(t), r = rig(t, path);
  r.seed();
  const old = r.grant(), established = r.connect();
  established.init();
  const injector = new DatabaseSync(path);
  t.after(() => injector.close());
  injector.exec("UPDATE canary_scope SET owner='fixture-other-owner', incarnation='fixture-other-launch'");
  assert.equal(r.ledger.open(old), null);
  assert.equal(r.ledger.grantViewer("scope-a"), null);
  assert.deepEqual(established.mirror.view(), unknown);
});

test("an opened but unused port cannot delay its first stream handshake past the grant deadline", t => {
  const r = rig(t);
  r.seed();
  const v = r.connect();
  r.time(1_000 + VIEW_GRANT_TTL);
  assert.equal(v.port.start(), null);
  assert.deepEqual(v.mirror.view(), unknown);
  const fresh = r.connect();
  fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready());
});

test("a redeemed stream uses its separate view deadline, not the consumed grant deadline", t => {
  const r = rig(t);
  r.seed();
  const grant = r.grant(), v = r.connect(grant);
  r.time(1_000 + VIEW_GRANT_TTL - 1);
  const tickets = requireValue(v.port.start());
  r.time(1_000 + VIEW_GRANT_TTL);
  v.push(tickets);
  assert.deepEqual(v.mirror.view(), ready(), "valid delivery crossed the already consumed admission deadline");
  r.time(1_000 + VIEW_GRANT_TTL - 1 + VIEW_TTL);
  assert.deepEqual(v.mirror.view(), unknown, "the view still expires at its own deadline");
  assert.equal(r.ledger.open(grant), null);
});

test("snapshot at S, retire and add between S and H, then paint only after Ready(H)", t => {
  const r = rig(t), producer = r.seed();
  const a = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "first" }));
  const v = r.connect(); // S=1; state copied now
  assert(r.ledger.withdraw(producer, a.receipt));
  requireValue(r.ledger.enqueue(producer, { sample: "priority", retryKey: "second" }));
  const frames = requireValue(v.port.start()); // H=3
  const decoded = frames.map(frame => parseFrame(frame.payload));
  assert.deepEqual(decoded.map(f => f?.type === "delta" ? f.change.seq : f?.seq), [1, 2, 3, 3]);
  assert.deepEqual(titles(frames), ["snapshot", "delta", "delta", "ready"]);
  for (const f of frames.slice(0, -1)) {
    assert(v.mirror.accept(f));
    assert.deepEqual(v.mirror.view(), unknown, "never paint a retired snapshot row during catchup");
  }
  assert(v.mirror.accept(frames.at(-1)));
  assert.deepEqual(v.mirror.view(), ready("Priority decision"));
  requireValue(r.ledger.enqueue(producer, { sample: "clarification", retryKey: "third" }));
  const next = requireValue(v.port.poll());
  assert.deepEqual(titles(next), ["delta", "watermark"]);
  v.push(next.slice(0, 1));
  assert.deepEqual(v.mirror.view(), unknown, "a partial post-Ready batch cannot paint");
  v.push(next.slice(1));
  assert.deepEqual(v.mirror.view(), ready("Priority decision", "Clarification"));
});

test("a committed change after Ready issuance but before paint withholds stale empty and retired rows", t => {
  const r = rig(t), producer = r.seed();
  const old = r.connect(), staleEmpty = requireValue(old.port.start());
  const row = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "current" }));
  old.push(staleEmpty.slice(0, 1));
  assert(!old.mirror.accept(staleEmpty[1]));
  assert.deepEqual(old.mirror.view(), unknown);

  const later = r.connect(), staleNonempty = requireValue(later.port.start());
  const ongoing = r.connect(); ongoing.init();
  assert.deepEqual(ongoing.mirror.view(), ready("Scope decision"));
  assert(r.ledger.withdraw(producer, row.receipt));
  later.push(staleNonempty.slice(0, 1));
  assert(!later.mirror.accept(staleNonempty[1]));
  assert.deepEqual(later.mirror.view(), unknown);
  assert.deepEqual(ongoing.mirror.view(), unknown, "already validated view is withheld immediately when head advances");
  ongoing.push(requireValue(ongoing.port.poll()));
  assert.deepEqual(ongoing.mirror.view(), ready());
});

test("viewer revoked during the final clock sample cannot receive Ready or an already checked view", t => {
  const r = rig(t);
  r.seed();
  for (const render of [false, true]) {
    const g = r.grant(), port = requireValue(r.ledger.open(g));
    let arm = 0;
    const mirror = openCanaryMirror(port, { now() {
      if (arm && --arm === 0) r.ledger.revokeViewer(g);
      return 1_000;
    } });
    const frames = requireValue(port.start());
    assert(mirror.accept(frames[0]));
    if (render) {
      assert(mirror.accept(frames[1]));
      arm = 1;
      assert.deepEqual(mirror.view(), unknown);
    } else {
      arm = 2; // revoke at the second sample, after the pre-check
      assert(!mirror.accept(frames[1]));
    }
    assert(!port.isLive());
    assert.deepEqual(mirror.view(), unknown);
  }
});

test("lost catchup item and duplicate delta fail closed before first paint", t => {
  const r = rig(t), producer = r.seed();
  const x = r.connect(), y = r.connect();
  requireValue(r.ledger.enqueue(producer, { sample: "clarification", retryKey: "a" }));
  requireValue(r.ledger.enqueue(producer, { sample: "priority", retryKey: "b" }));
  const a = requireValue(x.port.start()), b = requireValue(y.port.start());
  x.push(a.slice(0, 1));
  assert(!x.mirror.accept(a[2]));
  assert(!x.mirror.accept(a[3]));
  assert.deepEqual(x.mirror.view(), unknown);
  y.push(b.slice(0, 2));
  assert(!y.mirror.accept(b[1]));
  assert.deepEqual(y.mirror.view(), unknown);
});

test("the watermark catches a dropped final retirement; blind late delivery cannot resurrect it", t => {
  const r = rig(t), producer = r.seed();
  const a = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "first" }));
  const v = r.connect();
  v.init();
  assert.deepEqual(v.mirror.view(), ready("Scope decision"));
  assert(r.ledger.withdraw(producer, a.receipt));
  const batch = requireValue(v.port.poll());
  assert.deepEqual(titles(batch), ["delta", "watermark"]);
  assert(!v.mirror.accept(batch[1]), "observed committed head is ahead of this view");
  assert(!v.mirror.accept(batch[0]), "the old stream is already lost");
  assert.deepEqual(v.mirror.view(), unknown);
  const fresh = r.connect();
  fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready());
});

test("missing stream, late heartbeat, expiry equality and explicit reconnect cannot revive a stale view", t => {
  const r = rig(t), producer = r.seed(), viewer = r.grant();
  requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "a" }));
  const v = r.connect(viewer);
  v.init();
  r.time(1_000 + VIEW_TTL - 1);
  assert.deepEqual(v.mirror.view(), ready("Scope decision"));
  const stale = requireValue(v.port.poll()).at(-1);
  r.time(1_000 + VIEW_TTL);
  assert(!v.mirror.accept(stale), "deadline equality forces resnapshot even for an otherwise fresh watermark");
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.open(viewer), null, "new connection needs fresh viewer authority");
  assert.equal(r.ledger.open(r.grant(), { version: 1, cursor: 1 }), null);
  const freshlyGranted = r.grant(), fresh = r.connect(freshlyGranted);
  assert.deepEqual(fresh.mirror.view(), unknown);
  fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready("Scope decision"));
  assert.equal(r.ledger.open(freshlyGranted), null, "old grant is single-use");
  assert.deepEqual(fresh.mirror.view(), unknown, "reused grant cannot retain the previous port");
});

test("producer seal, viewer seal, scope and current connection must all match", t => {
  const r = rig(t), producer = r.seed(), second = r.seed(other), viewer = r.grant();
  const scopeA = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "shared" }));
  requireValue(r.ledger.enqueue(second, { sample: "priority", retryKey: "shared" }));
  assert(!r.ledger.withdraw(second, scopeA.receipt));
  assert.equal(r.ledger.open(producer), null);
  assert.equal(r.ledger.open({}), null);
  assert.equal(r.ledger.enqueue(viewer, { sample: "scope", retryKey: "a" }), null);
  const x = r.connect(viewer), y = r.connect(r.grant("scope-b"));
  const a = requireValue(x.port.start()), b = requireValue(y.port.start());
  y.push(b);
  assert.deepEqual(y.mirror.view(), ready("Priority decision"));
  assert(!x.mirror.accept(b[0]), "an exact frame from a different granted scope is not authority");
  assert(!x.mirror.accept(a[0]));
  const z = r.connect();
  const incoming = requireValue(z.port.start());
  assert(!z.mirror.accept({ payload: incoming[0].payload }), "copied bytes alone aren't an authenticated channel");
  assert.deepEqual(z.mirror.view(), unknown);
  const alien = Object.defineProperty({}, "isLive", { get() { return assert.fail("fabricated port was consulted"); } });
  const unbound = openCanaryMirror(alien as Port);
  assert(!unbound.accept(incoming[0]));
  assert.deepEqual(unbound.view(), unknown);
});

test("revocation during catchup clears already buffered frames; new viewer epoch has a full barrier", t => {
  const r = rig(t), producer = r.seed(), viewer = r.grant(), v = r.connect(viewer);
  requireValue(r.ledger.enqueue(producer, { sample: "clarification", retryKey: "a" }));
  const frames = requireValue(v.port.start());
  v.push(frames.slice(0, 1));
  r.ledger.revokeViewer(viewer);
  assert(!v.mirror.accept(frames[1]));
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.open(viewer), null);
  const w = r.connect();
  assert.deepEqual(w.mirror.view(), unknown);
  w.init();
  assert.deepEqual(w.mirror.view(), ready("Clarification"));
});

test("retirement uses exact local receipt, restores verified-empty, and never allows resurrection by retry", t => {
  const r = rig(t), producer = r.seed(), data = { sample: "scope", retryKey: "a" };
  const receipt = requireValue(r.ledger.enqueue(producer, data));
  assert.equal(receipt.status, "recorded");
  assert.equal(r.ledger.enqueue(producer, data)?.status, "recorded");
  assert.equal(r.ledger.enqueue(producer, { ...data, sample: "priority" }), null);
  assert(!r.ledger.withdraw(producer, {}));
  const v = r.connect(); v.init();
  assert(r.ledger.withdraw(producer, receipt.receipt));
  assert(!r.ledger.withdraw(producer, receipt.receipt));
  assert.equal(r.ledger.enqueue(producer, data)?.status, "retired");
  v.push(requireValue(v.port.poll()));
  assert.deepEqual(v.mirror.view(), ready());
});

test("producer loss, same incarnation replay, owner rotation and old receipt are fenced", t => {
  const r = rig(t), producer = r.seed(), viewer = r.grant();
  const old = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "a" }));
  const v = r.connect(viewer); v.init();
  assert(r.ledger.loseProducer(producer));
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.open(viewer), null);
  assert(!r.ledger.witness(producer));
  assert.equal(r.ledger.enroll(origin), null, "a retired launch handle cannot be recreated");
  const next = { ...origin, incarnation: "next-launch" };
  assert.equal(r.ledger.enroll({ ...next, owner: "new-owner" }), null, "owner changes require an epoch increment");
  const p = r.seed({ ...next, owner: "new-owner", ownerEpoch: 2 });
  assert(!r.ledger.withdraw(p, old.receipt));
  assert.equal(r.ledger.enroll({ ...next, incarnation: "third-launch" }), null, "epoch rollback denied");
  const fresh = r.connect(); fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready(), "old producer rows are quarantined, not adopted by a new launch");
});

test("writer restart immediately invalidates old producer/viewer and preserves quarantined old rows", t => {
  const path = dbFile(t);
  const r = rig(t, path), producer = r.seed(), viewer = r.grant(), v = r.connect(viewer);
  requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "a" }));
  v.init();
  const reboot = rig(t, path);
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.enqueue(producer, { sample: "scope", retryKey: "late" }), null);
  assert.equal(reboot.ledger.open(viewer), null, "viewer seal is process-local");
  assert.equal(reboot.ledger.grantViewer("scope-a"), null, "durable old rows aren't a new producer witness");
  assert.equal(reboot.ledger.enroll(origin), null, "reopen does not allow persisted incarnation reuse");
  reboot.seed({ ...origin, incarnation: "new-after-writer" });
  const newView = reboot.connect(); newView.init();
  assert.deepEqual(newView.mirror.view(), ready());
  const inspector = new DatabaseSync(path, { readOnly: true });
  t.after(() => inspector.close());
  assert.equal(inspector.prepare("SELECT count(*) AS count FROM canary_row").get()?.count, 1);
  assert.equal(inspector.prepare("SELECT count(*) AS count FROM canary_journal").get()?.count, 1);
});

test("transaction rollback never emits an unjournaled pending row; inferred empty after corrupt retirement is refused", t => {
  const path = dbFile(t);
  const r = rig(t, path), producer = r.seed();
  const injector = new DatabaseSync(path);
  t.after(() => injector.close());
  injector.exec("CREATE TRIGGER fail_journal BEFORE INSERT ON canary_journal BEGIN SELECT RAISE(ABORT, 'fixture disk fault'); END");
  assert.equal(r.ledger.enqueue(producer, { sample: "scope", retryKey: "transaction" }), null);
  assert.equal(injector.prepare("SELECT count(*) AS n FROM canary_row").get()?.n, 0);
  assert.equal(injector.prepare("SELECT head FROM canary_scope").get()?.head, 0);
  injector.exec("DROP TRIGGER fail_journal");
  const receipt = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "transaction" }));
  const v = r.connect(); v.init();
  assert(r.ledger.withdraw(producer, receipt.receipt));
  injector.exec("DELETE FROM canary_journal WHERE seq=2"); // tombstone lost; current pending appears empty
  assert.equal(v.port.poll(), null);
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.open(r.grant()), null);
});

test("missing retained tombstone or retry metadata cannot resurrect a withdrawn occurrence", t => {
  const path = dbFile(t), r = rig(t, path), producer = r.seed();
  const data = { sample: "scope", retryKey: "a" };
  const receipt = requireValue(r.ledger.enqueue(producer, data));
  assert(r.ledger.withdraw(producer, receipt.receipt));
  const db = new DatabaseSync(path);
  t.after(() => db.close());
  db.exec("UPDATE canary_row SET retry_key='drift' WHERE retired=1");
  assert.equal(r.ledger.open(r.grant()), null);
  assert.equal(r.ledger.enqueue(producer, data), null);
  db.exec("DELETE FROM canary_row WHERE retired=1");
  assert.equal(r.ledger.open(r.grant()), null);
  assert.equal(r.ledger.enqueue(producer, data), null);
});

test("snapshot/ticket/row parsers reject oversize, malformed, noncanonical, and unbound fields", t => {
  const r = rig(t), p = r.seed();
  const grab = { get sample() { return assert.fail("no accessor evaluation"); }, retryKey: "b" };
  for (const value of [grab, { sample: "scope", retryKey: "a".repeat(200) },
    { sample: "scope", retryKey: "a", owner: "forged" }, { sample: "actual unknown text", retryKey: "a" }])
    assert.equal(r.ledger.enqueue(p, value), null);
  requireValue(r.ledger.enqueue(p, { sample: "priority", retryKey: "stable" }));
  const v = r.connect();
  const raw = requireValue(v.port.start())[0].payload;
  const original = JSON.parse(raw);
  const row = original.rows[0];
  assert(parseFrame(raw));
  const invalid = [null, {}, " ", "{", "🚧".repeat(MAX_FRAME_BYTES), raw + " ",
    raw.replace('"version":1', '"version":1,"version":1'), JSON.stringify({ ...original, complete: false }),
    JSON.stringify({ ...original, seq: -1 }), JSON.stringify({ ...original, seq: 1e30 }),
    JSON.stringify({ ...original, scope: "wrong" }), JSON.stringify({ ...original, rows: [{ ...row, revision: 0 }] }),
    JSON.stringify({ ...original, rows: [{ ...row, draft: "not on wire" }] }),
    JSON.stringify({ ...original, rows: [{ ...row, sample: "actual question" }] }),
    JSON.stringify({ ...original, seq: 2, rows: [row, row] }),
    JSON.stringify({ ...original, seq: 9, rows: Array(9).fill(row) })];
  for (const x of invalid) assert.equal(parseFrame(x), null);
  assert(!("respond" in r.ledger) && !("execute" in r.ledger) && !("approve" in r.ledger));
});

test("status projections and captured synthetic frames disclose neither owner/launch identifiers nor input metadata", t => {
  const r = rig(t), producer = r.seed();
  requireValue(r.ledger.enqueue(producer, { sample: "clarification", retryKey: "fixture-private-retry" }));
  const v = r.connect();
  const batch = requireValue(v.port.start());
  v.push(batch);
  const report = batch.map(f => f.payload).join("\n") + JSON.stringify(v.mirror.view());
  for (const s of [origin.scope, origin.owner, origin.producer, origin.incarnation, "fixture-private-retry",
    "retryKey", "ownerEpoch", "draft", "arguments", "text", "token"]) assert(!report.includes(s), s);
  assert.deepEqual(v.mirror.view(), ready("Clarification"));
});

test("expiry is not retirement, remains original across renewals, and cannot become an empty queue", t => {
  const r = rig(t), producer = r.seed();
  const receipt = requireValue(r.ledger.enqueue(producer, { sample: "scope", retryKey: "a" }));
  const expiry = 1_000 + OCCURRENCE_TTL;
  r.time(expiry - 1);
  const v = r.connect(); v.init();
  assert.deepEqual(v.mirror.view(), ready("Scope decision"));
  r.time(expiry);
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.open(r.grant()), null, "new admission cannot make expired inventory known");
  assert(r.ledger.withdraw(producer, receipt.receipt));
  const fresh = r.connect(); fresh.init();
  assert.deepEqual(fresh.mirror.view(), ready());
});

test("post-capture deadline and clock regression close the scope before a new ticket/paint", t => {
  const r = rig(t);
  r.seed();
  const v = r.connect();
  r.reads(1_000, 1_000 + VIEW_TTL);
  assert.equal(v.port.start(), null, "creation reached the deadline while checking evidence");
  assert.deepEqual(v.mirror.view(), unknown);

  r.time(7_000);
  const q = r.connect();
  const frames = requireValue(q.port.start());
  q.push(frames.slice(0, 1));
  r.reads(7_001, 6_999);
  assert(!q.mirror.accept(frames[1]), "clock regressed during marker validation");
  assert.deepEqual(q.mirror.view(), unknown);
});

test("caps refuse over-capacity and evidence exhaustion without silently truncating", t => {
  const r = rig(t), p = r.seed();
  const rec = [];
  for (let i = 0; i < MAX_ROWS; i++) {
    rec.push(requireValue(r.ledger.enqueue(p, { sample: "scope", retryKey: "a-" + i })));
  }
  assert.equal(r.ledger.enqueue(p, { sample: "scope", retryKey: "excess-pending" }), null);
  const viewer = r.grant();
  const v = r.connect(viewer); v.init();
  assert.equal((v.mirror.view() as { labels: readonly string[] }).labels.length, MAX_ROWS);
  for (const item of rec) assert(r.ledger.withdraw(p, item.receipt));
  for (let i = 0; i < MAX_LOG / 2 - MAX_ROWS; i++) {
    const next = requireValue(r.ledger.enqueue(p, { sample: "priority", retryKey: "b-" + i }));
    assert(r.ledger.withdraw(p, next.receipt));
  }
  const latest = requireValue(v.port.poll());
  v.push(latest);
  assert.deepEqual(v.mirror.view(), ready());
  assert.equal(r.ledger.enqueue(p, { sample: "scope", retryKey: "excess-history" }), null);
  assert.deepEqual(v.mirror.view(), unknown);
  assert.equal(r.ledger.open(viewer), null);
  assert(!r.ledger.witness(p), "journal cap does not re-enable old source proof");
});
