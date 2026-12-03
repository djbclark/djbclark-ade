"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { decisionKey, restoreDraft, saveDraft } = require("./drafts.js");

const question = Object.freeze({ host:"h", incarnation:"s", questionId:"q", ownerEpoch:1, revision:1, contextDigest:"ctx", recordVersion:1 });
function store(rows = []) {
  const data = new Map(rows);
  return { rows:()=>Array.from(data), setItem:(key,val)=>data.set(key,val), getItem:key=>data.get(key) ?? null };
}
test("draft survives switching workspaces and restoring the same browser storage", () => {
  const second = {...question,incarnation:"other-workspace-session"}, s = store();
  saveDraft(s,question,"draft A"); saveDraft(s,second,"draft B");
  const reopened = store(JSON.parse(JSON.stringify(s.rows())));
  assert.equal(restoreDraft(reopened,second),"draft B");
  assert.equal(restoreDraft(reopened,question),"draft A");
});
test("status-only refresh keeps the draft; changed decision bindings never inherit it", () => {
  const s = store(); saveDraft(s,question,"tentative");
  assert.equal(restoreDraft(s,{...question,recordVersion:5}),"tentative");
  for (const delta of [{host:"h2"},{incarnation:"s2"},{questionId:"q2"},{ownerEpoch:2},{revision:2},{contextDigest:"ctx2"}])
    assert.equal(restoreDraft(s,{...question,...delta}),"");
});
test("tuple encoding does not collide on separator characters", () => {
  assert.notEqual(decisionKey({...question,host:"h:s",incarnation:"t"}), decisionKey({...question,incarnation:"s:t"}));
});
