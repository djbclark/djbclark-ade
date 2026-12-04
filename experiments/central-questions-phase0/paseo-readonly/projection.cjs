"use strict";

// Adapter format, not a Paseo wire format. Only a trusted observer may produce it.
const MAX_FRAME = 16 * 1024;
const MAX_QUESTIONS = 24;
const MAX_HOSTS = 8;
const FRESH_MS = 60_000;
const id = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const digest = /^[a-f0-9]{64}$/;
const labels = Object.freeze({
  scope: "Scope decision", clarification: "Clarification", priority: "Priority decision",
});
const states = new Set(["idle", "working", "waiting", "unknown"]);
const alerts = new Set(["none", "low_capacity", "depleted", "unknown"]);
const decimal = n => Number.isSafeInteger(n) && n >= 0;
const token = v => typeof v === "string" && id.test(v);
const exactly = (v, keys) => v !== null && typeof v === "object" && !Array.isArray(v)
  && Object.keys(v).length === keys.length && keys.every(k => Object.hasOwn(v, k));

function projectQuestion(q, host) {
  if (!exactly(q, ["kind", "label", "incarnation", "questionId", "ownerEpoch", "revision", "contextDigest"])
    || q.kind !== "question" || typeof q.label !== "string" || !Object.hasOwn(labels, q.label)
    || typeof q.incarnation !== "string" || !digest.test(q.incarnation)
    || typeof q.questionId !== "string" || !digest.test(q.questionId) || !decimal(q.ownerEpoch) || !decimal(q.revision)
    || typeof q.contextDigest !== "string" || !digest.test(q.contextDigest)) {
    throw new Error("invalid question");
  }
  return {
    host, incarnation: q.incarnation, questionId: q.questionId,
    ownerEpoch: q.ownerEpoch, revision: q.revision, contextDigest: q.contextDigest,
    label: labels[q.label],
  };
}

function decode(bytes, receiptTime) {
  if (!(bytes instanceof Uint8Array) || bytes.byteLength > MAX_FRAME) throw new Error("frame size");
  const f = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  const fields = ["version", "type", "host", "epoch", "sequence", "observedAt"];
  if (!exactly(f, f?.type === "snapshot" ? [...fields, "questions", "status", "eta", "resource"] : fields)
    || f.version !== 1 || !["snapshot", "invalidate"].includes(f.type)
    || !token(f.host) || !token(f.epoch) || !decimal(f.sequence)
    || !decimal(f.observedAt) || f.observedAt > receiptTime || receiptTime - f.observedAt >= FRESH_MS) {
    throw new Error("invalid envelope");
  }
  if (f.type === "invalidate") return { ...f, projected: null };
  if (!Array.isArray(f.questions) || f.questions.length > MAX_QUESTIONS
    || !states.has(f.status) || !alerts.has(f.resource)) throw new Error("invalid snapshot");
  if (f.eta !== null && (!exactly(f.eta, ["minMinutes", "maxMinutes"])
    || f.status !== "working" || !decimal(f.eta.minMinutes) || !decimal(f.eta.maxMinutes)
    || f.eta.maxMinutes > 240 || f.eta.minMinutes >= f.eta.maxMinutes)) throw new Error("invalid estimate");
  const questions = f.questions.map(q => projectQuestion(q, f.host));
  const occurrences = new Set(questions.map(q => JSON.stringify([q.incarnation, q.questionId])));
  if (occurrences.size !== questions.length) throw new Error("duplicate question");
  return { ...f, projected: { questions, status: f.status, eta: f.eta, resource: f.resource } };
}

/**
 * Each pin and its optional resume watermark comes from trusted local policy/state,
 * never from a packet. Rebind by closing this reader and supplying new trusted pins.
 * Callers provide an already-known source key, not one asserted by the frame.
 */
function makeProjection(pins, now = Date.now) {
  if (!Array.isArray(pins) || pins.length < 1 || pins.length > MAX_HOSTS) throw new Error("invalid pins");
  const hosts = new Map();
  for (const { host, epoch, sequence = -1, observedAt = null } of pins) {
    if (!token(host) || !token(epoch) || hosts.has(host)
      || !(sequence === -1 && observedAt === null || decimal(sequence) && decimal(observedAt))) throw new Error("invalid pin");
    hosts.set(host, { host, epoch, sequence, observedAt, projected: null });
  }
  let lastClock = -1;
  function sampleTime() {
    const t = now();
    if (!decimal(t) || t < lastClock) return null;
    lastClock = t;
    return t;
  }
  function accept(sourceHost, bytes) {
    const entry = hosts.get(sourceHost);
    if (!entry) return "unknown_host";
    const nowAt = sampleTime();
    let frame;
    try {
      if (nowAt === null) return "invalid";
      frame = decode(bytes, nowAt);
    } catch { return "invalid"; }
    if (frame.host !== sourceHost || frame.epoch !== entry.epoch) return "identity_mismatch";
    if (frame.sequence <= entry.sequence) return "replay";
    if (entry.observedAt !== null && frame.observedAt < entry.observedAt) return "old_observation";
    entry.sequence = frame.sequence;
    entry.observedAt = frame.observedAt;
    entry.projected = frame.projected;
    return frame.projected ? "snapshot" : "invalidated";
  }
  function view(host) {
    const entry = hosts.get(host);
    if (!entry) return null;
    const time = sampleTime();
    const fresh = entry.projected !== null && time !== null
      && time >= entry.observedAt && time - entry.observedAt < FRESH_MS;
    return fresh
      ? { host, freshness: "fresh", ...structuredClone(entry.projected) }
      : { host, freshness: "unknown", questions: null, status: "unknown", eta: null, resource: "unknown" };
  }
  function checkpoint() {
    return [...hosts.values()].map(({ host, epoch, sequence, observedAt }) => ({ host, epoch, sequence, observedAt }));
  }
  return Object.freeze({ accept, view, checkpoint });
}

module.exports = { makeProjection, MAX_FRAME, MAX_QUESTIONS, FRESH_MS };
