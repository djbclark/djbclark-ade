/* Offline fixture helper. No API for submitting answers or invoking tools. */
"use strict";
function decisionKey({ host, incarnation, questionId, ownerEpoch, revision, contextDigest }) {
  // JSON tuple, not a delimiter-joined string. recordVersion is deliberately excluded.
  return JSON.stringify([host, incarnation, questionId, ownerEpoch, revision, contextDigest]);
}
function restoreDraft(storage, question) {
  return storage.getItem("ade-fixture:draft:" + decisionKey(question)) ?? "";
}
function saveDraft(storage, question, value) {
  storage.setItem("ade-fixture:draft:" + decisionKey(question), value);
}
if (typeof module !== "undefined") module.exports = { decisionKey, restoreDraft, saveDraft };
