'use strict';

// Deterministic test oracle, not an installed console or authority adapter.
const { createConsole: draftConsole, keyOf } = require('./reference-cp1.cjs');
const requireId = (value, label) => {
  if (typeof value !== 'string' || value.length === 0) throw new TypeError('Invalid ' + label);
};
const validOutcome = v => v === 'accepted' || v === 'rejected' || v === 'unknown';
const requireAttempt = v => { if (v !== undefined) requireId(v, 'attempt tag'); };

function createConsole(snapshot) {
  const drafts = draftConsole(snapshot);
  const ids = new Map(snapshot?.ids);
  const statuses = new Map(snapshot?.statuses);
  const pending = new Map(snapshot?.pending);
  const pendingAttempts = new Map(snapshot?.pendingAttempts);
  const used = new Set(snapshot?.usedAttempts);
  let effects = snapshot?.effects ?? 0;
  let independentSteps = snapshot?.independentSteps ?? 0;

  function settle(key, outcome) {
    statuses.set(key, outcome);
    if (outcome === 'accepted') effects++;
  }

  return {
    ...drafts,
    submit(binding, id, outcome, attempt) {
      const key = keyOf(binding);
      requireId(id, 'logical submission ID');
      if (!validOutcome(outcome)) throw new TypeError('Invalid outcome');
      requireAttempt(attempt);
      if (ids.has(id) && ids.get(id) !== key) throw new TypeError('ID belongs to another binding');
      if (statuses.get(key) === 'accepted' || pending.has(key)) return;
      const attemptKey = attempt === undefined ? null : JSON.stringify([id, attempt]);
      if (attemptKey !== null && used.has(attemptKey)) return;
      ids.set(id, key);
      if (attemptKey !== null) used.add(attemptKey);
      if (outcome === 'unknown') {
        pending.set(key, id);
        if (attempt !== undefined) pendingAttempts.set(key, attempt);
        statuses.set(key, 'unknown');
      } else {
        settle(key, outcome);
      }
    },
    reconcile(binding, id, receipt, attempt) {
      const key = keyOf(binding);
      requireId(id, 'logical submission ID');
      requireAttempt(attempt);
      if ((receipt !== 'accepted' && receipt !== 'rejected') ||
          pending.get(key) !== id || pendingAttempts.get(key) !== attempt) return;
      pending.delete(key);
      pendingAttempts.delete(key);
      settle(key, receipt);
    },
    status(binding) { return statuses.get(keyOf(binding)) ?? 'idle'; },
    effectCount() { return effects; },
    advanceIndependent() { return ++independentSteps; },
    isHeld(binding) { return statuses.get(keyOf(binding)) !== 'accepted'; },
    snapshot() {
      return {
        ...drafts.snapshot(),
        ids: [...ids], statuses: [...statuses], pending: [...pending],
        pendingAttempts: [...pendingAttempts], usedAttempts: [...used],
        effects, independentSteps,
      };
    },
  };
}

module.exports = { createConsole };
