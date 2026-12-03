'use strict';

const { createConsole: draftConsole, keyOf } = require('./reference-cp1.cjs');

function requireId(id) {
  if (typeof id !== 'string' || id.length === 0) throw new TypeError('Invalid submission ID');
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
      if (outcome !== 'accepted' && outcome !== 'rejected' &&
          outcome !== 'unknown') {
        throw new TypeError('Invalid outcome');
      }
      if (ids.has(id) && ids.get(id) !== key) throw new TypeError('ID belongs to another binding');
      if (statuses.get(key) === 'accepted' || pending.has(key)) return;
      ids.set(id, key);
      if (outcome === 'unknown') {
        pending.set(key, id);
        statuses.set(key, 'unknown');
        return;
      }
      resolve(key, outcome);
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
        effects,
        independentSteps,
      };
      snapshotValue.pending = [...pending];
      return snapshotValue;
    },
  };

  app.reconcile = (binding, id, receipt) => {
    const key = keyOf(binding);
    requireId(id);
    if ((receipt !== 'accepted' && receipt !== 'rejected') || pending.get(key) !== id) return;
    pending.delete(key);
    resolve(key, receipt);
  };
  return app;
}

module.exports = { createConsole };
