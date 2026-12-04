import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { createOperatorInbox, formatPanel } from "./operator-inbox.mts";

function rig() {
  const timers = new Map<object, { due: number; fn: () => void }>();
  const drafts = new Map<string, string>();
  let time = 100, invalidations = 0, reads = 0, writes = 0;
  const ui = createOperatorInbox({
    now: () => time,
    schedule(fn, delay) { const id = {}; timers.set(id, { due: time + delay, fn }); return id; },
    cancelTimer(id) { timers.delete(id as object); },
    storage: {
      getItem(key) { reads++; return drafts.get(key) ?? null; },
      setItem(key, value) { writes++; drafts.set(key, value); },
    },
    invalidate() { invalidations++; },
  });
  function advance(ms: number) {
    time += ms;
    for (const [timer, { due, fn }] of timers) if (time >= due && timers.delete(timer)) fn();
  }
  function draft(text: string) { assert(ui.beginDraft()); assert(ui.completeDraft(text)); }
  function render() { return formatPanel(ui.panel()); }
  return { ui, advance, draft, render, invalidations: () => invalidations, calls: () => [reads, writes] };
}

test("switches one card at a time, wraps, opens numbered list, and gates draft editing in list", () => {
  const r = rig();
  assert.match(r.render(), /Question 1 of 2\nScope decision/);
  assert.doesNotMatch(r.render(), /Priority decision/);
  r.ui.move(-1);
  assert.match(r.render(), /Question 2 of 2\nPriority decision/);
  r.ui.move(1);
  assert.match(r.render(), /Question 1 of 2\nScope decision/);
  r.ui.toggleList();
  assert.match(r.render(), /Questions: 2 pending.*\n1\. Scope decision.*\[selected\]\n2\. Priority decision/);
  assert(!r.ui.beginDraft());
  assert(!r.ui.select(0));
  assert(!r.ui.select(3));
  assert(r.ui.select(2));
  assert.match(r.render(), /Question 2 of 2\nPriority decision/);
  r.ui.close();
});

test("completed drafts follow exact occurrence and independent authorized scope, not label or list index", () => {
  const r = rig();
  r.draft("scope-a-first");
  r.ui.move(1);
  r.draft("scope-a-second");
  r.ui.switchScope(); // different scope includes the same generic Scope decision label
  r.ui.move(1);
  assert.match(r.render(), /Scope decision[\s\S]*Draft \(local only\): empty/);
  r.draft("scope-b-second");
  r.ui.switchScope();
  assert.match(r.render(), /"scope-a-first"/);
  r.ui.move(1);
  assert.match(r.render(), /"scope-a-second"/);
  r.ui.refresh();
  assert.match(r.render(), /"scope-a-first"/);
  r.ui.switchScope();
  r.ui.move(1);
  assert.match(r.render(), /"scope-b-second"/);
  r.ui.close();
});

test("view revocation suppresses list/count, draft, and storage access; stable regrant can restore draft", () => {
  const r = rig();
  r.draft("only-on-authorized-card");
  r.ui.toggleList();
  const before = r.calls();
  r.ui.fixture("grant");
  assert.equal(r.invalidations(), 1);
  assert.match(r.render(), /Questions: unknown\. This is not an empty queue\./);
  assert.doesNotMatch(r.render(), /priority decision|only-on-authorized-card|Questions: [0-9]|No questions in/i);
  assert(!r.ui.select(1));
  assert(!r.ui.beginDraft());
  assert(!r.ui.completeDraft("must not be written"));
  assert.deepEqual(r.calls(), before);
  r.ui.switchScope();
  assert.equal(r.ui.panel().kind, "card", "other scope still independently verified");
  r.ui.switchScope();
  assert.equal(r.ui.panel().kind, "unknown");
  r.ui.fixture("grant");
  assert.match(r.render(), /"only-on-authorized-card"/);
  r.ui.close();
});

test("unknown is distinct from genuinely empty; idle watch has no invented activity, depletion, or ETA", () => {
  const r = rig();
  r.ui.fixture("empty");
  assert.match(r.render(), /No questions in this verified sample scope\./);
  assert.match(r.render(), /Agent activity: unknown[\s\S]*Resources: unknown[\s\S]*ETA: unknown/);
  assert.match(r.render(), /Live Paseo producer verification: pending/);
  r.ui.fixture("inventory");
  assert.match(r.render(), /Questions: unknown/);
  assert.doesNotMatch(r.render(), /No questions in/);
  r.ui.fixture("inventory");
  assert.equal(r.ui.panel().kind, "idle");
  r.advance(5_000);
  assert.equal(r.ui.panel().kind, "unknown");
  r.ui.close();
});

test("owner rotation and retirement/new occurrence never reopen old drafts", () => {
  const r = rig();
  r.draft("old-owner-draft");
  r.ui.fixture("owner");
  assert.match(r.render(), /Draft \(local only\): empty/);
  r.draft("old-occurrence-draft");
  r.ui.fixture("empty");
  r.ui.fixture("empty");
  assert.match(r.render(), /Draft \(local only\): empty/);
  r.ui.close();
});

test("a stale edit cannot switch to a refreshed lease or new scope; completed draft survives fresh view", () => {
  const r = rig();
  r.draft("previous-save");
  const before = r.calls()[1];
  assert(r.ui.beginDraft());
  r.advance(5_000);
  assert.equal(r.invalidations(), 1);
  assert.equal(r.ui.panel().kind, "unknown");
  r.ui.refresh();
  assert(!r.ui.completeDraft("late"));
  assert.match(r.render(), /"previous-save"/);
  assert(r.ui.beginDraft());
  r.ui.move(1);
  assert(!r.ui.completeDraft("wrong card"));
  assert(r.ui.beginDraft());
  r.ui.switchScope();
  assert(!r.ui.completeDraft("wrong destination"));
  assert.equal(r.calls()[1], before);
  r.ui.close();
});

test("cancelling an edit never overwrites the prior draft; rendered input is terminal data", () => {
  const r = rig();
  const text = "\u001b[2J\u009d\u202edemo";
  r.draft(text);
  assert(!r.render().includes("\u001b"));
  assert(!r.render().includes("\u202e"));
  assert.match(r.render(), /\\u001b\[2J\\u009d\\u202edemo/);
  assert(r.ui.beginDraft());
  r.ui.cancelDraft();
  assert(!r.ui.completeDraft("should not override"));
  assert.match(r.render(), /\\u202edemo/);
  r.ui.close();
});

test("real terminal entry supports named controls; draft text never becomes a command", () => {
  const cli = fileURLToPath(new URL("./operator-inbox-cli.mts", import.meta.url));
  const run = spawnSync(process.execPath, [cli, "--plain"], { encoding: "utf8", timeout: 5_000,
    input: "d\nx\nn\nl\n1\ns\ns\nx\nx\ne\nq\n",
  });
  assert.equal(run.status, 0, run.stderr);
  const panels = run.stdout.split("ADE questions | read-only scratch fixture").slice(1);
  assert.match(panels[2], /Draft \(local only\): "x"/);
  assert.match(panels[3], /Question 2 of 2/);
  assert.match(panels[4], /1\. Scope decision/);
  assert.match(panels[6], /Sample Docs.*\n[\s\S]*Draft \(local only\): empty/);
  assert.match(panels[7], /Draft \(local only\): "x"/);
  assert.match(panels[8], /Questions: unknown/);
  assert.doesNotMatch(panels[8], /Draft \(local only\): "x"/);
  assert.match(panels[9], /Draft \(local only\): "x"/);
  assert.match(panels[10], /No questions in this verified sample scope\./);
});
