import { createHash } from "node:crypto";

export const MAX_ROWS = 8;
export const MAX_LOG = 64;
export const MAX_FRAME_BYTES = 4_096;
export const VIEW_GRANT_TTL = 5_000;
export const VIEW_TTL = 5_000;
export const OCCURRENCE_TTL = 30_000;
export const SAMPLE = Object.freeze({
  scope: "Scope decision",
  priority: "Priority decision",
  clarification: "Clarification",
});
export type Sample = keyof typeof SAMPLE;
export type Row = Readonly<{ occurrence: string; sample: Sample; revision: 1; expiresAt: number }>;
export type Change =
  | Readonly<{ seq: number; kind: "record"; row: Row }>
  | Readonly<{ seq: number; kind: "retire"; occurrence: string; revision: 2 }>;

type Header = Readonly<{ version: 1; channel: string; source: string }>;
export type Frame = Header & (
  | Readonly<{ type: "snapshot"; seq: number; complete: true; rows: readonly Row[] }>
  | Readonly<{ type: "delta"; change: Change }>
  | Readonly<{ type: "ready" | "watermark"; seq: number; until: number }>
);

export const opaque = (s: unknown): s is string => typeof s === "string" && /^[a-f0-9]{64}$/.test(s);
export const nat = (x: unknown): x is number => typeof x === "number" && Number.isSafeInteger(x) && x >= 0;
export const sample = (x: unknown): x is Sample => typeof x === "string" && Object.hasOwn(SAMPLE, x);
export const hash = (...tuple: (string | number)[]) => createHash("sha256").update(JSON.stringify(tuple)).digest("hex");
const seq = (x: unknown): x is number => nat(x) && x <= MAX_LOG;

// Supports decoded JSON and trusted ordinary DTOs only, not arbitrary JS Proxies.
export function fields(value: unknown, keys: readonly string[]): Record<string, unknown> | null {
  if (!value || typeof value !== "object") return null;
  const proto = Object.getPrototypeOf(value);
  if (proto !== Object.prototype && proto !== null) return null;
  if (Reflect.ownKeys(value).length !== keys.length) return null;
  const result = Object.create(null) as Record<string, unknown>;
  for (const key of keys) {
    const d = Object.getOwnPropertyDescriptor(value, key);
    if (!d || !Object.hasOwn(d, "value")) return null;
    result[key] = d.value;
  }
  return result;
}

export function asRow(value: unknown): Row | null {
  const r = fields(value, ["occurrence", "sample", "revision", "expiresAt"]);
  return r && opaque(r.occurrence) && sample(r.sample) && r.revision === 1 && nat(r.expiresAt)
    ? { occurrence: r.occurrence, sample: r.sample, revision: 1, expiresAt: r.expiresAt } : null;
}

export function asChange(value: unknown): Change | null {
  const put = fields(value, ["seq", "kind", "row"]);
  if (put && put.kind === "record" && seq(put.seq) && put.seq > 0) {
    const row = asRow(put.row);
    return row ? { seq: put.seq, kind: "record", row } : null;
  }
  const gone = fields(value, ["seq", "kind", "occurrence", "revision"]);
  return gone && gone.kind === "retire" && seq(gone.seq) && gone.seq > 0 && opaque(gone.occurrence) && gone.revision === 2
    ? { seq: gone.seq, kind: "retire", occurrence: gone.occurrence, revision: 2 } : null;
}

export function applyChange(rows: Map<string, Row>, change: Change) {
  if (change.kind === "retire") return rows.delete(change.occurrence);
  if (rows.size >= MAX_ROWS || rows.has(change.row.occurrence)) return false;
  rows.set(change.row.occurrence, change.row);
  return true;
}

// Only canonical fixture JSON: byte bounds before parse; round-trip rejects duplicate
// keys, escapes/numbers with alternate spellings, or trailing whitespace.
export function parseFrame(raw: unknown): Frame | null {
  if (typeof raw !== "string" || Buffer.byteLength(raw) > MAX_FRAME_BYTES) return null;
  let x: unknown;
  try { x = JSON.parse(raw); if (JSON.stringify(x) !== raw) return null; } catch { return null; }
  const shared = ["version", "channel", "source", "type"];
  const valid = (r: Record<string, unknown> | null): (typeof r & Header) | null =>
    r && r.version === 1 && opaque(r.channel) && opaque(r.source) ? r as typeof r & Header : null;
  const snap = valid(fields(x, [...shared, "seq", "complete", "rows"]));
  if (snap && snap.type === "snapshot" && snap.complete === true && seq(snap.seq)
      && Array.isArray(snap.rows) && snap.rows.length <= MAX_ROWS && snap.rows.length <= snap.seq) {
    const rows = snap.rows.map(asRow);
    if (rows.some(r => !r) || new Set(rows.map(r => r?.occurrence)).size !== rows.length) return null;
    return { version: 1, channel: snap.channel, source: snap.source, type: "snapshot", seq: snap.seq,
      complete: true, rows: rows as Row[] };
  }
  const delta = valid(fields(x, [...shared, "change"]));
  if (delta?.type === "delta") {
    const change = asChange(delta.change);
    return change ? { version: 1, channel: delta.channel, source: delta.source, type: "delta", change } : null;
  }
  const mark = valid(fields(x, [...shared, "seq", "until"]));
  if (mark && (mark.type === "ready" || mark.type === "watermark") && seq(mark.seq) && nat(mark.until)) {
    return { version: 1, channel: mark.channel, source: mark.source, type: mark.type, seq: mark.seq, until: mark.until };
  }
  return null;
}
