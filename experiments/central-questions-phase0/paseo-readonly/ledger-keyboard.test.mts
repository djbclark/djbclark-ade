import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath } from "node:url";
import { parseFrame, VIEW_TTL } from "./canary-ledger-protocol.mts";
import { formatPanel } from "./operator-inbox.mts";
import { createLedgerKeyboardFixture } from "./ledger-keyboard-fixture.mts";

function rig(t: TestContext, path = ":memory:") {
  let now = 1000, count = 0, invalidations = 0, hook: { after: number; fn: () => void } | null = null;
  const timers = new Map<object, { due: number; run(): void }>();
  const { ui, testHost: host } = createLedgerKeyboardFixture({
    now() {
      count++;
      if (hook?.after === count) { const f = hook.fn; hook = null; f(); }
      return now;
    },
    schedule(run, delay) { const id = {}; timers.set(id, { due: now + delay, run }); return id; },
    cancelTimer(id) { timers.delete(id as object); },
    invalidate() { invalidations++; },
    path,
  });
  t.after(ui.close);
  function save(text: string) { assert(ui.beginDraft()); assert(ui.completeDraft(text)); }
  function advance(time: number) {
    now = time;
    for (const [id, timer] of [...timers]) if (timer.due <= now && timers.delete(id)) timer.run();
  }
  function deliver(tickets: readonly unknown[]) { for (const ticket of tickets) assert(host.deliver(ticket)); }
  return { ui, host, save, advance, deliver, output: () => formatPanel(ui.panel()),
    invalidated: () => invalidations, scheduled: () => [...timers.values()].map(t => t.due),
    stallUntil(t: number) { now = t; }, // a synchronous lookup can advance time before the event loop runs timers
    reads() { return count; },
    actDuring(futureCall: number, fn: () => void) { hook = { after: count + futureCall, fn }; } };
}
function file(t: TestContext) {
  const d = mkdtempSync(join(tmpdir(), "ade-ledger-ui-test-"));
  t.after(() => rmSync(d, { recursive: true, force: true }));
  return join(d, "scratch.sqlite");
}
function exists<T>(value: T | null): T { assert(value !== null); return value; }

// A genuine synchronous fixture SQLite query, delayed deterministically at
// return. No new runtime seam and no mutation of a real database.
function scopeLookupProbe(t: TestContext) {
  const db = new DatabaseSync(":memory:");
  const proto = Object.getPrototypeOf(db.prepare("SELECT 1"));
  const get = proto.get as (...args: unknown[]) => unknown;
  let count = 0, hook: { count: number; fn: () => void } | null = null;
  proto.get = function (this: { sourceSQL: string }, ...args: unknown[]) {
    const answer = Reflect.apply(get, this, args);
    if (this.sourceSQL === "SELECT * FROM canary_scope WHERE scope = ?") {
      count++;
      if (hook?.count === count) { const run = hook.fn; hook = null; run(); }
    }
    return answer;
  };
  t.after(() => { proto.get = get; db.close(); });
  return {
    count: () => count,
    after(delta: number, fn: () => void) { assert(delta > 0); hook = { count: count + delta, fn }; },
  };
}

test("operator gets no card, list, count or draft until SQLite Snapshot, ordered catchup and live Ready", t => {
  const r = rig(t);
  assert(r.host.connect());                         // S=2, scopes are seeded independently
  assert(r.host.withdraw(0, 0));
  assert(r.host.raise(0, "clarification"));          // H=4
  const packets = exists(r.host.initialTickets());
  assert.deepEqual(packets.map(ticket => parseFrame(ticket.payload)?.type), ["snapshot", "delta", "delta", "ready"]);
  assert.deepEqual(packets.map(ticket => {
    const frame = parseFrame(ticket.payload);
    return frame?.type === "delta" ? frame.change.seq : frame?.seq;
  }), [2, 3, 4, 4]);
  for (const packet of packets.slice(0, -1)) {
    assert(r.host.deliver(packet));
    assert.equal(r.ui.panel().kind, "unknown");
    assert(!r.ui.beginDraft());
    assert.doesNotMatch(r.output(), /Scope decision|Priority decision|^Questions: [0-9]|Draft \(local only\)/m);
  }
  assert(r.host.deliver(packets.at(-1)));
  assert.match(r.output(), /Question 1 of 2\nPriority decision/);
  r.ui.toggleList();
  assert.match(r.output(), /1\. Priority decision[\s\S]*2\. Clarification/);
  assert.doesNotMatch(r.output(), /Scope decision/);
  assert(r.ui.select(2));
  assert.match(r.output(), /Question 2 of 2\nClarification/);
});

test("verified-empty is never inferred from an empty staging view or a disconnected source", t => {
  const r = rig(t);
  assert(r.host.withdraw(0, 0));
  assert(r.host.withdraw(0, 1));
  assert(r.host.connect());
  const a = exists(r.host.initialTickets());
  assert(r.host.deliver(a[0]));
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.host.deliver(a[1]));
  assert.equal(r.ui.panel().kind, "idle");
  assert.match(r.output(), /No questions in this verified sample scope/);
  r.ui.disconnect();
  assert.match(r.output(), /Questions: unknown/);
  assert.doesNotMatch(r.output(), /No questions in this verified sample scope/);
});

test("completed drafts restore after fresh view, navigation and independent scope switching only to the same occurrence", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  r.save("same authorized draft");
  r.ui.move(1);
  assert.doesNotMatch(r.output(), /same authorized draft/);
  r.ui.move(-1);
  assert.match(r.output(), /same authorized draft/);
  assert(r.ui.switchScope());
  r.ui.move(1); // same label/category, different authorized scope, occurrence and context
  assert.match(r.output(), /Scope decision[\s\S]*Draft \(local only\): empty/);
  r.save("different scoped draft");
  assert(r.ui.switchScope());
  assert.match(r.output(), /same authorized draft/);
  assert(r.ui.refresh());
  assert.match(r.output(), /same authorized draft/);
  assert(r.ui.switchScope());
  r.ui.move(1);
  assert.match(r.output(), /different scoped draft/);
});

test("different viewer cannot see drafts even for same ledger occurrence; same viewer explicitly regranted may restore", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  r.save("viewer A context");
  r.host.setAllowed(0, 0, false);
  assert.equal(r.ui.panel().kind, "unknown");
  assert(!r.ui.refresh());
  r.host.projectViewer(1);
  assert(r.ui.refresh());
  assert.match(r.output(), /Draft \(local only\): empty/);
  r.save("viewer B context");
  assert(!r.ui.switchScope(), "alternate viewer isn't allowed to read the other scope");
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.ui.switchScope());
  assert.match(r.output(), /viewer B context/);
  r.host.projectViewer(0);
  r.host.setAllowed(0, 0, true);
  assert(r.ui.refresh());
  assert.match(r.output(), /viewer A context/);
  assert.doesNotMatch(r.output(), /viewer B context/);
});

test("owner rotation, new same-label occurrence, and actual SQLite writer restart never inherit a prior draft", t => {
  const db = file(t), r = rig(t, db);
  assert(r.ui.refresh());
  r.save("old occurrence");
  assert(r.host.withdraw(0, 0));
  assert(r.host.raise(0, "scope"));
  r.deliver(exists(r.host.followingTickets()));
  r.ui.move(1);
  assert.match(r.output(), /Scope decision[\s\S]*Draft \(local only\): empty/);
  r.save("old owner");
  assert(r.host.enroll(0));
  assert(r.host.raise(0, "scope"));
  assert.equal(r.ui.panel().kind, "unknown", "old port did not follow the owner epoch");
  assert(r.ui.refresh());
  assert.match(r.output(), /Draft \(local only\): empty/);
  r.save("old writer");
  r.host.restartWriter();
  assert(!r.ui.refresh(), "old SQLite rows are quarantined, not opened as a current inventory");
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.host.enroll(0));
  assert(r.host.raise(0, "scope"));
  assert(r.ui.refresh());
  assert.match(r.output(), /Draft \(local only\): empty/);
});

test("a gap or replay on one scope clears existing paint while the other scope can get a complete view", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  assert(r.host.withdraw(0, 0));
  assert(r.host.raise(0, "clarification"));
  const [first, second, marker] = exists(r.host.followingTickets());
  assert(!r.host.deliver(second));
  assert(!r.host.deliver(marker));
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.ui.switchScope());
  assert.match(r.output(), /Sample Docs[\s\S]*Clarification/);
  assert(r.ui.switchScope(), "a separate fresh admission and full catchup are allowed");
  assert.match(r.output(), /Priority decision/);
  assert(!r.host.deliver(first), "old connection tickets never reattach to a scope");
  assert.equal(r.ui.panel().kind, "unknown");
});

test("SQLite head rewind does not leave the previous view or draft readable", t => {
  const path = file(t), r = rig(t, path);
  assert(r.ui.refresh());
  r.save("draft before rewind");
  const injector = new DatabaseSync(path);
  t.after(() => injector.close());
  injector.exec("UPDATE canary_scope SET head=1 WHERE scope='scope-a'");
  assert.equal(r.ui.panel().kind, "unknown");
  assert.doesNotMatch(r.output(), /draft before rewind|No questions in/);
  assert(!r.ui.refresh(), "inconsistent journal coverage is not a verified reconnect");
});

test("ledger deadline, including empty scope, cannot be extended by a delayed UI lease; unfinished edits are not applied", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  r.save("saved local draft");
  assert(r.ui.beginDraft());
  r.advance(1000 + VIEW_TTL);
  assert.equal(r.ui.panel().kind, "unknown");
  assert(!r.ui.completeDraft("expired edit"));
  assert(r.ui.refresh());
  assert.match(r.output(), /saved local draft/);
  assert.doesNotMatch(r.output(), /expired edit/);
  assert(r.host.withdraw(0, 0));
  assert(r.host.withdraw(0, 1));
  assert(r.host.connect());
  const packets = exists(r.host.initialTickets());
  const until = parseFrame(packets.at(-1)?.payload);
  assert(until?.type === "ready");
  r.advance(until.until - 150);
  r.deliver(packets);
  assert.equal(r.ui.panel().kind, "idle");
  assert.deepEqual(r.scheduled(), [until.until], "uses the underlying marker's original deadline");
  const before = r.invalidated();
  r.advance(until.until);
  assert(r.invalidated() > before);
  assert.equal(r.ui.panel().kind, "unknown");
});

test("a viewer switch during recheck cannot relabel a prior viewer's granted connection", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  r.save("viewer A original");
  r.actDuring(1, () => r.host.projectViewer(1));
  assert(!r.host.connect());
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.ui.refresh());
  assert.match(r.output(), /Draft \(local only\): empty/);
  assert.doesNotMatch(r.output(), /viewer A original/);
});

test("revoke or source change late in draft validation cannot commit a staged draft", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  assert(r.ui.beginDraft());
  const before = r.reads();
  assert(r.ui.completeDraft("known safe saved draft"));
  const calls = r.reads() - before;
  assert(calls > 1);
  assert(r.ui.beginDraft());
  // Run revocation as the final post-save UI sample, after storage staging.
  r.actDuring(calls, () => r.host.setAllowed(0, 0, false));
  assert(!r.ui.completeDraft("late must not persist"));
  assert.equal(r.ui.panel().kind, "unknown");
  r.host.setAllowed(0, 0, true);
  assert(r.ui.refresh());
  assert.match(r.output(), /known safe saved draft/);
  assert.doesNotMatch(r.output(), /late must not persist/);
});

test("late clock rewind invalidates the view before paint and requires a fresh admission", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  const start = r.reads();
  assert.equal(r.ui.panel().kind, "card");
  const calls = r.reads() - start;
  r.actDuring(calls, () => r.advance(999));
  assert.equal(r.ui.panel().kind, "unknown");
  r.advance(1000);
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.ui.refresh());
  assert.equal(r.ui.panel().kind, "card");
});

test("a last SQLite head lookup that crosses the deadline cannot expose a stale card, list or empty panel", t => {
  const sql = scopeLookupProbe(t);
  for (const kind of ["card", "list", "idle"]) {
    const r = rig(t);
    if (kind === "idle") { assert(r.host.withdraw(0, 0)); assert(r.host.withdraw(0, 1)); }
    assert(r.ui.refresh());
    if (kind === "list") r.ui.toggleList();
    const before = sql.count();
    assert.equal(r.ui.panel().kind, kind);
    const lookups = sql.count() - before;
    sql.after(lookups, () => r.stallUntil(1000 + VIEW_TTL + 1));
    assert.equal(r.ui.panel().kind, "unknown", "must check after final SQLite query: " + kind);
    assert.doesNotMatch(r.output(), /No questions in|^Questions: [0-9]|^Question [0-9]|Draft \(local only\)/m);
  }
});

test("a last SQLite head lookup that crosses the deadline cannot commit an edited draft", t => {
  const sql = scopeLookupProbe(t), r = rig(t);
  assert(r.ui.refresh());
  assert(r.ui.beginDraft());
  const before = sql.count();
  assert(r.ui.completeDraft("last authorized draft"));
  const lookups = sql.count() - before;
  assert(r.ui.beginDraft());
  sql.after(lookups, () => r.stallUntil(1000 + VIEW_TTL));
  assert(!r.ui.completeDraft("too late for storage"), "deadline equality is closed before the actual Map write");
  assert.equal(r.ui.panel().kind, "unknown");
  assert(r.ui.refresh());
  assert.match(r.output(), /last authorized draft/);
  assert.doesNotMatch(r.output(), /too late for storage/);
});

test("a later watermark does not extend the original issued keyboard lease", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  r.stallUntil(2000);
  r.deliver(exists(r.host.followingTickets())); // same ledger head, later marker
  assert.equal(r.ui.panel().kind, "card");
  r.stallUntil(1000 + VIEW_TTL); // clock advanced inside local critical work; timer hasn't fired
  assert.equal(r.ui.panel().kind, "unknown");
  assert(!r.ui.beginDraft());
});

test("the real terminal entry point reuses the card/list renderer and never treats a draft as a command", () => {
  const cli = fileURLToPath(new URL("./ledger-keyboard-cli.mts", import.meta.url));
  const run = spawnSync(process.execPath, [cli, "--plain"], { input: "d\nx\nn\nl\n1\ns\ns\nx\nr\nq\n",
    timeout: 6000, encoding: "utf8" });
  assert.equal(run.status, 0, run.stderr);
  const frames = run.stdout.split("ADE questions | read-only scratch fixture").slice(1);
  assert.match(frames[2], /Draft \(local only\): "x"/);
  assert.match(frames[3], /Question 2 of 2/);
  assert.match(frames[4], /1\. Scope decision/);
  assert.match(frames[6], /Sample Docs/);
  assert.match(frames[7], /Draft \(local only\): "x"/);
  assert.match(frames[8], /Questions: unknown/);
  assert.doesNotMatch(frames[8], /Draft \(local only\): "x"/);
  assert.match(frames[9], /Draft \(local only\): "x"/);
});

test("an open local draft does not gate another producer's ledger progress", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  assert(r.ui.beginDraft());
  assert(r.host.raise(1, "priority"), "independent ledger write records while the viewer edits elsewhere");
  assert(r.host.withdraw(1, 0), "independent withdrawal also records");
  assert(r.ui.completeDraft("scope A unsent draft"));
  assert.match(r.output(), /Draft \(local only\): "scope A unsent draft"/);

  assert(r.ui.switchScope());
  r.ui.toggleList();
  assert.match(r.output(), /Sample Docs[\s\S]*1\. Scope decision[\s\S]*2\. Priority decision/);
  assert.doesNotMatch(r.output(), /Clarification|scope A unsent draft/);

  assert(r.ui.switchScope());
  assert.match(r.output(), /Scope decision[\s\S]*Draft \(local only\): "scope A unsent draft"/);
  assert.equal(r.ui.panel().kind, "card", "draft has not resolved the question");
});

test("a disconnected viewer does not gate enqueue and cannot hydrate from stale tickets", t => {
  const r = rig(t);
  assert(r.ui.refresh());
  r.save("local before disconnect");
  const stale = exists(r.host.followingTickets()).at(-1);
  assert(stale);
  r.ui.disconnect();
  assert(r.host.withdraw(0, 0));
  assert(r.host.raise(0, "clarification"));
  assert(!r.host.deliver(stale));
  assert.equal(r.ui.panel().kind, "unknown");
  assert.doesNotMatch(r.output(), /Clarification|local before disconnect|No questions in/);

  assert(r.host.connect(), "fresh fixture admission is necessary but not enough to paint");
  const fresh = exists(r.host.initialTickets());
  for (const ticket of fresh.slice(0, -1)) {
    assert(r.host.deliver(ticket));
    assert.equal(r.ui.panel().kind, "unknown");
    assert.doesNotMatch(r.output(), /Clarification|local before disconnect|No questions in/);
  }
  assert(r.host.deliver(fresh.at(-1)));
  r.ui.toggleList();
  assert.match(r.output(), /1\. Priority decision[\s\S]*2\. Clarification/);
  assert.doesNotMatch(r.output(), /Scope decision|local before disconnect/);
  assert(r.ui.select(2));
  assert.match(r.output(), /Clarification[\s\S]*Draft \(local only\): empty/);
});
