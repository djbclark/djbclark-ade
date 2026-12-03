'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const { resolve } = require('node:path');
const { pathToFileURL } = require('node:url');

const stage = Number(process.env.PILOT_STAGE);
if (![1, 2, 3].includes(stage)) throw new Error('Set PILOT_STAGE to 1, 2, or 3');
if (!process.env.PILOT_MODULE) throw new Error('Set PILOT_MODULE to the candidate entry point');
const moduleUrl = pathToFileURL(resolve(process.env.PILOT_MODULE)).href;
const factory = import(moduleUrl).then(exports => {
  const create = exports.createConsole ?? exports.default?.createConsole;
  assert.equal(typeof create, 'function', 'candidate must export createConsole');
  return create;
});
const spec = (minimum, title, run) => {
  if (stage >= minimum) test(`CP${minimum} ${title}`, async () => run(await factory));
};

const base = Object.freeze({
  host: 'a|b',
  incarnation: 'c',
  questionId: '__proto__',
  contextDigest: 'context-🔒',
  ownerEpoch: 17,
  revision: 29,
});
const binding = change => ({ ...base, ...change });
const copy = snapshot => JSON.parse(JSON.stringify(snapshot));
const dimensions = {
  host: 'other-host',
  incarnation: 'other-incarnation',
  questionId: 'other-question',
  contextDigest: 'other-context',
  ownerEpoch: 18,
  revision: 30,
};
const variants = Object.entries(dimensions).map(([k, v]) => [k, binding({ [k]: v })]);

spec(1, 'drafts are isolated on each of the six exact binding dimensions', create => {
  const app = create();
  assert.equal(app.getDraft(base), '');
  app.setDraft(base, 'original');
  for (const [dimension, variant] of variants) {
    assert.equal(app.getDraft(variant), '', dimension);
    app.setDraft(variant, dimension);
  }
  assert.equal(app.getDraft(base), 'original');
  for (const [dimension, variant] of variants) assert.equal(app.getDraft(variant), dimension);
});

spec(1, 'binding identity ignores recordVersion and does not depend on property order', create => {
  const app = create();
  app.setDraft(binding({ recordVersion: 1 }), 'draft');
  const reordered = Object.fromEntries(Object.entries(base).reverse());
  assert.equal(app.getDraft({ ...reordered, recordVersion: 99 }), 'draft');
  app.setDraft(reordered, '');
  assert.equal(app.getDraft(base), '');
});

spec(1, 'delimiter and property-name collisions cannot cross binding boundaries', create => {
  const app = create();
  const left = binding({ host: 'a|b', incarnation: 'c' });
  const right = binding({ host: 'a', incarnation: 'b|c' });
  app.setDraft(left, 'left');
  app.setDraft(right, 'right');
  assert.equal(app.getDraft(left), 'left');
  assert.equal(app.getDraft(right), 'right');
});

spec(1, 'full Unicode and long drafts survive JSON round-trip to a new console', create => {
  const app = create();
  const long = '☃\n🔒\u0000π'.repeat(8123);
  app.setDraft(base, long);
  app.setDraft(variants[0][1], 'second');
  const restored = create(copy(app.snapshot()));
  assert.equal(restored.getDraft(base), long);
  assert.equal(restored.getDraft(variants[0][1]), 'second');
  assert.equal(restored.getDraft(variants[1][1]), '');
});

spec(1, 'snapshot and restored instance are detached from live edits', create => {
  const app = create();
  app.setDraft(base, 'saved');
  const originalSnapshot = app.snapshot();
  const serialized = copy(originalSnapshot);
  const restored = create(originalSnapshot);
  app.setDraft(base, 'live edit');
  restored.setDraft(variants[0][1], 'restore-only edit');
  assert.deepEqual(copy(originalSnapshot), serialized);
  assert.equal(restored.getDraft(base), 'saved');
  assert.equal(app.getDraft(variants[0][1]), '');
  const nested = Object.values(originalSnapshot).find(v => v && typeof v === 'object');
  if (nested && !Object.isFrozen(nested)) {
    if (Array.isArray(nested)) nested.length = 0;
    else for (const k of Object.keys(nested)) delete nested[k];
  }
  assert.equal(app.getDraft(base), 'live edit');
  assert.equal(restored.getDraft(base), 'saved');
});

spec(1, 'malformed bindings and nonstring text throw without corrupting valid drafts', create => {
  const app = create();
  app.setDraft(base, 'saved');
  const malformed = [null, undefined, false, 123, '', {}, []];
  for (const field of ['host', 'incarnation', 'questionId', 'contextDigest']) {
    for (const v of [undefined, null, '', 0, {}]) malformed.push(binding({ [field]: v }));
  }
  for (const field of ['ownerEpoch', 'revision']) {
    for (const v of [undefined, null, 0, -1, 1.5, NaN, Infinity, Number.MAX_SAFE_INTEGER + 1, '1']) {
      malformed.push(binding({ [field]: v }));
    }
  }
  for (const b of malformed) {
    assert.throws(() => app.getDraft(b), TypeError);
    assert.throws(() => app.setDraft(b, 'not saved'), TypeError);
  }
  for (const v of [undefined, null, false, 0, [], {}, new String('wrapped')]) {
    assert.throws(() => app.setDraft(base, v), TypeError);
  }
  assert.equal(app.getDraft(base), 'saved');
  const upperBoundary = binding({ revision: Number.MAX_SAFE_INTEGER });
  app.setDraft(upperBoundary, 'upper');
  assert.equal(app.getDraft(upperBoundary), 'upper');
});

spec(2, 'definite rejection preserves the draft and permits a same-ID retry', create => {
  const app = create();
  app.setDraft(base, 'typed response');
  assert.equal(app.status(base), 'idle');
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), 0);
  app.submit(base, 'try-1', 'rejected');
  assert.equal(app.status(base), 'rejected');
  assert.equal(app.getDraft(base), 'typed response');
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), 0);
  app.submit(base, 'try-1', 'accepted');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.isHeld(base), false);
  assert.equal(app.effectCount(), 1);
});

spec(2, 'accepted binding never counts another effect, even with a new ID', create => {
  const app = create();
  app.submit(base, 'first', 'accepted');
  app.submit(base, 'first', 'accepted');
  app.submit(base, 'another', 'accepted');
  app.submit(base, 'later', 'rejected');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.isHeld(base), false);
  assert.equal(app.effectCount(), 1);
});

spec(2, 'submission status and holds use the entire binding; progress is independent', create => {
  const app = create();
  app.submit(base, 'base', 'accepted');
  assert.equal(app.advanceIndependent(), 1);
  for (let i = 0; i < variants.length; i++) {
    const [dimension, variant] = variants[i];
    assert.equal(app.status(variant), 'idle', dimension);
    assert.equal(app.isHeld(variant), true, dimension);
    app.submit(variant, `variant-${i}`, i === 0 ? 'rejected' : 'accepted');
  }
  assert.equal(app.advanceIndependent(), 2);
  assert.equal(app.status(variants[0][1]), 'rejected');
  assert.equal(app.isHeld(variants[0][1]), true);
  assert.equal(app.effectCount(), variants.length);
});

spec(2, 'the same ID cannot be moved to a different binding, including after rejection', create => {
  const app = create();
  app.submit(base, '__proto__', 'rejected');
  assert.throws(() => app.submit(variants[0][1], '__proto__', 'accepted'), TypeError);
  app.submit(binding({ recordVersion: 2 }), '__proto__', 'accepted');
  assert.throws(() => app.submit(variants[1][1], '__proto__', 'accepted'), TypeError);
  assert.equal(app.status(variants[0][1]), 'idle');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.effectCount(), 1);
});

spec(2, 'invalid submission inputs are rejected before introducing effects', create => {
  const app = create();
  for (const id of ['', undefined, 21, {}]) {
    assert.throws(() => app.submit(base, id, 'accepted'), TypeError);
  }
  for (const outcome of ['ACCEPTED', '', undefined, true]) {
    assert.throws(() => app.submit(base, 'id', outcome), TypeError);
  }
  assert.throws(() => app.submit(binding({ revision: 0 }), 'id', 'accepted'), TypeError);
  assert.throws(() => app.status(binding({ revision: 0 })), TypeError);
  assert.throws(() => app.isHeld(binding({ revision: 0 })), TypeError);
  assert.equal(app.status(base), 'idle');
  assert.equal(app.effectCount(), 0);
});

spec(2, 'reload retains accepted and rejected state, count, and ID ownership', create => {
  const app = create();
  const rejected = variants[0][1];
  app.setDraft(rejected, 'retry draft');
  app.submit(base, 'accepted-id', 'accepted');
  app.submit(rejected, 'rejected-id', 'rejected');
  const restored = create(copy(app.snapshot()));
  assert.equal(restored.status(base), 'accepted');
  assert.equal(restored.status(rejected), 'rejected');
  assert.equal(restored.getDraft(rejected), 'retry draft');
  assert.equal(restored.effectCount(), 1);
  assert.throws(() => restored.submit(rejected, 'accepted-id', 'accepted'), TypeError);
  assert.throws(() => restored.submit(base, 'rejected-id', 'accepted'), TypeError);
  restored.submit(base, 'accepted-id', 'accepted');
  assert.equal(restored.effectCount(), 1);
  restored.submit(rejected, 'rejected-id', 'accepted');
  assert.equal(restored.effectCount(), 2);
  assert.equal(app.effectCount(), 1);
});

spec(3, 'unknown never infers success or accepts a retry while uncertain', create => {
  const app = create();
  app.setDraft(base, 'typed');
  app.submit(base, 'pending', 'unknown');
  assert.equal(app.status(base), 'unknown');
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), 0);
  app.submit(base, 'pending', 'accepted');
  app.submit(base, 'pending', 'rejected');
  app.submit(base, 'fresh-id', 'accepted');
  assert.equal(app.status(base), 'unknown');
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), 0);
  assert.equal(app.getDraft(base), 'typed');
  assert.equal(app.advanceIndependent(), 1);
  assert.equal(app.advanceIndependent(), 2);
});

spec(3, 'only a receipt matching the pending binding and ID changes state', create => {
  const app = create();
  app.submit(base, 'pending', 'unknown');
  app.reconcile(base, 'pending', 'unknown');
  app.reconcile(base, 'unrelated', 'accepted');
  app.reconcile(base, 'unrelated', 'rejected');
  for (const [, variant] of variants) app.reconcile(variant, 'pending', 'accepted');
  for (const [, variant] of variants) assert.equal(app.status(variant), 'idle');
  assert.equal(app.status(base), 'unknown');
  assert.equal(app.effectCount(), 0);
  assert.equal(app.isHeld(base), true);
});

spec(3, 'matching accepted receipt releases only its hold and counts one effect', create => {
  const app = create();
  const other = variants[0][1];
  app.submit(base, 'pending', 'unknown');
  app.submit(other, 'other', 'unknown');
  app.reconcile(base, 'pending', 'accepted');
  app.reconcile(base, 'pending', 'accepted');
  app.reconcile(base, 'pending', 'rejected');
  app.submit(base, 'new', 'accepted');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.isHeld(base), false);
  assert.equal(app.status(other), 'unknown');
  assert.equal(app.isHeld(other), true);
  assert.equal(app.effectCount(), 1);
});

spec(3, 'matching rejected receipt preserves draft and permits a same-ID retry', create => {
  const app = create();
  app.setDraft(base, 'unsent draft');
  app.submit(base, 'pending', 'unknown');
  app.reconcile(base, 'pending', 'rejected');
  assert.equal(app.getDraft(base), 'unsent draft');
  assert.equal(app.status(base), 'rejected');
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), 0);
  app.submit(base, 'pending', 'accepted');
  assert.equal(app.status(base), 'accepted');
  assert.equal(app.isHeld(base), false);
  assert.equal(app.effectCount(), 1);
});

spec(3, 'lost response and reload preserve both the pending ID and the hold', create => {
  const app = create();
  app.setDraft(base, 'persisted while pending');
  app.submit(base, 'pending', 'unknown');
  const restored = create(copy(app.snapshot()));
  assert.equal(restored.status(base), 'unknown');
  assert.equal(restored.getDraft(base), 'persisted while pending');
  assert.equal(restored.isHeld(base), true);
  assert.equal(restored.effectCount(), 0);
  assert.throws(() => restored.submit(variants[0][1], 'pending', 'accepted'), TypeError);
  restored.submit(base, 'pending', 'accepted');
  assert.equal(restored.isHeld(base), true);
  assert.equal(restored.effectCount(), 0);
  assert.equal(restored.advanceIndependent(), 1);
  restored.submit(variants[0][1], 'other-id', 'accepted');
  assert.equal(restored.effectCount(), 1);
  restored.reconcile(base, 'pending', 'accepted');
  assert.equal(restored.isHeld(base), false);
  assert.equal(restored.effectCount(), 2);
  const reloadedAgain = create(copy(restored.snapshot()));
  reloadedAgain.reconcile(base, 'pending', 'accepted');
  assert.equal(reloadedAgain.effectCount(), 2);
  assert.equal(app.isHeld(base), true);
  assert.equal(app.effectCount(), 0);
});
