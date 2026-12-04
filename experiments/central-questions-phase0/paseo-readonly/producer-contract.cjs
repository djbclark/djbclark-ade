"use strict";

// This is an in-process model of a read-only overview. The policy/source records
// and any recovered checkpoint must come from already-trusted local code.
const MAX_FRAME = 4096;
const MAX_RECORDS = 64;
const MAX_SOURCES = 8;
const MAX_LIFETIME_MS = 60 * 60 * 1000;
const categories = new Set(["scope", "clarification", "priority"]);
const fields = [
  "version", "host", "producer", "producerSession", "occurrence", "revision",
  "owner", "ownerEpoch", "createdAt", "expiresAt", "contentDigest", "category", "state",
];
const counter = v => Number.isSafeInteger(v) && v >= 0;
const hostId = v => typeof v === "string" && /^[a-z0-9][a-z0-9_-]{0,47}$/.test(v);
const opaque = v => typeof v === "string" && /^[a-f0-9]{64}$/.test(v);
const record = v => v !== null && typeof v === "object" && !Array.isArray(v);
const exact = (v, keys) => record(v) && Object.keys(v).length === keys.length
  && keys.every(k => Object.hasOwn(v, k));
const keyOf = e => JSON.stringify([e.host, e.producer, e.occurrence]);
const samePolicy = (p, e) => p.host === e.host && p.producer === e.producer
  && p.producerSession === e.producerSession && p.owner === e.owner
  && p.ownerEpoch === e.ownerEpoch && p.categories.has(e.category);

function normalized(e) {
  if (!exact(e, fields) || e.version !== 1 || !hostId(e.host)
    || ![e.producer, e.producerSession, e.occurrence, e.owner, e.contentDigest].every(opaque)
    || !counter(e.revision) || e.revision < 1 || !counter(e.ownerEpoch)
    || !counter(e.createdAt) || !counter(e.expiresAt) || e.expiresAt <= e.createdAt
    || e.expiresAt - e.createdAt > MAX_LIFETIME_MS || !categories.has(e.category)
    || !["pending", "retired"].includes(e.state)) throw new Error("invalid event shape");
  return Object.fromEntries(fields.map(k => [k, e[k]]));
}

function createProducerOverview(policy, { now = Date.now, restored = null } = {}) {
  if (!Array.isArray(policy) || policy.length < 1 || policy.length > MAX_SOURCES) throw new Error("invalid policy");
  const sources = new Map();
  const identities = new Set();
  for (const p of policy) {
    if (!record(p) || !record(p.source) || sources.has(p.source) || !hostId(p.host)
      || ![p.producer, p.producerSession, p.owner].every(opaque) || !counter(p.ownerEpoch)
      || !Array.isArray(p.categories) || p.categories.length < 1 || p.categories.length > categories.size
      || p.categories.some(category => !categories.has(category))) throw new Error("invalid producer pin");
    const identity = JSON.stringify([p.host, p.producer]);
    if (identities.has(identity)) throw new Error("duplicate producer policy");
    identities.add(identity);
    sources.set(p.source, {
      host: p.host, producer: p.producer, producerSession: p.producerSession, owner: p.owner,
      ownerEpoch: p.ownerEpoch, categories: new Set(p.categories),
    });
  }
  const entries = new Map();
  let lastTime = -1;
  if (restored !== null) {
    if (!exact(restored, ["version", "observedAt", "records"]) || restored.version !== 1
      || !counter(restored.observedAt) || !Array.isArray(restored.records)
      || restored.records.length > MAX_RECORDS) throw new Error("invalid checkpoint");
    lastTime = restored.observedAt;
    for (const raw of restored.records) {
      const e = normalized(raw);
      const key = keyOf(e);
      if (e.createdAt > lastTime || entries.has(key) || (e.state === "retired" && e.revision < 2)) {
        throw new Error("invalid checkpoint record");
      }
      entries.set(key, e);
    }
  }
  function readTime() {
    const t = now();
    if (!counter(t) || t < lastTime) return null;
    lastTime = t;
    return t;
  }
  function observe(source, bytes) {
    const pin = sources.get(source);
    if (!pin) return "untrusted_source";
    let e;
    try {
      if (!(bytes instanceof Uint8Array) || bytes.byteLength > MAX_FRAME) return "invalid";
      e = normalized(JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)));
    } catch { return "invalid"; }
    if (!samePolicy(pin, e)) return "binding_mismatch";
    const t = readTime();
    if (t === null) return "clock_unknown";
    if (e.createdAt > t || e.expiresAt <= t) return "not_current";
    const key = keyOf(e);
    const old = entries.get(key);
    if (old) {
      if (e.revision < old.revision) return "replay";
      if (e.revision === old.revision) return JSON.stringify(e) === JSON.stringify(old) ? "duplicate" : "conflict";
      if (old.state === "retired" || old.expiresAt <= t) return "closed_occurrence";
      if (e.revision !== old.revision + 1) return "revision_gap";
      if (!samePolicy(pin, old) || old.createdAt !== e.createdAt || old.expiresAt !== e.expiresAt
        || old.category !== e.category) return "changed_occurrence";
    } else {
      if (entries.size === MAX_RECORDS) return "capacity";
      if (e.revision !== 1 || e.state !== "pending") return "unknown_occurrence";
    }
    entries.set(key, e);
    return "recorded";
  }
  function overview() {
    const t = readTime();
    if (t === null || sources.size === 0) return { freshness: "unknown", pending: null };
    const pins = [...sources.values()];
    const pending = [...entries.values()].filter(e => e.state === "pending" && e.expiresAt > t
      && pins.some(p => samePolicy(p, e))).map(e => ({
      host: e.host, occurrence: e.occurrence, revision: e.revision, category: e.category, expiresAt: e.expiresAt,
    }));
    // Partial is deliberate: the fixture has no proof it observed all eligible sources.
    return { freshness: "partial", pending };
  }
  function checkpoint() {
    if (lastTime < 0) throw new Error("no observed clock");
    return { version: 1, observedAt: lastTime, records: [...entries.values()].map(e => ({ ...e })) };
  }
  return Object.freeze({ observe, overview, checkpoint, disconnect: source => { sources.delete(source); } });
}

module.exports = { createProducerOverview, MAX_FRAME, MAX_RECORDS };
