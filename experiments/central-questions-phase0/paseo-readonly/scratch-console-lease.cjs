"use strict";

// This local UI fixture accepts only decoded DTOs from its trusted in-process
// source, never a JavaScript object / Proxy supplied by a peer or agent.
const { createHash } = require("node:crypto");
const TTL_MS = 5_000;
const MAX_ROWS = 8;
const UNKNOWN = "ADE questions · scratch only · read-only\nQuestions: unknown (no verified scope).";
const LABELS = Object.freeze({
  scope: "Scope decision", clarification: "Clarification", priority: "Priority decision",
});
const safeNumber = n => Number.isSafeInteger(n) && n >= 0;
const opaque = s => typeof s === "string" && /^[a-f0-9]{64}$/.test(s);
const draftText = s => typeof s === "string" && s.length <= 4_096 && Buffer.byteLength(s) <= 8_192;

function dataFields(value, keys) {
  if (!value || typeof value !== "object") return null;
  const prototype = Object.getPrototypeOf(value);
  if ((prototype !== Object.prototype && prototype !== null) || Reflect.ownKeys(value).length !== keys.length) return null;
  const fields = Object.create(null);
  for (const key of keys) {
    const d = Object.getOwnPropertyDescriptor(value, key);
    if (!d || !Object.hasOwn(d, "value")) return null;
    fields[key] = d.value;
  }
  return fields;
}

function normalize(raw, t) {
  const s = dataFields(raw, ["version", "scopeTag", "watermark", "rows"]);
  if (!s || s.version !== 1 || !opaque(s.scopeTag) || !safeNumber(s.watermark) || s.watermark < 1
      || !Array.isArray(s.rows) || Object.getPrototypeOf(s.rows) !== Array.prototype
      || s.rows.length > MAX_ROWS || Reflect.ownKeys(s.rows).length !== s.rows.length + 1) return null;
  const keys = new Set(), occurrences = new Set(), rows = [];
  for (let i = 0; i < s.rows.length; i++) {
    const item = Object.getOwnPropertyDescriptor(s.rows, String(i));
    if (!item || !Object.hasOwn(item, "value")) return null;
    const row = dataFields(item.value, ["occurrence", "category", "revision", "expiresAt", "draftKey"]);
    if (!row || !opaque(row.occurrence) || !opaque(row.draftKey) || !safeNumber(row.revision) || row.revision < 1
        || !safeNumber(row.expiresAt) || row.expiresAt <= t || typeof row.category !== "string"
        || !Object.hasOwn(LABELS, row.category) || keys.has(row.draftKey) || occurrences.has(row.occurrence)) return null;
    keys.add(row.draftKey);
    occurrences.add(row.occurrence);
    rows.push(row);
  }
  // Watermark must never go backwards. A new matching watermark is ordinary
  // status traffic; it must not change draft identity or invalidate the lease.
  return { scopeTag: s.scopeTag, watermark: s.watermark, rows,
    fingerprint: JSON.stringify([s.version, s.scopeTag, rows]) };
}

function render(rows) {
  return [
    "ADE questions · scratch only · read-only",
    "Enrolled scratch seat: " + rows.length + " pending. Outside this scope: unknown.",
    ...rows.map(row => "- " + LABELS[row.category] + " (revision " + row.revision + ")"),
  ].join("\n");
}

function openLeaseConsole(source, {
  storage, paint = () => {}, now = Date.now,
  schedule = setTimeout, cancelTimer = clearTimeout,
  onInvalidate = () => {},
} = {}) {
  let active = null, connected = false, stopped = false, checking = false, stopUpdates = () => {}, floor = -1;
  let text = UNKNOWN;
  const watermarks = new Map();
  const show = next => {
    if (text === next) return;
    text = next;
    paint(next); // trusted fixture display; never gets row IDs or drafts
  };
  paint(UNKNOWN);
  function clear() {
    const before = active;
    active = null;
    if (before?.timer != null) cancelTimer(before.timer);
    show(UNKNOWN);
    if (before) onInvalidate(); // local UI signal without parsing diagnostic text
  }
  function clock() {
    const t = now();
    if (!safeNumber(t) || t < floor) return null;
    floor = t;
    return t;
  }
  function read(t) {
    try {
      const value = normalize(source.capture(), t);
      if (!value) return null;
      const older = watermarks.get(value.scopeTag);
      if ((!older && watermarks.size >= 8) || (older && value.watermark < older.watermark)) return null;
      if (older && value.watermark === older.watermark) {
        if (older.conflicted || value.fingerprint !== older.fingerprint) {
          older.conflicted = true;
          return null;
        }
      } else {
        watermarks.set(value.scopeTag, { watermark: value.watermark, fingerprint: value.fingerprint, conflicted: false });
      }
      return value;
    } catch { return null; }
  }
  function verify(lease) {
    if (stopped || !connected || !active || active.lease !== lease) return null;
    const record = active;
    const startedAt = clock();
    if (active !== record) return null;
    if (startedAt === null || startedAt >= record.deadline || checking) { clear(); return null; }
    checking = true;
    const snapshot = read(startedAt);
    const checkedAt = clock(); // capture and authorization can consume the remaining lease
    checking = false;
    if (active !== record) return null;
    if (checkedAt === null || checkedAt >= record.deadline || !snapshot
        || snapshot.watermark < record.watermark || snapshot.fingerprint !== record.fingerprint) {
      clear();
      return null;
    }
    record.watermark = snapshot.watermark;
    return record;
  }
  if (source) {
    try {
      const stop = source.subscribe(() => { if (active) verify(active.lease); });
      if (typeof stop === "function") { connected = true; stopUpdates = stop; }
    } catch { /* only a verified source with invalidation wiring may enroll */ }
  }

  function refresh() {
    clear();
    if (stopped || !connected) return null;
    const startedAt = clock();
    if (startedAt === null || !safeNumber(startedAt + TTL_MS)) return null;
    const snapshot = read(startedAt);
    if (!snapshot) return null;
    const lease = Object.freeze({ version: 1 });
    const deadline = Math.min(startedAt + TTL_MS, ...snapshot.rows.map(row => row.expiresAt));
    const rows = new Map(snapshot.rows.map(row => [Object.freeze({}), row]));
    const next = render(snapshot.rows);
    const checkedAt = clock();
    if (checkedAt === null || checkedAt >= deadline || stopped || !connected) return null;
    const record = { lease, deadline, rows, scopeTag: snapshot.scopeTag,
      fingerprint: snapshot.fingerprint, watermark: snapshot.watermark, timer: null };
    active = record;
    record.timer = schedule(() => { if (active === record) clear(); }, deadline - checkedAt);
    if (active !== record) return null;
    show(next);
    return active === record ? lease : null;
  }
  function viewRows(lease) {
    const a = verify(lease);
    return a ? [...a.rows].map(([handle, r]) => ({ handle, label: LABELS[r.category], revision: r.revision })) : null;
  }
  function draftSlot(lease, handle) {
    const a = verify(lease);
    const row = a?.rows.get(handle);
    if (!row) return null;
    const key = createHash("sha256").update(JSON.stringify(
      [a.scopeTag, row.occurrence, row.revision, row.category, row.draftKey])).digest("hex");
    return "ade-scratch-scoped-draft:v1:" + key;
  }
  function readDraft(lease, handle) {
    const slot = draftSlot(lease, handle);
    if (slot === null || !storage) return null;
    try {
      const item = storage.getItem(slot);
      if (!draftSlot(lease, handle) || (item !== null && !draftText(item))) return null;
      return item ?? "";
    } catch { return null; }
  }
  function saveDraft(lease, handle, value) {
    if (!draftText(value)) return false;
    const slot = draftSlot(lease, handle);
    if (slot === null || !storage) return false;
    try {
      storage.setItem(slot, value);
      return draftSlot(lease, handle) !== null;
    } catch { return false; }
  }
  function disconnect() { connected = false; clear(); }
  function resume() {
    clear();
    if (!stopped && source) {
      // The strict source did not move; renegotiate a new opaque lease. A
      // previous display/row handle cannot reappear even if data is unchanged.
      connected = subscribed;
    }
  }
  const subscribed = connected;
  function close() { stopped = true; disconnect(); stopUpdates(); }
  return Object.freeze({
    refresh, rows: viewRows, text: lease => verify(lease) ? text : UNKNOWN,
    readDraft, saveDraft, disconnect, resume, close,
  });
}

module.exports = { openLeaseConsole, TTL_MS };
