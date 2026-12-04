import { DatabaseSync } from "node:sqlite";
import {
  asChange, applyChange, fields, hash, nat, opaque, parseFrame, sample, SAMPLE,
  MAX_LOG, MAX_ROWS, OCCURRENCE_TTL, VIEW_GRANT_TTL, VIEW_TTL,
} from "./canary-ledger-protocol.mts";
import type { Change, Frame, Row } from "./canary-ledger-protocol.mts";

const SCOPES = ["scope-a", "scope-b"] as const;
type Scope = typeof SCOPES[number];
type Origin = Readonly<{ scope: Scope; owner: string; ownerEpoch: number; producer: string; incarnation: string }>;
type Seat = Readonly<{ origin: Origin; epoch: number }>;
type ViewGrant = {
  readonly scope: Scope;
  readonly seat: Seat;
  readonly writer: number;
  readonly epoch: number;
  readonly deadline: number;
  active: boolean;
  used: boolean;
  drop?: () => void;
};
type Seal = Readonly<object>;
type Receipt = { seat: Seat; occurrence: string };
type Ticket = Readonly<{ payload: string }>;
type Inventory = { cursor: number; rows: Map<string, Row>; journal: Change[]; epoch: number };
export type Port = Readonly<{
  start(): readonly Ticket[] | null;
  poll(): readonly Ticket[] | null;
  isLive(): boolean;
  compareHead(expected: number): "current" | "ahead" | "unknown";
  owns(ticket: unknown): ticket is Ticket;
  close(): void;
}>;
const issuedPorts = new WeakSet<Port>();
const UNKNOWN = Object.freeze({ kind: "unknown" as const });
type View = typeof UNKNOWN | { kind: "ready"; labels: readonly string[] };
const token = (s: unknown): s is string => typeof s === "string" && /^[a-z0-9][a-z0-9-]{0,39}$/.test(s);
const scopeOf = (s: unknown): s is Scope => s === "scope-a" || s === "scope-b";

const SCHEMA = `
  PRAGMA foreign_keys = ON;
  PRAGMA synchronous = FULL;
  PRAGMA busy_timeout = 200;
  CREATE TABLE IF NOT EXISTS canary_writer (id INTEGER PRIMARY KEY CHECK(id = 1), epoch INTEGER NOT NULL) STRICT;
  INSERT OR IGNORE INTO canary_writer VALUES(1, 0);
  CREATE TABLE IF NOT EXISTS canary_scope (
    scope TEXT PRIMARY KEY, writer INTEGER NOT NULL, epoch INTEGER NOT NULL, owner TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL, producer TEXT NOT NULL, incarnation TEXT NOT NULL,
    ready INTEGER NOT NULL CHECK(ready IN (0, 1)),
    head INTEGER NOT NULL CHECK(head BETWEEN 0 AND 64)
  ) STRICT;
  CREATE TABLE IF NOT EXISTS canary_admission (
    scope TEXT NOT NULL, producer TEXT NOT NULL, incarnation TEXT NOT NULL,
    PRIMARY KEY (scope, producer, incarnation)
  ) STRICT;
  CREATE TABLE IF NOT EXISTS canary_row (
    scope TEXT NOT NULL, epoch INTEGER NOT NULL, occurrence TEXT NOT NULL, retry_key TEXT NOT NULL,
    sample TEXT NOT NULL, expires INTEGER NOT NULL, retired INTEGER NOT NULL CHECK(retired IN (0, 1)),
    PRIMARY KEY (scope, epoch, occurrence), UNIQUE (scope, epoch, retry_key)
  ) STRICT;
  CREATE TABLE IF NOT EXISTS canary_journal (
    scope TEXT NOT NULL, epoch INTEGER NOT NULL, seq INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (scope, epoch, seq)
  ) STRICT;
`;

// Local fixtures share a clock domain, but never wall-clock corrections.
const monotonicEpochMs = () => Math.floor(performance.timeOrigin + performance.now());

function clock(now: () => number) {
  let floor = -1;
  return () => {
    const t = now();
    if (!nat(t) || t < floor || !nat(t + OCCURRENCE_TTL)) return null;
    floor = t;
    return t;
  };
}
function idObject() { return Object.freeze(Object.create(null) as object); }

/**
 * Disposable boundary, never a real daemon/permission receiver. Controls below
 * belong to the fixture administrator; they are not UI/agent/Wire RPCs.
 */
export function openCanaryLedger(path = ":memory:", { now = monotonicEpochMs } = {}) {
  const db = new DatabaseSync(path);
  db.exec(SCHEMA);
  let closed = false, authEpoch = 0, channelCount = 0;
  const time = clock(now);
  const producerHandles = new WeakMap<Seal, Seat>();
  const grants = new WeakMap<Seal, ViewGrant>();
  const liveSeats = new Map<Scope, Seat>();
  const receipts = new WeakMap<Seal, Receipt>();
  const writerState = db.prepare("SELECT epoch FROM canary_writer WHERE id = 1");
  const scopeState = db.prepare("SELECT * FROM canary_scope WHERE scope = ?");
  const stateRows = db.prepare("SELECT occurrence, sample, retry_key, expires AS expiresAt, retired FROM canary_row WHERE scope = ? AND epoch = ? LIMIT 65");
  const allJournal = db.prepare("SELECT seq, payload FROM canary_journal WHERE scope = ? AND epoch = ? ORDER BY seq LIMIT 65");
  const setReady = db.prepare("UPDATE canary_scope SET ready = ? WHERE scope = ? AND epoch = ?");
  const setHead = db.prepare("UPDATE canary_scope SET head = ? WHERE scope = ? AND epoch = ?");
  const addJournal = db.prepare("INSERT INTO canary_journal VALUES (?, ?, ?, ?)");
  function txn<T>(write: boolean, f: () => T): T {
    db.exec(write ? "BEGIN IMMEDIATE" : "BEGIN");
    try { const v = f(); db.exec("COMMIT"); return v; } catch (e) { db.exec("ROLLBACK"); throw e; }
  }
  const writer = txn(true, () => {
    const seen = writerState.get()?.epoch;
    if (!nat(seen) || !nat(seen + 1)) throw new Error("Invalid fixture generation");
    db.prepare("UPDATE canary_writer SET epoch = ? WHERE id = 1").run(seen + 1);
    return seen + 1;
  });
  function read<T>(write: boolean, f: () => T): T | null {
    if (closed) return null;
    try { return txn(write, () => writerState.get()?.epoch === writer ? f() : null); } catch { return null; }
  }
  function matches(seat: Seat, requireReady: boolean) {
    const { origin, epoch } = seat;
    const r = scopeState.get(origin.scope);
    return r && r.writer === writer && r.epoch === epoch && r.owner === origin.owner
      && r.owner_epoch === origin.ownerEpoch && r.producer === origin.producer
      && r.incarnation === origin.incarnation && (!requireReady || r.ready === 1) ? r : null;
  }

  function inventory(scope: Scope, requireReady: boolean): Inventory | null {
    const r = scopeState.get(scope);
    if (!r || r.writer !== writer || (requireReady && r.ready !== 1) || !nat(r.epoch) || !nat(r.head) || r.head > MAX_LOG)
      return null;
    const visited = new Map<string, { row: Row; keyFence: string }>();
    const replay = new Map<string, Row>();
    const journal: Change[] = [];
    for (const item of allJournal.all(scope, r.epoch)) {
      if (typeof item.payload !== "string" || Buffer.byteLength(item.payload) > 1_024) return null;
      const decoded: unknown = JSON.parse(item.payload);
      const entry = fields(decoded, ["event", "keyFence"]);
      const c = entry && asChange(entry.event);
      if (JSON.stringify(decoded) !== item.payload || !entry || !c ||
          c.seq !== item.seq || c.seq !== journal.length + 1) return null;
      if (c.kind === "record") {
        if (!opaque(entry.keyFence) || visited.has(c.row.occurrence) ||
            c.row.occurrence !== hash("fixture-occurrence", scope, writer, r.epoch, c.seq)) return null;
        visited.set(c.row.occurrence, { row: c.row, keyFence: entry.keyFence });
      } else if (entry.keyFence !== null) return null;
      if (!applyChange(replay, c)) return null;
      journal.push(c);
    }
    if (journal.length !== r.head) return null;
    const currentRows = stateRows.all(scope, r.epoch);
    if (currentRows.length !== visited.size) return null;
    for (const item of currentRows) {
      if (!opaque(item.occurrence) || !token(item.retry_key)) return null;
      const record = visited.get(item.occurrence);
      const stillPending = replay.has(item.occurrence);
      if (!record || item.sample !== record.row.sample || item.expiresAt !== record.row.expiresAt
          || item.retired !== (stillPending ? 0 : 1)
          || record.keyFence !== hash("fixture-retry", scope, writer, r.epoch, item.retry_key)) return null;
    }
    return { rows: replay, cursor: r.head, journal, epoch: r.epoch };
  }

  function enroll(value: unknown): Seal | null {
    const r = fields(value, ["scope", "owner", "ownerEpoch", "producer", "incarnation"]);
    if (!r || !scopeOf(r.scope) || !token(r.owner) || !nat(r.ownerEpoch) || r.ownerEpoch === 0
       || !token(r.producer) || !token(r.incarnation)) return null;
    const origin: Origin = { scope: r.scope, owner: r.owner, ownerEpoch: r.ownerEpoch,
      producer: r.producer, incarnation: r.incarnation };
    const seat = read(true, () => {
      const p = scopeState.get(origin.scope);
      if (p && (!nat(p.epoch) || !nat(p.owner_epoch) || origin.ownerEpoch < p.owner_epoch
          || ((origin.owner !== p.owner || origin.producer !== p.producer) && origin.ownerEpoch === p.owner_epoch))) return null;
      const epoch = p ? (p.epoch as number) + 1 : 1;
      if (!nat(epoch)) return null;
      db.prepare("INSERT INTO canary_admission VALUES (?, ?, ?)").run(origin.scope, origin.producer, origin.incarnation);
      db.prepare(`INSERT INTO canary_scope VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0)
        ON CONFLICT(scope) DO UPDATE SET writer=excluded.writer, epoch=excluded.epoch,
        owner=excluded.owner, owner_epoch=excluded.owner_epoch, producer=excluded.producer,
        incarnation=excluded.incarnation, ready=0, head=0`)
        .run(origin.scope, writer, epoch, origin.owner, origin.ownerEpoch, origin.producer, origin.incarnation);
      return { origin, epoch };
    });
    if (!seat) return null;
    liveSeats.delete(origin.scope);
    const handle = idObject();
    producerHandles.set(handle, seat);
    return handle;
  }
  function witness(handle: Seal) {
    const seat = producerHandles.get(handle);
    if (!seat) return false;
    const witnessed = read(true, () => {
      const r = matches(seat, false);
      if (!r || r.ready !== 0 || r.head !== 0 || !inventory(seat.origin.scope, false)) return false;
      setReady.run(1, seat.origin.scope, seat.epoch);
      return true;
    });
    if (witnessed === true) liveSeats.set(seat.origin.scope, seat);
    return witnessed === true;
  }
  function loseProducer(handle: Seal) {
    const seat = producerHandles.get(handle);
    if (!seat) return false;
    producerHandles.delete(handle); // memory fence first, even if persistence is unavailable
    if (liveSeats.get(seat.origin.scope) === seat) liveSeats.delete(seat.origin.scope);
    return read(true, () => {
      if (!matches(seat, false)) return false;
      setReady.run(0, seat.origin.scope, seat.epoch);
      return true;
    }) === true;
  }
  function reserveSequence(seat: Seat, inv: Inventory) {
    if (inv.cursor < MAX_LOG) return inv.cursor + 1;
    liveSeats.delete(seat.origin.scope);
    setReady.run(0, seat.origin.scope, seat.epoch);
    return null; // no silent truncation at the evidence cap
  }
  function enqueue(handle: Seal, input: unknown): { status: "recorded" | "retired"; receipt: Seal } | null {
    const seat = producerHandles.get(handle);
    if (!seat) return null;
    const request = fields(input, ["sample", "retryKey"]);
    if (!request || !sample(request.sample) || !token(request.retryKey)) return null;
    const { sample: code, retryKey } = request;
    const result = read(true, () => {
      const t = time();
      if (t === null || liveSeats.get(seat.origin.scope) !== seat || !matches(seat, true)) return null;
      const scope = seat.origin.scope;
      const inv = inventory(scope, true);
      if (!inv) return null;
      const prior = db.prepare("SELECT occurrence, sample, retired FROM canary_row WHERE scope = ? AND epoch = ? AND retry_key = ?")
        .get(scope, seat.epoch, retryKey);
      if (prior) return opaque(prior.occurrence) && prior.sample === code && (prior.retired === 0 || prior.retired === 1)
        ? { occurrence: prior.occurrence, status: prior.retired === 1 ? "retired" as const : "recorded" as const } : null;
      if (inv.rows.size >= MAX_ROWS) return null;
      const seq = reserveSequence(seat, inv);
      if (seq === null) return null;
      const row: Row = { occurrence: hash("fixture-occurrence", scope, writer, seat.epoch, seq),
        sample: code, revision: 1, expiresAt: t + OCCURRENCE_TTL };
      db.prepare("INSERT INTO canary_row VALUES (?, ?, ?, ?, ?, ?, 0)")
        .run(scope, seat.epoch, row.occurrence, retryKey, row.sample, row.expiresAt);
      addJournal.run(scope, seat.epoch, seq, JSON.stringify({ event: { seq, kind: "record", row },
        keyFence: hash("fixture-retry", scope, writer, seat.epoch, retryKey) }));
      setHead.run(seq, scope, seat.epoch);
      return { occurrence: row.occurrence, status: "recorded" as const };
    });
    if (!result) return null;
    const receipt = idObject();
    receipts.set(receipt, { seat, occurrence: result.occurrence });
    return { status: result.status, receipt };
  }
  function withdraw(handle: Seal, receiptHandle: Seal) {
    const seat = producerHandles.get(handle);
    const receipt = receipts.get(receiptHandle);
    if (!seat || !receipt || receipt.seat !== seat) return false;
    return read(true, () => {
      if (liveSeats.get(seat.origin.scope) !== seat || !matches(seat, true)) return false;
      const scope = seat.origin.scope;
      const inv = inventory(scope, true);
      if (!inv?.rows.has(receipt.occurrence)) return false;
      const seq = reserveSequence(seat, inv);
      if (seq === null) return false;
      db.prepare("UPDATE canary_row SET retired = 1 WHERE scope = ? AND epoch = ? AND occurrence = ?")
        .run(scope, seat.epoch, receipt.occurrence);
      addJournal.run(scope, seat.epoch, seq, JSON.stringify({ event: { seq, kind: "retire", occurrence: receipt.occurrence, revision: 2 }, keyFence: null }));
      setHead.run(seq, scope, seat.epoch);
      return true;
    }) === true;
  }

  const seatIsLive = (seat: Seat) => !closed && liveSeats.get(seat.origin.scope) === seat;
  function grantViewer(scope: unknown) {
    if (!scopeOf(scope) || !nat(authEpoch + 1) || closed) return null;
    // Pin the witnessed owner/incarnation before sampling; a replacement cannot
    // silently become the source of an already requested admission.
    const seat = liveSeats.get(scope);
    if (!seat) return null;
    const requestedAt = time();
    if (requestedAt === null) return null;
    const deadline = requestedAt + VIEW_GRANT_TTL;
    // BEGIN IMMEDIATE reserves the fixture writer slot during certification;
    // issuing/redeeming a viewer grant makes no changes to persisted state.
    const issued = read(true, () => {
      if (!seatIsLive(seat) || !matches(seat, true)) return false;
      const checked = time();
      return checked !== null && checked < deadline && seatIsLive(seat);
    });
    if (!issued || !nat(authEpoch + 1)) return null;
    const handle = idObject();
    grants.set(handle, { scope, seat, writer, epoch: ++authEpoch, deadline, active: true, used: false });
    return handle;
  }
  function revokeViewer(handle: Seal) {
    const g = grants.get(handle);
    if (!g) return;
    g.active = false;
    g.drop?.();
  }

  // A freshly granted reader can request one complete scope only. No caller cursor,
  // path, grants, identities, native inbox, authority or historical replay inputs.
  function open(viewer: Seal, request: unknown = Object.freeze({ version: 1 })): Port | null {
    const value = grants.get(viewer);
    if (!value?.active) return null;
    const g: ViewGrant = value;
    if (g.used) { g.drop?.(); return null; } // old admission cannot reconnect
    g.used = true;
    if (fields(request, ["version"])?.version !== 1 || g.writer !== writer || !seatIsLive(g.seat)) return null;
    const before = time();
    if (before === null || before >= g.deadline) return null;
    const inv = read(true, () => {
      // Check exact authority under the same SQLite barrier as the bounded
      // snapshot, then check the deadline after its work. No grant rollover.
      if (!g.active || !seatIsLive(g.seat) || !matches(g.seat, true)) return null;
      const snapshot = inventory(g.scope, true);
      if (!snapshot || snapshot.epoch !== g.seat.epoch) return null;
      const checked = time();
      if (checked === null || checked >= g.deadline || !g.active || !seatIsLive(g.seat)
          || [...snapshot.rows.values()].some(r => r.expiresAt <= checked)) return null;
      return snapshot;
    });
    if (!inv) return null;
    const authorityEpoch = inv.epoch;
    const initialRows = [...inv.rows.values()];
    const initialCursor = inv.cursor;
    const channel = hash("fixture-channel", writer, g.epoch, ++channelCount);
    const source = hash("fixture-source", writer, g.scope, authorityEpoch);
    const header = { version: 1 as const, channel, source };
    const acceptedTickets = new WeakSet<object>();
    let active = true, started = false, cursor = inv.cursor;
    const close = () => { active = false; };
    g.drop = close;
    function head() {
      if (!active || !g.active || g.writer !== writer || !seatIsLive(g.seat)) return null;
      return read(false, () => {
        const r = matches(g.seat, true);
        return r && nat(r.head) && r.head <= MAX_LOG ? r.head : null;
      });
    }
    const isLive = () => head() !== null;
    function compareHead(expected: number) {
      const h = head();
      return h === null || !nat(expected) || h < expected ? "unknown" : h > expected ? "ahead" : "current";
    }
    function frames(initial: boolean): readonly Ticket[] | null {
      if (!isLive() || initial === started) { close(); return null; }
      const latest = read(false, () => inventory(g.scope, true));
      const t = time();
      if (!latest || latest.epoch !== authorityEpoch || latest.cursor < cursor || t === null
          || (initial && t >= g.deadline)
          || [...latest.rows.values()].some(r => r.expiresAt <= t)) { close(); return null; }
      const ordered = latest.journal.slice(cursor);
      const until = Math.min(t + VIEW_TTL, ...Array.from(latest.rows.values(), r => r.expiresAt));
      const encoded: Frame[] = [
        ...(initial ? [{ ...header, type: "snapshot" as const, seq: initialCursor, complete: true as const,
          rows: initialRows }] : []),
        ...ordered.map(change => ({ ...header, type: "delta" as const, change })),
        { ...header, type: initial ? "ready" : "watermark", seq: latest.cursor, until },
      ];
      const tickets = encoded.map(frame => Object.freeze({ payload: JSON.stringify(frame) }));
      if (tickets.some(ticket => !parseFrame(ticket.payload)) || !isLive()) { close(); return null; }
      const checked = time();
      if (checked === null || checked >= until || (initial && checked >= g.deadline)
          || compareHead(latest.cursor) !== "current") { close(); return null; }
      cursor = latest.cursor;
      started = true;
      for (const ticket of tickets) acceptedTickets.add(ticket);
      return Object.freeze(tickets);
    }
    const port: Port = Object.freeze({
      start: () => frames(true), poll: () => frames(false), isLive, compareHead,
      owns: (ticket: unknown): ticket is Ticket => !!ticket && typeof ticket === "object" && acceptedTickets.has(ticket),
      close,
    });
    issuedPorts.add(port);
    return port;
  }

  return Object.freeze({ enroll, witness, loseProducer, grantViewer, revokeViewer, enqueue, withdraw, open,
    close() { if (!closed) { closed = true; db.close(); } },
  });
}

// Consumers may only accept tickets delivered by this exact mock port, not an
// arbitrary JSON object. The real client needs an independently authenticated channel.
export function openCanaryMirror(port: Port, { now = monotonicEpochMs } = {}) {
  if (!issuedPorts.has(port)) return Object.freeze({
    accept: (_: unknown) => false, view: () => UNKNOWN, disconnect: () => {},
  });
  const time = clock(now);
  let state: "snapshot" | "catchup" | "ready" | "patching" | "lost" = "snapshot";
  let rows = new Map<string, Row>(), seq = -1, until = -1, channel = "", source = "";
  const clear = () => { state = "lost"; rows.clear(); port.close(); };
  function accept(ticket: unknown) {
    const t = time();
    if (state === "lost" || !port.isLive() || t === null || !port.owns(ticket)) { clear(); return false; }
    // Missing watermark cannot be bypassed by resuming a previously expired port.
    if ((state === "ready" || state === "patching") && t >= until) { clear(); return false; }
    const f = parseFrame(ticket.payload);
    if (!f || (state !== "snapshot" && (f.channel !== channel || f.source !== source))) { clear(); return false; }
    if (state === "snapshot") {
      if (f.type !== "snapshot") { clear(); return false; }
      channel = f.channel; source = f.source; seq = f.seq;
      rows = new Map(f.rows.map(r => [r.occurrence, r]));
      state = "catchup";
    } else if (f.type === "delta") {
      if (f.change.seq !== seq + 1 || !applyChange(rows, f.change)) { clear(); return false; }
      seq = f.change.seq;
      if (state === "ready") state = "patching"; // no paint with a partial post-ready batch
    } else {
      if ((state === "catchup" && f.type !== "ready") ||
          (state !== "catchup" && f.type !== "watermark") || f.type === "snapshot") { clear(); return false; }
      const captured = port.compareHead(seq);
      const checked = time();
      if (captured !== "current" || f.seq !== seq || checked === null || f.until <= checked || f.until - checked > VIEW_TTL
          || [...rows.values()].some(r => r.expiresAt <= checked) || port.compareHead(seq) !== "current") { clear(); return false; }
      until = f.until;
      state = "ready";
    }
    return true;
  }
  function view(): View {
    if (state === "lost") return UNKNOWN;
    if (state === "ready") {
      const captured = port.compareHead(seq);
      const t = time();
      if (captured === "unknown" || t === null || t >= until || [...rows.values()].some(r => r.expiresAt <= t)) {
        clear();
        return UNKNOWN;
      }
      const final = port.compareHead(seq);
      if (final === "unknown") { clear(); return UNKNOWN; }
      return captured === "current" && final === "current"
        ? { kind: "ready", labels: Object.freeze([...rows.values()].map(r => SAMPLE[r.sample])) }
        : UNKNOWN;
    }
    if (!port.isLive()) { clear(); return UNKNOWN; }
    const t = time();
    if (t === null || (state === "patching" && t >= until)) clear();
    return UNKNOWN;
  }
  return Object.freeze({ accept, view, disconnect: clear });
}
