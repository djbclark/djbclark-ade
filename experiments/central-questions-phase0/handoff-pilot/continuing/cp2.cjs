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

function isOutcome(value) {
  return value === "accepted" || value === "rejected";
}

function restoreEntries(entries, isValue, label) {
  if (!Array.isArray(entries)) throw new TypeError("Invalid snapshot " + label);
  const result = new Map();
  for (const entry of entries) {
    if (!Array.isArray(entry) || entry.length !== 2 ||
        typeof entry[0] !== "string" || !isValue(entry[1])) {
      throw new TypeError("Invalid snapshot " + label + " entry");
    }
    result.set(entry[0], entry[1]);
  }
  return result;
}

function createConsole(snapshot = { drafts: [] }) {
  if (snapshot === null || typeof snapshot !== "object") {
    throw new TypeError("Invalid console snapshot");
  }
  // The first checkpoint stored only drafts. Missing submission state starts empty.
  const { drafts: draftEntries, statuses = [], ids = [], independentSteps: savedSteps = 0 } = snapshot;
  const isString = value => typeof value === "string";
  const drafts = restoreEntries(draftEntries, isString, "drafts");
  const statusByKey = restoreEntries(statuses, isOutcome, "statuses");
  const keyById = restoreEntries(ids, isString, "ids");
  if (!Number.isSafeInteger(savedSteps) || savedSteps < 0) {
    throw new TypeError("Invalid snapshot independent step count");
  }
  let independentSteps = savedSteps;
  // An accepted binding is terminal and records exactly one simulated effect.
  let effects = 0;
  for (const status of statusByKey.values()) if (status === "accepted") effects++;

  return {
    setDraft(binding, text) {
      const key = checkedKey(binding);
      if (typeof text !== "string") throw new TypeError("Draft must be a string");
      drafts.set(key, text);
    },
    getDraft(binding) {
      return drafts.get(checkedKey(binding)) ?? "";
    },
    submit(binding, id, outcome) {
      const key = checkedKey(binding);
      if (typeof id !== "string" || id.length === 0 || !isOutcome(outcome)) {
        throw new TypeError("Submit requires a nonempty string id and an accepted or rejected outcome");
      }
      if (keyById.has(id) && keyById.get(id) !== key) {
        throw new TypeError("Submission id belongs to a different binding");
      }
      keyById.set(id, key);
      if (statusByKey.get(key) === "accepted") return "accepted";
      statusByKey.set(key, outcome);
      if (outcome === "accepted") effects++;
      return outcome;
    },
    status(binding) {
      return statusByKey.get(checkedKey(binding)) ?? "idle";
    },
    effectCount() {
      return effects;
    },
    advanceIndependent() {
      return ++independentSteps;
    },
    isHeld(binding) {
      return statusByKey.get(checkedKey(binding)) !== "accepted";
    },
    snapshot() {
      return {
        drafts: [...drafts],
        statuses: [...statusByKey],
        ids: [...keyById],
        independentSteps,
      };
    },
  };
}

module.exports = { createConsole };
