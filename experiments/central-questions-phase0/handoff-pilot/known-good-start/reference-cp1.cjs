'use strict';

function keyOf(binding) {
  if (binding === null || typeof binding !== 'object') throw new TypeError('Invalid binding');
  const { host, incarnation, questionId, contextDigest, ownerEpoch, revision } = binding;
  const strings = [host, incarnation, questionId, contextDigest];
  const integers = [ownerEpoch, revision];
  if (strings.some(v => typeof v !== 'string' || v.length === 0) ||
      integers.some(v => !Number.isSafeInteger(v) || v < 1)) {
    throw new TypeError('Invalid binding');
  }
  return JSON.stringify([...strings, ...integers]);
}

function createConsole(snapshot) {
  const drafts = new Map(snapshot?.drafts);
  return {
    setDraft(binding, text) {
      const key = keyOf(binding);
      if (typeof text !== 'string') throw new TypeError('Invalid draft text');
      drafts.set(key, text);
    },
    getDraft(binding) {
      return drafts.get(keyOf(binding)) ?? '';
    },
    snapshot() {
      return { drafts: [...drafts] };
    },
  };
}

module.exports = { createConsole, keyOf };
