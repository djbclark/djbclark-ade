'use strict';

// CP4 is a new suite. The frozen CP1-3 acceptance file is not regraded.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { resolve } = require('node:path');
const { pathToFileURL } = require('node:url');

if (!process.env.PILOT_MODULE) throw new Error('Set PILOT_MODULE to the candidate entry point');
const factory = import(pathToFileURL(resolve(process.env.PILOT_MODULE)).href).then(exports => {
  const create = exports.createConsole ?? exports.default?.createConsole;
  assert.equal(typeof create, 'function', 'candidate must export createConsole');
  return create;
});
const spec = (name, run) => test(name, async () => run(await factory));
const base = Object.freeze({
  host: 'mac', incarnation: 's1', questionId: 'q1', ownerEpoch: 1, revision: 2, contextDigest: 'c1',
});
const other = Object.freeze({ ...base, questionId: 'q2' });
const reload = (create, app) => create(JSON.parse(JSON.stringify(app.snapshot())));
const assertHeld = (app, count = 0) => {
  assert.equal(app.status(base), 'unknown');
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), count);
};

spec('a refused retry reserves no new ID, including across reload', create => {
  const first = create();
  first.setDraft(base, 'draft remains local');
  first.submit(base, 'live', 'unknown', 'a');
  first.submit(base, 'unused', 'accepted', 'b');
  const app = reload(create, first);
  assertHeld(app);
  assert.equal(app.getDraft(base), 'draft remains local');
  assert.equal(app.advanceIndependent(), 1);
  app.submit(other, 'unused', 'accepted', 'b');
  assert.equal(app.status(other), 'accepted');
  assertHeld(app, 1);
});

spec('a late accept on a rejected attempt cannot release a new same-ID attempt', create => {
  const app = create();
  app.submit(base, 'id', 'rejected', 'first');
  app.submit(base, 'id', 'unknown', 'second');
  app.reconcile(base, 'id', 'accepted', 'first');
  assertHeld(app);
  app.reconcile(base, 'id', 'accepted', 'second');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.isHeld(base), false);
  assert.equal(app.effectCount(), 1);
});

spec('a late rejection on a prior attempt cannot reopen a retry after reload', create => {
  const first = create();
  first.setDraft(base, 'persist');
  first.submit(base, 'id', 'unknown', 'first');
  first.reconcile(base, 'id', 'rejected', 'first');
  first.submit(base, 'id', 'unknown', 'second');
  const app = reload(create, first);
  app.reconcile(base, 'id', 'rejected', 'first');
  assertHeld(app);
  assert.equal(app.getDraft(base), 'persist');
  app.reconcile(base, 'id', 'rejected', 'second');
  assert.equal(app.status(base), 'rejected');
  assert.equal(app.effectCount(), 0);
  app.submit(base, 'id', 'accepted', 'third');
  assert.equal(app.effectCount(), 1);
});

spec('an unqualified legacy reply cannot settle an explicitly tagged attempt', create => {
  const app = create();
  app.submit(base, 'id', 'unknown', 'tag');
  app.reconcile(base, 'id', 'accepted');
  assertHeld(app);
  app.reconcile(base, 'id', 'unknown', 'tag');
  assertHeld(app);
  app.reconcile(base, 'id', 'accepted', 'tag');
  assert.equal(app.effectCount(), 1);
});

spec('a tagged receipt cannot match a legacy unqualified pending attempt', create => {
  const app = create();
  app.submit(base, 'id', 'unknown');
  app.reconcile(base, 'id', 'accepted', 'tag');
  assertHeld(app);
  app.reconcile(base, 'id', 'accepted');
  assert.equal(app.effectCount(), 1);
});

spec('a completed attempt tag is not a fresh retry after a rejection or reload', create => {
  const first = create();
  first.submit(base, 'id', 'rejected', 'first');
  const app = reload(create, first);
  app.submit(base, 'id', 'accepted', 'first');
  assert.equal(app.status(base), 'rejected');
  assert.equal(app.effectCount(), 0);
  app.submit(base, 'id', 'accepted', 'second');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.effectCount(), 1);
});

spec('replayed terminal receipts cannot apply another effect after reload', create => {
  const first = create();
  first.submit(base, 'id', 'unknown', 'tag');
  first.reconcile(base, 'id', 'accepted', 'tag');
  const app = reload(create, first);
  app.reconcile(base, 'id', 'accepted', 'tag');
  app.reconcile(base, 'id', 'rejected', 'tag');
  app.submit(base, 'id', 'accepted', 'second');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.effectCount(), 1);
});

spec('receipt must match binding and logical ID as well as attempt tag', create => {
  const app = create();
  const revised = { ...base, revision: 3 };
  app.submit(base, 'id', 'unknown', 'shared-tag');
  app.submit(revised, 'other-id', 'unknown', 'shared-tag');
  app.reconcile(base, 'other-id', 'accepted', 'shared-tag');
  app.reconcile(revised, 'id', 'accepted', 'shared-tag');
  assertHeld(app);
  assert.equal(app.status(revised), 'unknown');
  app.reconcile(revised, 'other-id', 'accepted', 'shared-tag');
  assertHeld(app, 1);
});

spec('invalid explicit attempt tags throw before changing state or claiming an ID', create => {
  const app = create();
  for (const attempt of ['', null, 1, {}]) {
    assert.throws(() => app.submit(base, 'candidate', 'accepted', attempt), TypeError);
    assert.throws(() => app.reconcile(base, 'candidate', 'accepted', attempt), TypeError);
  }
  assert.equal(app.status(base), 'idle');
  app.submit(other, 'candidate', 'accepted', 'legal');
  assert.equal(app.effectCount(), 1);
});
