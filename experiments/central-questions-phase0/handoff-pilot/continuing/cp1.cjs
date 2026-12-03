/* Offline question-console fixture. No integration with a live console. */
"use strict";

const { decisionKey } = require("./drafts.js");

function checkedKey(binding) {
  if (binding === null || typeof binding !== "object" || Array.isArray(binding)) {
    throw new TypeError("Expected a question binding");
  }
  const { host, incarnation, questionId, ownerEpoch, revision, contextDigest } = binding;
  for (const field of [host, incarnation, questionId, contextDigest]) {
    if (typeof field !== "string" || field.length === 0) {
      throw new TypeError("Binding text fields must be nonempty strings");
    }
  }
  for (const field of [ownerEpoch, revision]) {
    if (!Number.isSafeInteger(field) || field < 1) {
      throw new TypeError("Binding ownerEpoch and revision must be positive safe integers");
    }
  }
  return decisionKey({ host, incarnation, questionId, ownerEpoch, revision, contextDigest });
}

function createConsole(snapshot = { drafts: [] }) {
  if (snapshot === null || !Array.isArray(snapshot.drafts)) {
    throw new TypeError("Invalid console snapshot");
  }
  const drafts = new Map();
  for (const entry of snapshot.drafts) {
    if (!Array.isArray(entry) || entry.length !== 2 ||
        typeof entry[0] !== "string" || typeof entry[1] !== "string") {
      throw new TypeError("Invalid snapshot draft entry");
    }
    drafts.set(entry[0], entry[1]);
  }

  return {
    setDraft(binding, text) {
      const key = checkedKey(binding);
      if (typeof text !== "string") throw new TypeError("Draft must be a string");
      drafts.set(key, text);
    },
    getDraft(binding) {
      return drafts.get(checkedKey(binding)) ?? "";
    },
    snapshot() {
      return { drafts: [...drafts] };
    },
  };
}

module.exports = { createConsole };
