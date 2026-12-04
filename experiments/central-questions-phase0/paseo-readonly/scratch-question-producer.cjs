"use strict";

// Scratch fixture exclusively for an in-process Paseo test daemon and mock provider.
// No installation, socket, request handler, provider call, or agent write here.
const { createHmac, randomBytes } = require("node:crypto");
const { createProducerOverview } = require("./producer-contract.cjs");
const { openLeaseConsole } = require("./scratch-console-lease.cjs");
const sourcesForConsole = new WeakMap();

const MAX_PENDING = 8;
const MAX_OCCURRENCES = 32;
const MAX_REQUEST_BYTES = 8_192;
const TTL_MS = 30_000;
const unknown = () => ({ coverage: "unknown", pending: null });
const safeId = s => typeof s === "string" && /^[A-Za-z0-9_-]{1,96}$/.test(s);
const opaque = s => typeof s === "string" && /^[a-f0-9]{64}$/.test(s);
const epoch = n => Number.isSafeInteger(n) && n >= 0;
const kinds = new Set(["question", "tool", "plan", "mode", "other"]);
const categories = new Set(["clarification", "priority", "scope"]);
const policyKeys = ["host", "daemonId", "workspaceId", "agentId", "owner", "ownerEpoch", "category"];
const policyValues = p => policyKeys.map(k => p[k]);
function isPolicy(p) {
  return p && typeof p.host === "string" && /^[a-z0-9][a-z0-9_-]{0,47}$/.test(p.host) && safeId(p.daemonId)
    && safeId(p.workspaceId) && safeId(p.agentId) && opaque(p.owner)
    && epoch(p.ownerEpoch) && categories.has(p.category);
}

// Canonicalizes plain JSON only. Restrict the fixture to bounded data before
// hashing. It never logs or forwards native request content, even on failure.
function canonicalRequest(v) {
  let count = 0, total = 0;
  const chunks = [];
  const put = s => {
    total += Buffer.byteLength(s);
    if (total > MAX_REQUEST_BYTES) throw Error("request bound");
    chunks.push(s);
  };
  function item(value, depth) {
    if (++count > 256 || depth > 8) throw Error("request bound");
    if (typeof value === "string") {
      if (value.length > 2_048) throw Error("request bound");
      put(JSON.stringify(value)); return;
    }
    if (value === null || typeof value === "boolean"
        || (typeof value === "number" && Number.isFinite(value))) {
      put(JSON.stringify(value)); return;
    }
    if (Array.isArray(value)) {
      if (value.length > 32) throw Error("request bound");
      put("[");
      for (let n = 0; n < value.length; n++) {
        if (n) put(",");
        const d = Object.getOwnPropertyDescriptor(value, String(n));
        if (!d || !Object.hasOwn(d, "value")) throw Error("non-JSON item");
        item(d.value, depth + 1);
      }
      put("]"); return;
    }
    if (typeof value !== "object" || Object.getPrototypeOf(value) !== Object.prototype) {
      throw Error("non-JSON object");
    }
    const keys = Object.keys(value).sort();
    if (keys.length > 32) throw Error("request bound");
    put("{");
    keys.forEach((k, i) => {
      if (k.length > 96) throw Error("request bound");
      const d = Object.getOwnPropertyDescriptor(value, k);
      if (!d || !Object.hasOwn(d, "value")) throw Error("non-JSON item");
      if (i) put(",");
      put(JSON.stringify(k)); put(":"); item(d.value, depth + 1);
    });
    put("}");
  }
  item(v, 0);
  return chunks.join("");
}

/**
 * The process operator owns daemon and lookupPolicy; there is no ingress on
 * this object. Native console frames cannot call the projector's private source.
 */
function openScratchProducer(daemon, agentId, lookupPolicy, now = Date.now, { authority = null } = {}) {
  const fail = () => Object.freeze({ view: unknown, close() {}, evidence: () => null });
  let initial;
  let pin;
  try {
    const policy = lookupPolicy(agentId);
    if (!isPolicy(policy) || policy.agentId !== agentId || policy.daemonId !== daemon.getServerId()) return fail();
    pin = Object.freeze(Object.fromEntries(policyKeys.map(k => [k, policy[k]])));
    initial = daemon.agentManager.getAgent(agentId);
    if (!initial || initial.id !== agentId || initial.workspaceId !== pin.workspaceId
        || initial.provider !== "mock" || initial.internal || !initial.session || !safeId(initial.session.id)
        || !(initial.pendingPermissions instanceof Map) || initial.pendingPermissions.size !== 0) return fail();
  } catch { return fail(); }

  const pinnedValues = policyValues(pin);
  const session = initial.session;
  const sessionId = session.id;
  const key = randomBytes(32);
  const hash = x => createHmac("sha256", key).update(x).digest("hex");
  const source = Object.freeze({});
  const producer = hash(JSON.stringify(["scratch-question-producer", pin.daemonId]));
  // Opaque binding to the enrolled process, workspace, mock seat, selected
  // owner generation and exact local session object checked again below.
  const producerSession = hash(JSON.stringify([pinnedValues, sessionId]));
  const projection = createProducerOverview([{
    source, host: pin.host, producer, producerSession,
    owner: pin.owner, ownerEpoch: pin.ownerEpoch, categories: [pin.category],
  }], { now });
  const recorded = new Map();
  const listeners = new Set(), viewerTags = new WeakMap();
  const notify = () => {
    for (const listener of [...listeners]) {
      try { listener(); } catch { /* display must not affect the daemon */ }
    }
  };
  let minted = 0, retired = 0, maxRetiredRevision = 0, watermark = 0;
  let lost = false, witnessedStream = false, authorityReady = false;
  let unsubscribe = () => {}, stopAuthority = () => {};
  const clear = () => {
    if (lost) return;
    lost = true;
    projection.disconnect(source);
    recorded.clear();
    unsubscribe();
    stopAuthority();
    key.fill(0);
    notify();
    listeners.clear();
  };
  function current() {
    try {
      const policy = lookupPolicy(agentId);
      const live = daemon.agentManager.getAgent(agentId);
      if (lost || daemon.getServerId() !== pin.daemonId || !isPolicy(policy)
          || policyValues(policy).some((v, i) => pinnedValues[i] !== v)
          || !live || live.id !== agentId || live.workspaceId !== pin.workspaceId
          || live.provider !== "mock" || live.internal || live.session !== session || live.session.id !== sessionId
          || !(live.pendingPermissions instanceof Map) || live.pendingPermissions.size > MAX_PENDING) return null;
      return live.pendingPermissions;
    } catch { return null; }
  }
  const content = request => {
    if (!request || request.provider !== "mock" || request.kind !== "question"
        || request.name !== "MockQuestions" || !safeId(request.id)) throw Error("unverified question");
    return hash(canonicalRequest(request));
  };
  const write = e => projection.observe(source, Buffer.from(JSON.stringify(e))) === "recorded";
  function onLocalEvent(entry) {
    if (lost || (entry.agentId ?? entry.agent?.id) !== agentId) return;
    const pending = current();
    // Scope loss, rewind or removal can no longer support a complete view.
    if (!pending || entry.type === "agent_removed" || entry.type === "timeline_retirement") return clear();
    if (entry.type !== "agent_stream") return;
    const native = entry.event;
    try {
      if (native.type === "permission_requested") {
        const q = native.request;
        if (!q || !kinds.has(q.kind)) return clear();
        if (q.kind !== "question") return;
        if (pending.get(q.id) !== q || native.provider !== "mock") return clear();
        const digest = content(q);
        const evidence = recorded.get(q.id);
        if (evidence) {
          // This Paseo event cannot attest a replacement revision. Do not
          // turn same-ID changed content into a newer actionable occurrence.
          if (evidence.event.state !== "pending" || evidence.request !== q
              || evidence.event.contentDigest !== digest) clear();
          return;
        }
        if (recorded.size >= MAX_OCCURRENCES) return clear();
        const createdAt = now();
        const e = {
          version: 1, host: pin.host, producer, producerSession, occurrence: randomBytes(32).toString("hex"),
          revision: 1, owner: pin.owner, ownerEpoch: pin.ownerEpoch, createdAt,
          expiresAt: createdAt + TTL_MS, contentDigest: digest, category: pin.category, state: "pending",
        };
        if (!write(e)) return clear();
        recorded.set(q.id, { request: q, event: e });
        minted++;
        witnessedStream = true;
      } else if (native.type === "permission_resolved") {
        const evidence = recorded.get(native.requestId);
        if (!evidence) return;
        if (native.provider !== "mock" || evidence.event.state !== "pending" || pending.has(native.requestId)) return clear();
        const e = { ...evidence.event, revision: evidence.event.revision + 1, state: "retired" };
        if (!write(e)) return clear();
        recorded.set(native.requestId, { request: null, event: e });
        retired++;
        maxRetiredRevision = e.revision;
      }
    } catch { clear(); }
  }
  try {
    unsubscribe = daemon.agentManager.subscribe(entry => {
      if (lost || (entry.agentId ?? entry.agent?.id) !== agentId) return;
      if (!epoch(watermark + 1)) return clear();
      watermark++;
      onLocalEvent(entry);
      if (!lost) notify();
    }, { agentId, replayState: false });
    if (authority && typeof authority.subscribe === "function" && typeof authority.authorize === "function") {
      const stop = authority.subscribe(() => {
        if (!current()) clear();
        else notify(); // viewer grant changed, scope may otherwise be stable
      });
      if (typeof stop === "function") {
        if (lost) stop();
        else { stopAuthority = stop; authorityReady = true; }
      }
    }
  } catch { clear(); }

  function observeLocalScope() {
    const pending = current();
    if (!pending) { clear(); return unknown(); }
    try {
      const present = new Set();
      for (const [id, q] of pending) {
        if (!q || !kinds.has(q.kind)) return unknown();
        if (q.kind !== "question") continue;
        const e = recorded.get(id);
        // The state notification can precede the matching stream notification.
        // In that interval report unknown instead of exposing an unbound row.
        if (!e || e.event.state !== "pending" || e.request !== q || e.event.contentDigest !== content(q)) return unknown();
        present.add(id);
      }
      for (const [id, e] of recorded) {
        if (e.event.state === "pending" && !present.has(id)) return unknown();
      }
      const v = projection.overview();
      if (!Array.isArray(v.pending)) { clear(); return unknown(); }
      if (v.pending.length !== present.size) return unknown();
      return { coverage: "enrolled_mock_seat_only", pending: v.pending };
    } catch { clear(); return unknown(); }
  }

  function authorized(viewer) {
    try {
      return authorityReady && viewer !== null && typeof viewer === "object"
        && authority.authorize(viewer, pin) === true;
    } catch { return false; }
  }
  function captureForViewer(viewer) {
    if (lost || !witnessedStream || !authorized(viewer)) return null;
    try {
      const before = watermark;
      const managerInventory = current();
      if (!managerInventory) { clear(); return null; }
      // A default empty manager map alone is not an authoritative inventory.
      // Require an observed stream transition and a successful complete
      // in-process native mock inventory which agrees with that manager map.
      // No socket data or historic pending array is used for this check.
      const sourceInventory = session.getPendingPermissions();
      if (!Array.isArray(sourceInventory) || Object.getPrototypeOf(sourceInventory) !== Array.prototype
          || sourceInventory.length > MAX_PENDING || sourceInventory.length !== managerInventory.size) return null;
      const ids = new Set();
      for (let i = 0; i < sourceInventory.length; i++) {
        const slot = Object.getOwnPropertyDescriptor(sourceInventory, String(i));
        if (!slot || !Object.hasOwn(slot, "value") || !slot.value || typeof slot.value !== "object") return null;
        const id = Object.getOwnPropertyDescriptor(slot.value, "id");
        if (!id || !Object.hasOwn(id, "value") || !safeId(id.value) || ids.has(id.value)
            || managerInventory.get(id.value) !== slot.value) return null;
        ids.add(id.value);
      }
      const observed = observeLocalScope();
      if (observed.coverage !== "enrolled_mock_seat_only" || lost || before !== watermark
          || current() !== managerInventory || !authorized(viewer)) return null;
      if (!viewerTags.has(viewer)) viewerTags.set(viewer, randomBytes(32).toString("hex"));
      const viewerTag = viewerTags.get(viewer);
      const events = new Map([...recorded.values()].map(e => [e.event.occurrence, e.event]));
      const rows = observed.pending.map(row => {
        const e = events.get(row.occurrence);
        if (!e || e.state !== "pending" || e.revision !== row.revision || e.owner !== pin.owner
            || e.ownerEpoch !== pin.ownerEpoch || e.producerSession !== producerSession
            || !opaque(e.contentDigest)) throw Error("unbound record");
        return { occurrence: e.occurrence, category: e.category, revision: e.revision, expiresAt: e.expiresAt,
          draftKey: hash(JSON.stringify(["scratch-draft-v1", pin.host, producer, producerSession,
            viewerTag, e.owner, e.ownerEpoch, e.occurrence, e.revision, e.contentDigest, e.category])),
        };
      });
      return { version: 1, scopeTag: producerSession, watermark: before, rows };
    } catch { return null; } // read errors are unknown, never a known-empty verdict
  }
  const handle = Object.freeze({
    // A diagnostic snapshot for the authorized caller only; not a renderable
    // lease or a local-draft binding.
    view(viewer) {
      const s = captureForViewer(viewer);
      if (!s) return unknown();
      return { coverage: "enrolled_mock_seat_only", pending: s.rows.map(({ occurrence, category, revision, expiresAt }) => ({
        host: pin.host, occurrence, category, revision, expiresAt,
      })) };
    },
    close: clear,
    evidence: viewer => authorized(viewer) ? { minted, retired, maxRetiredRevision } : null,
  });
  sourcesForConsole.set(handle, {
    capture: captureForViewer,
    subscribe(listener) {
      if (!authorityReady || lost) return null;
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    now,
  });
  return handle;
}

function openScratchConsole(producer, viewer, options = {}) {
  const ops = sourcesForConsole.get(producer);
  const source = ops && {
    capture: () => ops.capture(viewer),
    subscribe: listener => ops.subscribe(listener),
  };
  return openLeaseConsole(source, ops ? { ...options, now: ops.now } : options);
}

module.exports = { openScratchProducer, openScratchConsole };
