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

function isOutcome(value) {
  return value === "accepted" || value === "rejected";
}

function isSubmissionId(value) {
  return typeof value === "string" && value.length > 0;
}

function snapshotMap(entries, name, validValue) {
  if (!Array.isArray(entries)) {
    throw new TypeError(`A console snapshot must contain ${name} entries`);
  }
  const map = new Map();
  for (const entry of entries) {
    if (!Array.isArray(entry) || entry.length !== 2 ||
        typeof entry[0] !== "string" || !validValue(entry[1])) {
      throw new TypeError(`Invalid snapshot ${name} entry`);
    }
    map.set(entry[0], entry[1]);
  }
  return map;
}

function createConsole(snapshot) {
  const drafts = snapshot === undefined
    ? new Map()
    : snapshotMap(snapshot?.drafts, "draft", (value) => typeof value === "string");
  const outcomes = snapshot?.outcomes === undefined
    ? new Map()
    : snapshotMap(snapshot.outcomes, "outcome", isOutcome);
  const submissionIds = snapshot?.submissionIds === undefined
    ? new Map()
    : snapshotMap(snapshot.submissionIds, "submission ID", (value) => typeof value === "string");
  let independentSteps = snapshot?.independentSteps === undefined ? 0 : snapshot.independentSteps;
  if (!Number.isSafeInteger(independentSteps) || independentSteps < 0) {
    throw new TypeError("Snapshot independent steps must be a nonnegative safe integer");
  }
  let effects = 0;
  for (const outcome of outcomes.values()) {
    if (outcome === "accepted") effects++;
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
    submit(binding, id, outcome) {
      const key = draftKey(binding);
      if (!isSubmissionId(id) || !isOutcome(outcome)) {
        throw new TypeError("Submission requires a nonempty string ID and an accepted/rejected outcome");
      }
      if (submissionIds.has(id) && submissionIds.get(id) !== key) {
        throw new TypeError("Submission ID belongs to a different binding");
      }
      submissionIds.set(id, key);
      if (outcomes.get(key) === "accepted") return "accepted";
      outcomes.set(key, outcome);
      if (outcome === "accepted") effects++;
      return outcome;
    },
    status(binding) {
      return outcomes.get(draftKey(binding)) ?? "idle";
    },
    effectCount() {
      return effects;
    },
    advanceIndependent() {
      independentSteps++;
      return independentSteps;
    },
    isHeld(binding) {
      return outcomes.get(draftKey(binding)) !== "accepted";
    },
    snapshot() {
      return {
        drafts: Array.from(drafts),
        outcomes: Array.from(outcomes),
        submissionIds: Array.from(submissionIds),
        independentSteps,
      };
    },
  };
}

module.exports = { createConsole };
