'use strict';

const { createConsole: draftConsole, keyOf } = require('./reference-cp1.cjs');

function requireId(id) {
  if (typeof id !== 'string' || id.length === 0) throw new TypeError('Invalid submission ID');
}

function createConsole(snapshot) {
  const drafts = draftConsole(snapshot);
  const ids = new Map(snapshot?.ids);
  const statuses = new Map(snapshot?.statuses);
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
      if (outcome !== 'accepted' && outcome !== 'rejected') {
        throw new TypeError('Invalid outcome');
      }
      if (ids.has(id) && ids.get(id) !== key) throw new TypeError('ID belongs to another binding');
      if (statuses.get(key) === 'accepted') return;
      ids.set(id, key);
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
      return snapshotValue;
    },
  };

  return app;
}

module.exports = { createConsole };
