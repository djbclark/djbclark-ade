"use strict";
// Fictional snapshots only; no filesystem, timers, network, or Paseo adapter.
const { makeProjection, FRESH_MS } = require("./projection.cjs");
let now = 100_000;
const reader = makeProjection([{ host: "mac", epoch: "a" }, { host: "vm", epoch: "b" }], () => now);
const packet = (source, frame) => reader.accept(source, Buffer.from(JSON.stringify({
  version: 1, type: "snapshot", sequence: 1, observedAt: now,
  status: "idle", eta: null, resource: "none", questions: [], ...frame,
})));
packet("mac", { host: "mac", epoch: "a", status: "working", eta: { minMinutes: 2, maxMinutes: 7 },
  questions: [{ kind: "question", label: "scope", incarnation: "a".repeat(64),
    questionId: "b".repeat(64), ownerEpoch: 1, revision: 2, contextDigest: "c".repeat(64) }] });
packet("vm", { host: "vm", epoch: "b", resource: "depleted" });
function report() {
  return ["mac", "vm"].map(host => reader.view(host)).map(v => ({
    host: v.host, questions: v.questions?.map(q => q.label) ?? null, status: v.status,
    eta: v.eta, resource: v.resource, freshness: v.freshness,
  }));
}
console.log(JSON.stringify({ current: report(), expired: (now += FRESH_MS, report()) }, null, 2));
