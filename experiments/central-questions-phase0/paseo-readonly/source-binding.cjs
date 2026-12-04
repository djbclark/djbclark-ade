"use strict";
const { createHash } = require("node:crypto");
const { MAX_FRAME, MAX_QUESTIONS } = require("./projection.cjs");
const hash = s => createHash("sha256").update(s, "utf8").digest("hex");
const text = v => typeof v === "string" && v.length > 0 && v.length <= 160
  && v === v.trim() && !/[\x00-\x1f\x7f]/.test(v);
const hex = v => typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
const time = v => Number.isSafeInteger(v) && v >= 0;
const object = v => v !== null && typeof v === "object" && !Array.isArray(v);
const kinds = new Set(["tool", "plan", "question", "mode", "other"]);
const disruptive = new Set(["agent.timeline.replacement", "agent.timeline.subscription_restored", "agent.timeline.error"]);

function decode(bytes) {
  if (!(bytes instanceof Uint8Array) || bytes.byteLength > MAX_FRAME) throw new Error("input bound");
  const m = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  if (!object(m) || !object(m.payload)) throw new Error("message shape");
  return m;
}

/**
 * One-shot correlation, not connection authentication. Only trusted transport
 * code may mint and deliver the locally held source object and read ticket.
 */
function makeSourceObservation({ source, serverIdDigest, agentIdDigest, epoch, requestId, issuedAt }, now = Date.now) {
  if (!object(source) || !hex(serverIdDigest) || !hex(agentIdDigest)
    || !text(epoch) || !text(requestId) || !time(issuedAt)) throw new Error("invalid source pin or ticket");
  let phase = "awaiting_server_info";
  let lastTime = issuedAt;
  function finish(reason) {
    phase = "closed";
    return reason;
  }
  function receive(from, bytes) {
    if (from !== source) return "foreign_source";
    if (phase === "closed") return "closed";
    const current = now();
    if (!time(current) || current < lastTime || current - issuedAt > 10_000) return finish("expired");
    lastTime = current;
    let message;
    try { message = decode(bytes); } catch { return finish("invalid_frame"); }
    const p = message.payload;
    if (message.type === "status" && p.status === "server_info") {
      if (phase !== "awaiting_server_info") return finish("connection_changed");
      if (!text(p.serverId) || hash(p.serverId) !== serverIdDigest) return finish("identity_mismatch");
      phase = "awaiting_reply";
      return "server_bound";
    }
    if (phase !== "awaiting_reply") return "not_bound";
    if (disruptive.has(message.type)) {
      if (text(p.agentId) && hash(p.agentId) === agentIdDigest) return finish("continuity_unknown");
      return "unrelated";
    }
    if (message.type !== "fetch_agent_timeline_response" || p.requestId !== requestId) return "unrelated";
    if (!text(p.agentId) || hash(p.agentId) !== agentIdDigest
      || !object(p.agent) || p.agent.id !== p.agentId) return finish("agent_mismatch");
    if (p.epoch !== epoch || p.reset !== false || p.staleCursor !== false || p.gap !== false
      || p.error !== null || p.direction !== "tail") return finish("continuity_unknown");
    const requests = p.agent.pendingPermissions;
    if (!Array.isArray(requests) || requests.length > MAX_QUESTIONS) return finish("permissions_unknown");
    let questionHint = "none_observed";
    const seen = new Set();
    for (const q of requests) {
      if (!object(q) || !text(q.id) || !kinds.has(q.kind) || seen.has(q.id)) return finish("permissions_unknown");
      seen.add(q.id);
      // The native schema supplies no trusted producer, occurrence, revision,
      // owner epoch or context. No permission can be elevated to a question row.
      if (q.kind === "question") questionHint = "unbound";
    }
    const native = p.agent.status;
    return finish(Object.freeze({
      status: native === "running" ? "working" : native === "idle" ? "idle" : "unknown",
      questionHint, questions: null, eta: null, resource: "unknown",
    }));
  }
  return Object.freeze({ receive, dispose: () => { phase = "closed"; } });
}
module.exports = { makeSourceObservation };
