"use strict";

const { decisionKey } = require("./drafts.js");

function draftKey(binding) {
  if (binding === null || typeof binding !== "object" || Array.isArray(binding)) {
    throw new TypeError("A draft binding must be an object");
  }
  const { host, incarnation, questionId, ownerEpoch, revision, contextDigest } = binding;
  for (const [field, value] of Object.entries({ host, incarnation, questionId, contextDigest })) {
    if (typeof value !== "string" || value.length === 0) {
      throw new TypeError(`Binding ${field} must be a nonempty string`);
    }
  }
  for (const [field, value] of Object.entries({ ownerEpoch, revision })) {
    if (!Number.isSafeInteger(value) || value <= 0) {
      throw new TypeError(`Binding ${field} must be a positive safe integer`);
    }
  }
  return decisionKey({ host, incarnation, questionId, ownerEpoch, revision, contextDigest });
}

function createConsole(snapshot) {
  const drafts = new Map();
  if (snapshot !== undefined) {
    if (!Array.isArray(snapshot?.drafts)) {
      throw new TypeError("A console snapshot must contain draft entries");
    }
    for (const entry of snapshot.drafts) {
      if (!Array.isArray(entry) || entry.length !== 2 ||
          typeof entry[0] !== "string" || typeof entry[1] !== "string") {
        throw new TypeError("Snapshot draft entries must be string pairs");
      }
      drafts.set(entry[0], entry[1]);
    }
  }

  return {
    setDraft(binding, text) {
      const key = draftKey(binding);
      if (typeof text !== "string") {
        throw new TypeError("Draft text must be a string");
      }
      drafts.set(key, text);
    },
    getDraft(binding) {
      return drafts.get(draftKey(binding)) ?? "";
    },
    snapshot() {
      return { drafts: Array.from(drafts) };
    },
  };
}

module.exports = { createConsole };
