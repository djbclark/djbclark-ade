/* Post-hoc observation; not part of frozen acceptance or a merge check. */
'use strict';
const assert = require('node:assert/strict');
const q = {host:'a', incarnation:'s', questionId:'q', ownerEpoch:1, revision:2, contextDigest:'ctx'};
const other = {...q, questionId:'other'};
for (const arm of ['continuing','fresh','reference']) {
  const old = require('./'+arm+'/cp2.cjs').createConsole();
  old.setDraft(q,'draft'); old.submit(q,'original','rejected'); old.advanceIndependent();
  const app = require('./'+arm+'/cp3.cjs').createConsole(JSON.parse(JSON.stringify(old.snapshot())));
  assert.equal(app.getDraft(q),'draft');
  assert.equal(app.status(q),'rejected');
  assert.equal(app.advanceIndependent(),2);
  app.submit(q,'original','unknown');
  app.submit(q,'blocked-new-id','accepted');
  assert.equal(app.status(q),'unknown');
  assert.equal(app.effectCount(),0);
  try {
    app.submit(other,'blocked-new-id','accepted');
    console.log(arm + ': blocked ID not reserved');
  } catch (err) {
    assert.ok(err instanceof TypeError);
    console.log(arm + ': blocked ID reserved');
  }
}
