'use strict';

const { createConsole: draftConsole, keyOf } = require('./reference-cp1.cjs');

function requireId(id) {
  if (typeof id !== 'string' || id.length === 0) throw new TypeError('Invalid submission ID');
}

function requireOutcome(outcome, name) {
  if (outcome !== 'accepted' && outcome !== 'rejected' && outcome !== 'unknown') {
    throw new TypeError(`Invalid ${name}`);
  }
}

function createConsole(snapshot) {
  const drafts = draftConsole(snapshot);
  const ids = new Map(snapshot?.ids);
  const statuses = new Map(snapshot?.statuses);
  const pending = new Map(snapshot?.pending);
  let effects = snapshot?.effects ?? 0;
  let independentSteps = snapshot?.independentSteps ?? 0;

  function resolve(key, outcome) {
    statuses.set(key, outcome);
    if (outcome === 'accepted') effects++;
  }

  const app = {
    ...drafts,
    submit(binding, id, outcome) {
      const key = keyOf(binding);
      requireId(id);
      requireOutcome(outcome, 'outcome');
      if (ids.has(id) && ids.get(id) !== key) throw new TypeError('ID belongs to another binding');
      const status = statuses.get(key);
      if (status === 'accepted' || status === 'unknown') return;
      ids.set(id, key);
      if (outcome === 'unknown') pending.set(key, id);
      resolve(key, outcome);
    },
    reconcile(binding, id, receipt) {
      const key = keyOf(binding);
      requireId(id);
      requireOutcome(receipt, 'receipt');
      if (receipt === 'unknown' || statuses.get(key) !== 'unknown' || pending.get(key) !== id) return;
      pending.delete(key);
      resolve(key, receipt);
    },
    status(binding) {
      return statuses.get(keyOf(binding)) ?? 'idle';
    },
    effectCount() {
      return effects;
    },
    advanceIndependent() {
      return ++independentSteps;
    },
    isHeld(binding) {
      return statuses.get(keyOf(binding)) !== 'accepted';
    },
    snapshot() {
      const snapshotValue = {
        ...drafts.snapshot(),
        ids: [...ids],
        statuses: [...statuses],
        pending: [...pending],
        effects,
        independentSteps,
      };
      return snapshotValue;
    },
  };

  return app;
}

module.exports = { createConsole };
