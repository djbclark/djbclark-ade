import { createHash } from "node:crypto";
import { createRequire } from "node:module";

type Listener = () => void;
type Lease = Readonly<{ version: 1 }>;
type Row = Readonly<{ handle: object; label: string; revision: number }>;
type Category = "scope" | "priority" | "clarification";
type Report = {
  version: 1; scopeTag: string; watermark: number;
  rows: { category: Category; occurrence: string; revision: number; expiresAt: number; draftKey: string }[];
};
type Source = { capture(): Report | null; subscribe(fn: Listener): Listener };
type Storage = { getItem(key: string): string | null; setItem(key: string, value: string): void };
type LeaseOptions = {
  storage: Storage;
  now: () => number;
  schedule?: (fn: Listener, delay: number) => unknown;
  cancelTimer?: (timer: unknown) => void;
  onInvalidate: Listener;
};
type Controller = {
  refresh(): Lease | null;
  rows(lease: Lease): Row[] | null;
  readDraft(lease: Lease, handle: object): string | null;
  saveDraft(lease: Lease, handle: object, value: string): boolean;
  disconnect(): void;
  resume(): void;
  close(): void;
};
type ActiveView = { lease: Lease; controller: Controller };
type Card = { label: string; revision: number };
export type Panel = { scope: string } & (
  | { kind: "unknown" }
  | { kind: "idle" }
  | { kind: "card"; total: number; position: number; card: Card; draft: string | null }
  | { kind: "list"; cards: Card[]; position: number }
);

const require = createRequire(import.meta.url);
const { openLeaseConsole } = require("./scratch-console-lease.cjs") as {
  openLeaseConsole(source: Source, options: LeaseOptions): Controller;
};

const MENUS = ["Sample Tools", "Sample Docs"] as const;
const ROW_CATEGORIES: readonly (readonly Category[])[] = [["scope", "priority"], ["clarification", "scope"]];
const HINTS: Readonly<Record<string, string>> = Object.freeze({
  "Scope decision": "Which fictional change should be in scope?",
  "Priority decision": "Which fictional job should go first?",
  "Clarification": "Which wording fits this fictional example?",
});
const digest = (...parts: (string | number)[]) => createHash("sha256").update(JSON.stringify(parts)).digest("hex");

// Hardcoded synthetic authority only; this helper has no daemon, user, or remote entry point.
function makeScope(index: number, now: () => number) {
  let generation = 1, owner = 1, watermark = 1, mode: "rows" | "empty" = "rows";
  let grant = true, verified = true;
  let expiresAt = now() + 30_000;
  const listeners = new Set<Listener>();
  const change = () => { watermark++; for (const fn of [...listeners]) fn(); };
  const source: Source = {
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    capture() {
      if (!grant || !verified) return null; // separately modeled viewer and snapshot checks
      return {
        version: 1, scopeTag: digest("synthetic scope", index, owner), watermark,
        rows: mode === "empty" ? [] : ROW_CATEGORIES[index].map((category, position) => ({
          category, occurrence: digest("synthetic occurrence", index, generation, position),
          revision: 1, expiresAt,
          draftKey: digest("synthetic producer, viewer, owner, occurrence, revision, context",
            index, owner, generation, position, category),
        })),
      };
    },
  };
  return {
    source,
    toggleGrant() { grant = !grant; change(); },
    toggleVerification() { verified = !verified; change(); },
    rotateOwner() { owner++; change(); },
    toggleEmpty() {
      mode = mode === "empty" ? "rows" : "empty";
      if (mode === "rows") { generation++; expiresAt = now() + 30_000; }
      change();
    },
  };
}

export function createOperatorInbox({
  now = Date.now,
  schedule,
  cancelTimer,
  storage,
  invalidate = () => {},
}: Partial<LeaseOptions> & { invalidate?: Listener } = {}) {
  // Scratch memory local to the operator's process; not browser session storage or SQLite.
  const drafts = new Map<string, string>();
  const local = storage ?? {
    getItem: (key: string) => drafts.get(key) ?? null,
    setItem: (key: string, value: string) => {
      if (!drafts.has(key) && drafts.size >= 64) throw new Error("Scratch draft limit");
      drafts.set(key, value);
    },
  };
  let scopeIndex = 0, position = 0, listOpen = false, stopped = false;
  let active: ActiveView | null = null;
  let editing: { view: ActiveView; handle: object } | null = null;
  const scopes = MENUS.map((_, i) => makeScope(i, now));
  const controllers = scopes.map((scope, i) => openLeaseConsole(scope.source, {
    now, schedule, cancelTimer, storage: local,
    onInvalidate() {
      if (i !== scopeIndex || active === null) return;
      active = null;
      invalidate(); // never passes text, row handles, or binding material
    },
  }));

  function refresh() {
    if (stopped) return;
    const controller = controllers[scopeIndex];
    const lease = controller.refresh();
    active = lease ? { lease, controller } : null;
    position = 0;
    listOpen = false;
  }
  function current() {
    const view = active;
    if (!view) return null;
    const rows = view.controller.rows(view.lease);
    return rows && active === view ? { view, rows } : null;
  }
  function panel(): Panel {
    const scope = MENUS[scopeIndex];
    const data = current();
    if (!data) return { kind: "unknown", scope };
    if (data.rows.length === 0) return { kind: "idle", scope };
    const cardOf = ({ label, revision }: Row): Card => ({ label, revision });
    if (listOpen) return { kind: "list", scope, cards: data.rows.map(cardOf), position };
    const row = data.rows[position];
    const draft = data.view.controller.readDraft(data.view.lease, row.handle);
    if (!current() || active !== data.view) return { kind: "unknown", scope };
    return { kind: "card", scope, card: cardOf(row), position, total: data.rows.length, draft };
  }
  function move(delta: -1 | 1) {
    const data = current();
    if (!data || data.rows.length === 0) return;
    position = (position + delta + data.rows.length) % data.rows.length;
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
    if (stopped) return;
    controllers[scopeIndex].disconnect();
    scopeIndex = (scopeIndex + 1) % MENUS.length;
    controllers[scopeIndex].resume();
    refresh();
  }
  function beginDraft() {
    const data = current();
    if (editing || listOpen || !data?.rows.length) return false;
    editing = { view: data.view, handle: data.rows[position].handle };
    return true;
  }
  function completeDraft(text: string) {
    const target = editing;
    editing = null;
    const data = target && current();
    if (!data || listOpen || data.view !== target.view || data.rows[position]?.handle !== target.handle) return false;
    return target.view.controller.saveDraft(target.view.lease, target.handle, text);
  }
  function cancelDraft() { editing = null; }
  function fixture(event: "grant" | "inventory" | "owner" | "empty") {
    if (stopped) return;
    const scope = scopes[scopeIndex];
    switch (event) {
      case "grant": scope.toggleGrant(); break;
      case "inventory": scope.toggleVerification(); break;
      case "owner": scope.rotateOwner(); break;
      case "empty": scope.toggleEmpty(); break;
    }
    refresh();
  }
  function close() {
    stopped = true;
    active = null;
    editing = null;
    for (const controller of controllers) controller.close();
    drafts.clear();
  }
  refresh();
  return Object.freeze({ refresh, panel, move, toggleList, select, switchScope, beginDraft, completeDraft,
    cancelDraft, fixture, close });
}

// Never emit local draft control characters as terminal commands.
const quoteDraft = (value: string) => JSON.stringify(value).replace(
  /[\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/gu,
  char => "\\u" + char.charCodeAt(0).toString(16).padStart(4, "0"),
);

export function formatPanel(panel: Panel): string {
  const heading = [
    "ADE questions | read-only scratch fixture",
    "Scope: " + panel.scope + " | Outside this scope: unknown",
    "Live Paseo producer verification: pending (synthetic data only).",
    "",
  ];
  switch (panel.kind) {
    case "unknown":
      return [...heading, "Questions: unknown. This is not an empty queue.",
        "Could not verify a current authorized snapshot. No question or draft displayed.",
        "Press r to check again, or s to switch scope."].join("\n");
    case "idle":
      return [...heading, "No questions in this verified sample scope.",
        "Agent activity: unknown (no status feed).",
        "Resources: unknown (no telemetry).",
        "ETA: unknown (no estimate)."].join("\n");
    case "list":
      return [...heading, "Questions: " + panel.cards.length + " pending in this scope.",
        ...panel.cards.map((c, i) => (i + 1) + ". " + c.label + " (revision " + c.revision + ")"
          + (panel.position === i ? " [selected]" : "")),
        "Type a number to open one question, or l to return."].join("\n");
    case "card": {
      const draft = panel.draft === null ? "Draft unavailable" :
        panel.draft === "" ? "Draft (local only): empty" : "Draft (local only): " + quoteDraft(panel.draft);
      return [...heading, "Question " + (panel.position + 1) + " of " + panel.total,
        panel.card.label + " | revision " + panel.card.revision, HINTS[panel.card.label] ?? "Sample question.",
        draft, "No answer or approval controls."].join("\n");
    }
  }
}
