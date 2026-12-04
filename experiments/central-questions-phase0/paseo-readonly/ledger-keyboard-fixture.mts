import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
import { openCanaryLedger, openCanaryMirror } from "./canary-ledger.mts";
import type { Port } from "./canary-ledger.mts";
import { applyChange, hash, nat, parseFrame, SAMPLE } from "./canary-ledger-protocol.mts";
import type { Row, Sample } from "./canary-ledger-protocol.mts";
import type { Panel } from "./operator-inbox.mts";

type Timer = unknown;
type Listener = () => void;
type Lease = Readonly<{ version: 1 }>;
type ProjectedRow = { handle: object; label: string; revision: number };
type Ticket = NonNullable<ReturnType<Port["start"]>>[number];
type ScopeIndex = 0 | 1;
type ViewerIndex = 0 | 1;
type Report = {
  version: 1; scopeTag: string; watermark: number;
  rows: { occurrence: string; category: Sample; revision: number; expiresAt: number; draftKey: string }[];
};
type Source = { capture(): Report | null; subscribe(fn: Listener): Listener };
type Controller = {
  refresh(): Lease | null;
  rows(lease: Lease): ProjectedRow[] | null;
  readDraft(lease: Lease, handle: object): string | null;
  saveDraft(lease: Lease, handle: object, value: string): boolean;
  close(): void;
};
type DraftWrite = { view: Session; staged?: { key: string; value: string } };
type LeaseOptions = {
  storage: { getItem(key: string): string | null; setItem(key: string, value: string): void };
  now: () => number;
  schedule(fn: Listener, delay: number): Timer;
  cancelTimer(timer: Timer): void;
  onInvalidate: Listener;
};
type Bridge = ReturnType<typeof bindPort>;
type Session = {
  port: Port;
  bridge: Bridge;
  controller: Controller;
  revoke: Listener;
  lease: Lease | null;
  leaseUntil: number | null;
};
const require = createRequire(import.meta.url);
const { openLeaseConsole } = require("./scratch-console-lease.cjs") as {
  openLeaseConsole(source: Source, options: LeaseOptions): Controller;
};
const SCOPES = ["scope-a", "scope-b"] as const;
const LABELS = ["Sample Tools", "Sample Docs"] as const;
const monotonicEpochMs = () => Math.floor(performance.timeOrigin + performance.now());

/*
 * Projection only. All ticket/stream/authority decisions go through the existing
 * ledger mirror. This private shadow extracts opaque stable draft fields from
 * exactly those immutable tickets; it never turns parsed data into authority.
 */
function bindPort(port: Port, binding: string, now: () => number) {
  const mirror = openCanaryMirror(port, { now });
  let mark: { scopeTag: string; seq: number; until: number } | null = null;
  let rows = new Map<string, Row>(), closed = false;
  const listeners = new Set<Listener>();
  const changed = () => { for (const fn of [...listeners]) fn(); };
  function close() {
    if (closed) return;
    closed = true;
    mark = null;
    rows.clear();
    mirror.disconnect();
    changed();
    listeners.clear();
  }
  function accept(ticket: unknown): "marker" | "staged" | null {
    if (closed || !mirror.accept(ticket) || !port.owns(ticket)) { close(); return null; }
    const packet = parseFrame(ticket.payload);
    if (!packet) { close(); return null; }
    mark = null;
    switch (packet.type) {
      case "snapshot": rows = new Map(packet.rows.map(row => [row.occurrence, row])); break;
      case "delta":
        if (!applyChange(rows, packet.change)) { close(); return null; }
        break;
      case "ready":
      case "watermark":
        mark = { scopeTag: hash("ledger-keyboard-scope-v1", binding, packet.source),
          seq: packet.seq, until: packet.until };
        break;
    }
    changed();
    return mark ? "marker" : "staged";
  }
  function capture(): Report | null {
    const stamp = mark;
    if (closed || !stamp) return null;
    const visible = mirror.view();
    if (closed || mark !== stamp || visible.kind !== "ready") return null;
    const current = [...rows.values()];
    if (current.length !== visible.labels.length ||
        current.some((row, i) => SAMPLE[row.sample] !== visible.labels[i])) return null;
    const head = port.compareHead(stamp.seq);
    const checked = now();
    if (head !== "current" || !nat(checked) || checked >= stamp.until || closed || mark !== stamp) return null;
    return { version: 1, scopeTag: stamp.scopeTag, watermark: stamp.seq + 1,
      rows: current.map(row => ({ occurrence: row.occurrence, category: row.sample, revision: row.revision,
        expiresAt: row.expiresAt,
        draftKey: hash("ledger-keyboard-decision-v1", stamp.scopeTag, row.occurrence, row.revision, row.sample) })),
    };
  }
  const source: Source = {
    capture,
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
  };
  function finalFence(originalUntil: number) {
    const stamp = mark;
    if (!stamp || closed) return "unknown";
    const verified = port.compareHead(stamp.seq);
    const checked = now(); // the last SQLite lookup may consume the entire view lifetime
    if (!nat(checked) || checked >= Math.min(originalUntil, stamp.until)) return "expired";
    return verified === "current" && !closed && mark === stamp ? "current" : "unknown";
  }
  return { source, accept, close, finalFence, deadline: () => mark?.until ?? null };
}

interface Options {
  now?: () => number;
  schedule?: (fn: Listener, delay: number) => Timer;
  cancelTimer?: (timer: Timer) => void;
  invalidate?: Listener;
  // Only for isolated fixture tests. The terminal entry always uses :memory:.
  path?: string;
}

/**
 * Private fixture administrator and synthetic operator are deliberately separate
 * surfaces. The two viewer slots are locally pre-enrolled test principals, not
 * identities asserted by the ledger wire, its question text, or keyboard input.
 */
export function createLedgerKeyboardFixture({
  now: readTime = monotonicEpochMs, schedule = setTimeout,
  cancelTimer = timer => clearTimeout(timer as ReturnType<typeof setTimeout>),
  invalidate = () => {}, path = ":memory:",
}: Options = {}) {
  let clockFloor = -1;
  const now = () => {
    const t = readTime();
    if (!nat(t) || t < clockFloor) return NaN;
    clockFloor = t;
    return t;
  };
  let ledger = openCanaryLedger(path, { now });
  let writerGeneration = 1;
  const domain = randomUUID(); // prevents collisions between separate fixture instances with identical synthetic hashes
  const viewers = [Object.freeze({}), Object.freeze({})] as const;
  const viewerPolicy = new Map([
    [viewers[0], new Set<ScopeIndex>([0, 1])],
    [viewers[1], new Set<ScopeIndex>([0])],
  ]);
  let selectedViewer = viewers[0], selectedScope: ScopeIndex = 0;
  const producerSlots = SCOPES.map(() => ({ epoch: 0, handle: null as object | null, receipts: [] as object[], count: 0 }));
  const producerChanges = [0, 0]; // cheap same-process guard against re-entrant fixture mutation at the final clock sample
  const drafts = new Map<string, string>();
  let active: Session | null = null, position = 0, listOpen = false, closed = false;
  let generation = 0;
  let editing: { view: Session; lease: Lease; handle: object } | null = null;
  let pendingWrite: DraftWrite | null = null;

  function disconnect() {
    generation++;
    const previous = active;
    active = null;
    editing = null;
    pendingWrite = null;
    position = 0;
    listOpen = false;
    if (!previous) return;
    previous.revoke();
    previous.bridge.close();
    previous.controller.close();
    invalidate();
  }
  function connect() {
    const scope = selectedScope, viewer = selectedViewer, attempt = generation + 1;
    const grantLedger = ledger, grantWriter = writerGeneration;
    disconnect(); // disconnect callbacks may change the supplied viewer; do not retry as that viewer
    const authorized = () => !closed && generation === attempt && scope === selectedScope && viewer === selectedViewer &&
      ledger === grantLedger && writerGeneration === grantWriter && viewerPolicy.get(viewer)?.has(scope) === true;
    if (!authorized()) return false;
    const grant = grantLedger.grantViewer(SCOPES[scope]);
    if (!grant) return false;
    if (!authorized()) { grantLedger.revokeViewer(grant); return false; }
    const port = grantLedger.open(grant);
    if (!port || !authorized()) { grantLedger.revokeViewer(grant); return false; }
    const binding = hash("ledger-keyboard-viewer-v1", domain, grantWriter,
      viewers.indexOf(viewer), SCOPES[scope]);
    const bridge = bindPort(port, binding, now);
    let joined: Session | null = null;
    const controller = openLeaseConsole(bridge.source, {
      now,
      storage: {
        getItem(key) {
          if (!joined || joined !== active || !authorized()) throw new Error("Stale fixture draft read");
          return drafts.get(key) ?? null;
        },
        setItem(key, value) {
          if (!joined || joined !== active || pendingWrite?.view !== joined || !authorized())
            throw new Error("Stale fixture draft write");
          pendingWrite.staged = { key, value }; // delayed until the final current-view check below
        },
      },
      schedule(fn, delay) {
        const original = bridge.deadline(), checked = now();
        // In particular, an empty UI lease must not outlast an earlier Ready
        // deadline just because the local controller acquired it later.
        if (original === null || !nat(checked) || checked >= original) { fn(); return null; }
        return schedule(fn, Math.min(delay, original - checked));
      },
      cancelTimer,
      onInvalidate() {
        if (active !== joined || !joined) return;
        joined.lease = null;
        joined.leaseUntil = null;
        editing = null;
        position = 0;
        listOpen = false;
        invalidate();
      },
    });
    active = joined = { port, bridge, controller, revoke: () => grantLedger.revokeViewer(grant), lease: null, leaseUntil: null };
    return true;
  }
  function deliver(ticket: unknown) {
    const session = active;
    if (!session) return false;
    const result = session.bridge.accept(ticket);
    if (!result || active !== session) return false;
    if (result === "marker" && !session.lease) {
      const until = session.bridge.deadline();
      const lease = until === null ? null : session.controller.refresh();
      if (active === session) {
        session.lease = lease;
        session.leaseUntil = lease ? until : null;
      }
    }
    return true;
  }
  function initialTickets(): readonly Ticket[] | null {
    const tickets = active?.port.start();
    if (!tickets) disconnect();
    return tickets ?? null;
  }
  function followingTickets(): readonly Ticket[] | null {
    const tickets = active?.port.poll();
    if (!tickets) disconnect();
    return tickets ?? null;
  }
  function refresh() {
    if (!connect()) return false;
    const tickets = initialTickets();
    return !!tickets && tickets.every(deliver) && !!current();
  }
  function current() {
    const view = active, lease = view?.lease, until = view?.leaseUntil;
    if (!view || !lease || until == null) return null;
    const scope = selectedScope, change = producerChanges[scope];
    const rows = view.controller.rows(lease);
    if (!rows || active !== view || view.lease !== lease || view.leaseUntil !== until) return null;
    const result = view.bridge.finalFence(until);
    if (result === "expired" && active === view && view.lease === lease) disconnect();
    return result === "current" && active === view && view.lease === lease &&
      view.leaseUntil === until && selectedScope === scope && producerChanges[scope] === change
      ? { view, lease, rows } : null;
  }
  function panel(): Panel {
    const scope = LABELS[selectedScope];
    const data = current();
    if (!data) return { kind: "unknown", scope };
    if (!data.rows.length) return { kind: "idle", scope };
    const cardOf = ({ label, revision }: ProjectedRow) => ({ label, revision });
    if (listOpen) return { kind: "list", scope, cards: data.rows.map(cardOf), position };
    const row = data.rows[position];
    if (!row) return { kind: "unknown", scope };
    const draft = data.view.controller.readDraft(data.lease, row.handle);
    const checked = current();
    if (!checked || checked.view !== data.view || checked.lease !== data.lease ||
        checked.rows[position]?.handle !== row.handle) return { kind: "unknown", scope };
    return { kind: "card", scope, card: cardOf(row), position, total: data.rows.length, draft };
  }
  function move(delta: -1 | 1) {
    const data = current();
    if (data?.rows.length) position = (position + delta + data.rows.length) % data.rows.length;
  }
  function toggleList() { if (current()?.rows.length) listOpen = !listOpen; }
  function select(slot: number) {
    const data = current();
    if (!listOpen || !data || !Number.isInteger(slot) || slot < 1 || slot > data.rows.length) return false;
    position = slot - 1;
    listOpen = false;
    return true;
  }
  function switchScope() {
    const from = selectedScope, viewer = selectedViewer, attempt = generation + 1;
    disconnect();
    if (generation !== attempt || selectedScope !== from || selectedViewer !== viewer) return false;
    selectedScope = from === 0 ? 1 : 0;
    return refresh();
  }
  function beginDraft() {
    const data = current(), row = data?.rows[position];
    if (editing || listOpen || !data || !row) return false;
    editing = { view: data.view, lease: data.lease, handle: row.handle };
    return true;
  }
  function completeDraft(text: string) {
    const target = editing;
    editing = null;
    const data = target && current();
    if (!data || listOpen || data.view !== target.view || data.lease !== target.lease ||
        data.rows[position]?.handle !== target.handle) return false;
    const attempt: DraftWrite = { view: data.view };
    pendingWrite = attempt;
    try {
      const saved = data.view.controller.saveDraft(data.lease, target.handle, text);
      const checked = current();
      if (!saved || !attempt.staged || pendingWrite !== attempt || checked?.view !== target.view ||
          checked.lease !== target.lease || checked.rows[position]?.handle !== target.handle) return false;
      const { key, value } = attempt.staged;
      if (!drafts.has(key) && drafts.size >= 64) return false;
      drafts.set(key, value);
      return true;
    } finally { if (pendingWrite === attempt) pendingWrite = null; }
  }

  // Synthetic controls. No UI input resolves a question or calls these mutations.
  function raise(scope: ScopeIndex, sample: Sample) {
    const p = producerSlots[scope];
    if (!p.handle || closed) return false;
    producerChanges[scope]++;
    const entry = ledger.enqueue(p.handle, { sample, retryKey: "sample-" + (++p.count) });
    if (!entry || entry.status !== "recorded") return false;
    p.receipts.push(entry.receipt);
    return true;
  }
  function withdraw(scope: ScopeIndex, slot: number) {
    const p = producerSlots[scope], receipt = p.receipts[slot];
    if (!p.handle || !receipt || closed) return false;
    producerChanges[scope]++;
    return ledger.withdraw(p.handle, receipt);
  }
  function enroll(scope: ScopeIndex) {
    if (closed) return false;
    const p = producerSlots[scope];
    const epoch = ++p.epoch;
    producerChanges[scope]++;
    p.handle = ledger.enroll({ scope: SCOPES[scope], owner: "sample-owner-" + epoch, ownerEpoch: epoch,
      producer: "sample-producer", incarnation: "sample-launch-" + writerGeneration + "-" + epoch });
    p.receipts.length = 0;
    return !!p.handle && ledger.witness(p.handle);
  }
  function projectViewer(viewer: ViewerIndex) {
    disconnect();
    selectedViewer = viewers[viewer];
  }
  function setAllowed(viewer: ViewerIndex, scope: ScopeIndex, allowed: boolean) {
    const key = viewers[viewer], policy = viewerPolicy.get(key);
    if (!policy) return;
    if (allowed) policy.add(scope);
    else {
      policy.delete(scope);
      if (selectedViewer === key && selectedScope === scope) disconnect();
    }
  }
  function restartWriter() {
    if (closed) return;
    const before = ledger;
    ledger = openCanaryLedger(path, { now });
    writerGeneration++;
    before.close();
    for (const p of producerSlots) { p.handle = null; p.receipts.length = 0; }
    disconnect();
  }
  function close() {
    if (closed) return;
    closed = true;
    disconnect();
    ledger.close();
    drafts.clear();
  }

  for (const s of [0, 1] as const) {
    enroll(s);
    raise(s, s === 0 ? "scope" : "clarification");
    raise(s, s === 0 ? "priority" : "scope");
  }
  return Object.freeze({
    ui: Object.freeze({ panel, move, toggleList, select, switchScope, beginDraft, completeDraft,
      cancelDraft() { editing = null; }, refresh, disconnect, close }),
    testHost: Object.freeze({ connect, initialTickets, followingTickets, deliver, raise, withdraw, enroll,
      projectViewer, setAllowed, restartWriter }),
  });
}
