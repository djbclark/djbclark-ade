import { createHash } from "node:crypto";
import { request as httpRequest } from "node:http";
import { createRequire } from "node:module";

/**
 * INDEPENDENT QUESTION-ONLY VIEWER CLIENT (DISPOSABLE FIXTURE).
 *
 * Intentionally has ZERO imports from @getpaseo/client, Paseo daemon internals,
 * or private daemon readers. Authenticates strictly with disposable fixture
 * credentials over loopback HTTP or a private Unix socket, composes the
 * existing scratch-console-lease controller for TTL/watermark/draft fencing,
 * and exposes NO answer, approval, tool, or broad daemon read methods.
 */

export const EXPECTED_FIXTURE_NOTICE =
  "DISPOSABLE_QUESTION_ONLY_PROJECTION_FIXTURE_NOT_NATIVE_PASEO_AUTH" as const;
const MAX_RESPONSE_BYTES = 16 * 1024;
const MAX_QUESTIONS = 8; // aligned with scratch-console-lease.cjs MAX_ROWS
const MAX_DRAFTS = 64;
const DEFAULT_TIMEOUT_MS = 3_000;

const PRINCIPAL_RE = /^[a-z0-9][a-z0-9._-]{1,47}$/;
const SCOPE_RE = /^[a-z0-9][a-z0-9:_-]{1,63}$/;
const SAFE_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const TOOL_CALL_RE = /^[A-Za-z0-9._:-]{1,96}$/;
const HEX64_RE = /^[a-f0-9]{64}$/;
const ADMISSION_ID_RE = /^adm_[a-f0-9]{32}$/;
const CATEGORIES = new Set(["clarification", "priority", "scope"] as const);

export type QuestionCategory = "clarification" | "priority" | "scope";

export interface ViewerQuestionnaireOption {
  readonly label: string;
  readonly description: string;
  readonly preview?: string;
}

export interface ViewerQuestionnairePrompt {
  readonly question: string;
  readonly header: string;
  readonly multiSelect: boolean;
  readonly allowOther: boolean;
  readonly options: readonly ViewerQuestionnaireOption[];
}

export interface ViewerNativeQuestionnaire {
  readonly questions: readonly ViewerQuestionnairePrompt[];
}

export interface VerifiedCardBinding {
  readonly daemonId: string;
  readonly scopeId: string;
  readonly producerLaunchId: string;
  readonly producerGeneration: number;
  readonly handshakeAttested: true;
  readonly turnId: string;
  readonly toolCallId: string;
  readonly bindingDigest: string;
}

export interface ViewerQuestionCard {
  readonly cardId: string;
  readonly kind: "question";
  readonly category: QuestionCategory;
  readonly revision: number;
  readonly binding: VerifiedCardBinding;
  readonly rpcDialogId: string;
  readonly questionnaire: ViewerNativeQuestionnaire;
}

export interface ViewerCredentials {
  principalId: string;
  secret: string;
  scopeId: string;
}

export interface TransportRequest {
  method: "GET" | "POST";
  path: string;
  headers?: Record<string, string>;
  body?: string;
  signal?: AbortSignal;
}

export interface TransportResponse {
  status: number;
  bodyText: string;
}

export interface ViewerTransport {
  request(req: TransportRequest): Promise<TransportResponse>;
}

type Listener = () => void;
type Lease = Readonly<{ version: 1 }>;
type LeaseRow = Readonly<{ handle: object; label: string; revision: number }>;
type LeaseReport = {
  version: 1;
  scopeTag: string;
  watermark: number;
  rows: {
    occurrence: string;
    category: QuestionCategory;
    revision: number;
    expiresAt: number;
    draftKey: string;
  }[];
};
type LeaseController = {
  refresh(): Lease | null;
  rows(lease: Lease): LeaseRow[] | null;
  readDraft(lease: Lease, handle: object): string | null;
  saveDraft(lease: Lease, handle: object, value: string): boolean;
  disconnect(): void;
  resume(): void;
  close(): void;
};

const require = createRequire(import.meta.url);
const { openLeaseConsole } = require("./scratch-console-lease.cjs") as {
  openLeaseConsole(
    source: { capture(): LeaseReport | null; subscribe(fn: Listener): Listener },
    options: {
      storage: { getItem(key: string): string | null; setItem(key: string, value: string): void };
      now: () => number;
      schedule?: (fn: Listener, delay: number) => unknown;
      cancelTimer?: (timer: unknown) => void;
      onInvalidate?: Listener;
    },
  ): LeaseController;
};

const safeNat = (n: unknown): n is number =>
  typeof n === "number" && Number.isSafeInteger(n) && n >= 0;

const isPlainObject = (v: unknown): v is Record<string, unknown> => {
  if (!v || typeof v !== "object" || Array.isArray(v)) return false;
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null;
};

function hasExactKeys(v: unknown, keys: readonly string[]): v is Record<string, unknown> {
  if (!isPlainObject(v)) return false;
  const own = Reflect.ownKeys(v);
  return own.length === keys.length && keys.every((k) => Object.hasOwn(v, k));
}

function sha256Hex(...parts: Array<string | number | boolean>): string {
  return createHash("sha256").update(JSON.stringify(parts), "utf8").digest("hex");
}

function noControlChars(s: string, allowNewline = false): boolean {
  return allowNewline ? !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(s) : !/[\x00-\x1f\x7f]/.test(s);
}

function validateQuestionnaire(raw: unknown): ViewerNativeQuestionnaire | null {
  if (!hasExactKeys(raw, ["questions"]) || !Array.isArray(raw.questions)) return null;
  if (raw.questions.length < 1 || raw.questions.length > 4) return null;
  const seenQ = new Set<string>();
  const questions: ViewerQuestionnairePrompt[] = [];
  for (const item of raw.questions) {
    if (!hasExactKeys(item, ["question", "header", "multiSelect", "allowOther", "options"])) return null;
    if (
      typeof item.question !== "string" ||
      item.question.length < 1 ||
      item.question.length > 512 ||
      !noControlChars(item.question, true) ||
      seenQ.has(item.question)
    ) {
      return null;
    }
    seenQ.add(item.question);
    if (
      typeof item.header !== "string" ||
      item.header.length < 1 ||
      item.header.length > 32 ||
      !noControlChars(item.header) ||
      typeof item.multiSelect !== "boolean" ||
      typeof item.allowOther !== "boolean" ||
      !Array.isArray(item.options) ||
      item.options.length < 2 ||
      item.options.length > 4
    ) {
      return null;
    }
    const seenLabels = new Set<string>();
    const options: ViewerQuestionnaireOption[] = [];
    for (const opt of item.options) {
      if (!isPlainObject(opt)) return null;
      const keys = Reflect.ownKeys(opt);
      if (keys.length < 2 || keys.length > 3) return null;
      for (const k of keys) {
        if (k !== "label" && k !== "description" && k !== "preview") return null;
      }
      if (
        typeof opt.label !== "string" ||
        opt.label.length < 1 ||
        opt.label.length > 80 ||
        !noControlChars(opt.label) ||
        seenLabels.has(opt.label) ||
        typeof opt.description !== "string" ||
        opt.description.length > 256 ||
        !noControlChars(opt.description, true)
      ) {
        return null;
      }
      seenLabels.add(opt.label);
      const frozenOpt: ViewerQuestionnaireOption =
        opt.preview !== undefined
          ? (() => {
              if (
                typeof opt.preview !== "string" ||
                opt.preview.length > 512 ||
                !noControlChars(opt.preview, true)
              ) {
                return null as unknown as ViewerQuestionnaireOption;
              }
              return Object.freeze({
                label: opt.label,
                description: opt.description,
                preview: opt.preview,
              });
            })()
          : Object.freeze({ label: opt.label, description: opt.description });
      if (!frozenOpt) return null;
      options.push(frozenOpt);
    }
    questions.push(
      Object.freeze({
        question: item.question,
        header: item.header,
        multiSelect: item.multiSelect,
        allowOther: item.allowOther,
        options: Object.freeze(options),
      }),
    );
  }
  return Object.freeze({ questions: Object.freeze(questions) });
}

function validateCard(raw: unknown, expectedScopeId: string): ViewerQuestionCard | null {
  if (
    !hasExactKeys(raw, [
      "cardId",
      "kind",
      "category",
      "revision",
      "binding",
      "rpcDialogId",
      "questionnaire",
    ])
  ) {
    return null;
  }
  if (
    raw.kind !== "question" ||
    typeof raw.category !== "string" ||
    !CATEGORIES.has(raw.category as QuestionCategory) ||
    !safeNat(raw.revision) ||
    raw.revision < 1
  ) {
    return null;
  }
  if (
    !hasExactKeys(raw.binding, [
      "daemonId",
      "scopeId",
      "producerLaunchId",
      "producerGeneration",
      "handshakeAttested",
      "turnId",
      "toolCallId",
      "bindingDigest",
    ])
  ) {
    return null;
  }
  const b = raw.binding;
  if (
    typeof b.daemonId !== "string" ||
    !SAFE_ID_RE.test(b.daemonId) ||
    typeof b.scopeId !== "string" ||
    b.scopeId !== expectedScopeId ||
    typeof b.producerLaunchId !== "string" ||
    !HEX64_RE.test(b.producerLaunchId) ||
    !safeNat(b.producerGeneration) ||
    b.producerGeneration < 1 ||
    b.handshakeAttested !== true ||
    typeof b.turnId !== "string" ||
    !SAFE_ID_RE.test(b.turnId) ||
    typeof b.toolCallId !== "string" ||
    !TOOL_CALL_RE.test(b.toolCallId) ||
    typeof b.bindingDigest !== "string" ||
    !HEX64_RE.test(b.bindingDigest)
  ) {
    return null;
  }

  const expectedCardId = `rpiv-question:${b.toolCallId}`;
  if (typeof raw.cardId !== "string" || raw.cardId !== expectedCardId) return null;
  if (
    typeof raw.rpcDialogId !== "string" ||
    !SAFE_ID_RE.test(raw.rpcDialogId) ||
    raw.rpcDialogId === b.toolCallId ||
    raw.rpcDialogId === raw.cardId
  ) {
    return null;
  }
  const questionnaire = validateQuestionnaire(raw.questionnaire);
  if (!questionnaire) return null;

  const expectedDigest = sha256Hex(
    "qov-binding-v1",
    b.daemonId,
    b.scopeId,
    b.producerLaunchId,
    b.producerGeneration,
    b.turnId,
    b.toolCallId,
    raw.cardId,
    JSON.stringify(questionnaire),
  );
  if (b.bindingDigest !== expectedDigest) return null;

  return Object.freeze({
    cardId: raw.cardId,
    kind: "question",
    category: raw.category as QuestionCategory,
    revision: raw.revision,
    binding: Object.freeze({
      daemonId: b.daemonId,
      scopeId: b.scopeId,
      producerLaunchId: b.producerLaunchId,
      producerGeneration: b.producerGeneration,
      handshakeAttested: true,
      turnId: b.turnId,
      toolCallId: b.toolCallId,
      bindingDigest: b.bindingDigest,
    }),
    rpcDialogId: raw.rpcDialogId,
    questionnaire,
  });
}

export function createLoopbackHttpTransport(
  target: { baseUrl?: string; socketPath?: string; timeoutMs?: number },
): ViewerTransport {
  const timeoutMs = target.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  let parsedUrl: URL | null = null;
  if (target.socketPath) {
    if (typeof target.socketPath !== "string" || target.socketPath.length === 0) {
      throw new Error("Invalid Unix socket path");
    }
  } else if (target.baseUrl) {
    const u = new URL(target.baseUrl);
    if (u.protocol !== "http:" || u.hostname !== "127.0.0.1" || !u.port || u.pathname !== "/" || u.search || u.hash) {
      throw new Error("Disposable viewer client only connects to http://127.0.0.1:<port>");
    }
    parsedUrl = u;
  } else {
    throw new Error("Either baseUrl (127.0.0.1) or socketPath is required");
  }

  return Object.freeze({
    request(req: TransportRequest): Promise<TransportResponse> {
      return new Promise((resolve, reject) => {
        if (req.signal?.aborted) {
          reject(new Error("aborted"));
          return;
        }
        const headers: Record<string, string> = { ...(req.headers ?? {}) };
        if (req.body !== undefined) {
          headers["Content-Length"] = String(Buffer.byteLength(req.body, "utf8"));
        }
        const options = target.socketPath
          ? {
              socketPath: target.socketPath,
              path: req.path,
              method: req.method,
              headers,
              timeout: timeoutMs,
            }
          : {
              hostname: "127.0.0.1",
              port: Number(parsedUrl!.port),
              path: req.path,
              method: req.method,
              headers,
              timeout: timeoutMs,
            };

        const clientReq = httpRequest(options, (res) => {
          const chunks: Buffer[] = [];
          let total = 0;
          res.on("data", (chunk: Buffer) => {
            total += chunk.byteLength;
            if (total > MAX_RESPONSE_BYTES) {
              clientReq.destroy(new Error("response_too_large"));
              return;
            }
            chunks.push(chunk);
          });
          res.on("end", () => {
            try {
              const bodyText = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
              resolve({ status: res.statusCode ?? 0, bodyText });
            } catch {
              reject(new Error("invalid_utf8_response"));
            }
          });
          res.on("error", reject);
        });

        const onAbort = () => clientReq.destroy(new Error("aborted"));
        req.signal?.addEventListener("abort", onAbort, { once: true });
        clientReq.on("timeout", () => clientReq.destroy(new Error("timeout")));
        clientReq.on("error", (err) => {
          req.signal?.removeEventListener("abort", onAbort);
          reject(err);
        });
        clientReq.on("close", () => {
          req.signal?.removeEventListener("abort", onAbort);
        });

        if (req.body !== undefined) {
          clientReq.write(req.body);
        }
        clientReq.end();
      });
    },
  });
}

export type ViewerPanel =
  | {
      readonly kind: "unknown";
      readonly fixtureNotice: typeof EXPECTED_FIXTURE_NOTICE;
      readonly deliveryMode: "snapshot-only";
      readonly pushVerified: false;
      readonly reason: string;
      readonly scopeId: string | null;
      readonly principalId: string | null;
      readonly questions: null;
    }
  | {
      readonly kind: "idle";
      readonly fixtureNotice: typeof EXPECTED_FIXTURE_NOTICE;
      readonly deliveryMode: "snapshot-only";
      readonly pushVerified: false;
      readonly scopeId: string;
      readonly principalId: string;
      readonly admissionId: string;
      readonly snapshotSeq: number;
      readonly questions: readonly [];
    }
  | {
      readonly kind: "cards";
      readonly fixtureNotice: typeof EXPECTED_FIXTURE_NOTICE;
      readonly deliveryMode: "snapshot-only";
      readonly pushVerified: false;
      readonly scopeId: string;
      readonly principalId: string;
      readonly admissionId: string;
      readonly snapshotSeq: number;
      readonly questions: readonly {
        readonly card: ViewerQuestionCard;
        readonly draft: string | null;
      }[];
    };

export interface QuestionOnlyViewerOptions {
  baseUrl?: string;
  socketPath?: string;
  transport?: ViewerTransport;
  now?: () => number;
  schedule?: (fn: Listener, delay: number) => unknown;
  cancelTimer?: (timer: unknown) => void;
  onInvalidate?: Listener;
}

interface ActiveSession {
  epoch: number;
  admissionId: string;
  token: string;
  principalId: string;
  scopeId: string;
  expiresAt: number;
  snapshotExpiresAt: number | null;
  pendingEffectiveExpiry: number | null;
  refreshingLease: boolean;
  acceptedSnapshotSeq: number;
  controller: LeaseController;
  notifySource: Listener;
  setPendingReport: (report: LeaseReport | null) => void;
  lease: Lease | null;
  cards: readonly { handle: object; card: ViewerQuestionCard }[];
  abortController: AbortController;
}

export interface QuestionOnlyViewerClient {
  connectAndSnapshot(credentials: ViewerCredentials): Promise<ViewerPanel>;
  refresh(): Promise<ViewerPanel>;
  disconnect(reason?: string): void;
  signOutAndDisconnect(): Promise<void>;
  close(): void;
  panel(): ViewerPanel;
  readDraft(cardIndex: number): string | null;
  saveDraft(cardIndex: number, text: string): boolean;
  status(): Readonly<{
    connected: boolean;
    closed: boolean;
    connectionEpoch: number;
    admissionId: string | null;
    principalId: string | null;
    scopeId: string | null;
    lastReason: string;
    deliveryMode: "snapshot-only";
    pushVerified: false;
    draftStorageEntries: number;
    draftStorageReads: number;
  }>;
}

export function createQuestionOnlyViewerClient(
  options: QuestionOnlyViewerOptions,
): QuestionOnlyViewerClient {
  const transport =
    options.transport ??
    createLoopbackHttpTransport({
      baseUrl: options.baseUrl,
      socketPath: options.socketPath,
    });
  const readClock = options.now ?? Date.now;
  let clockFloor = -1;
  const now = (): number => {
    const t = readClock();
    if (!safeNat(t) || t < clockFloor) return NaN;
    clockFloor = t;
    return t;
  };
  const onInvalidate = options.onInvalidate ?? (() => {});
  const scheduleFn = options.schedule ?? ((fn: Listener, delay: number) => setTimeout(fn, delay));
  const cancelTimerFn =
    options.cancelTimer ?? ((timer: unknown) => clearTimeout(timer as ReturnType<typeof setTimeout>));

  // Local in-process draft store only. Never transmitted over the wire.
  const drafts = new Map<string, string>();
  let draftStorageReads = 0;

  let connectionEpoch = 0;
  let refreshNonce = 0;
  let closed = false;
  let lastReason = "unauthenticated";
  let active: ActiveSession | null = null;
  let pendingSignInAbort: AbortController | null = null;

  function invalidateSession(reason: string): void {
    connectionEpoch += 1;
    lastReason = reason;
    const signInAbort = pendingSignInAbort;
    pendingSignInAbort = null;
    if (signInAbort) signInAbort.abort();
    const prev = active;
    active = null;
    if (prev) {
      prev.setPendingReport(null);
      prev.abortController.abort();
      prev.controller.close();
      onInvalidate();
    }
  }

  function currentVerified(): { session: ActiveSession; lease: Lease; rows: LeaseRow[] } | null {
    const session = active;
    if (closed || !session || !session.lease) return null;
    const t = now();
    if (!safeNat(t) || t >= session.expiresAt) {
      invalidateSession("admission_expired");
      return null;
    }
    if (session.snapshotExpiresAt === null || t >= session.snapshotExpiresAt) {
      invalidateSession("snapshot_expired");
      return null;
    }
    const rows = session.controller.rows(session.lease);
    if (!rows || active !== session || !session.lease) return null;
    if (rows.length !== session.cards.length) {
      invalidateSession("lease_card_mismatch");
      return null;
    }
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].handle !== session.cards[i].handle) {
        invalidateSession("lease_handle_mismatch");
        return null;
      }
    }
    return { session, lease: session.lease, rows };
  }

  function panel(): ViewerPanel {
    const verified = currentVerified();
    if (!verified) {
      return Object.freeze({
        kind: "unknown",
        fixtureNotice: EXPECTED_FIXTURE_NOTICE,
        deliveryMode: "snapshot-only",
        pushVerified: false,
        reason: closed ? "closed" : lastReason,
        scopeId: active?.scopeId ?? null,
        principalId: active?.principalId ?? null,
        questions: null,
      });
    }
    const { session, lease } = verified;
    if (session.cards.length === 0) {
      return Object.freeze({
        kind: "idle",
        fixtureNotice: EXPECTED_FIXTURE_NOTICE,
        deliveryMode: "snapshot-only",
        pushVerified: false,
        scopeId: session.scopeId,
        principalId: session.principalId,
        admissionId: session.admissionId,
        snapshotSeq: session.acceptedSnapshotSeq,
        questions: Object.freeze([]),
      });
    }
    const entries: { readonly card: ViewerQuestionCard; readonly draft: string | null }[] = [];
    for (const item of session.cards) {
      const draft = session.controller.readDraft(lease, item.handle);
      if (active !== session || session.lease !== lease) {
        return Object.freeze({
          kind: "unknown",
          fixtureNotice: EXPECTED_FIXTURE_NOTICE,
          deliveryMode: "snapshot-only",
          pushVerified: false,
          reason: lastReason,
          scopeId: null,
          principalId: null,
          questions: null,
        });
      }
      entries.push(Object.freeze({ card: item.card, draft }));
    }
    return Object.freeze({
      kind: "cards",
      fixtureNotice: EXPECTED_FIXTURE_NOTICE,
      deliveryMode: "snapshot-only",
      pushVerified: false,
      scopeId: session.scopeId,
      principalId: session.principalId,
      admissionId: session.admissionId,
      snapshotSeq: session.acceptedSnapshotSeq,
      questions: Object.freeze(entries),
    });
  }

  async function fetchSnapshotForSession(session: ActiveSession): Promise<ViewerPanel> {
    const attemptEpoch = session.epoch;
    const attemptAdmissionId = session.admissionId;
    const myRefresh = ++refreshNonce;

    let res: TransportResponse;
    try {
      res = await transport.request({
        method: "GET",
        path: "/fixture/v1/viewer/snapshot",
        headers: {
          Authorization: `Bearer ${session.token}`,
          "X-Fixture-Admission-Id": session.admissionId,
          "X-Fixture-Scope": session.scopeId,
        },
        signal: session.abortController.signal,
      });
    } catch {
      if (!closed && active === session && connectionEpoch === attemptEpoch) {
        invalidateSession("transport_error");
      }
      return panel();
    }

    // Adversarial fence: discard stale or out-of-order responses from an
    // earlier connection epoch, superseded admission, or older refresh call.
    if (
      closed ||
      active !== session ||
      connectionEpoch !== attemptEpoch ||
      session.admissionId !== attemptAdmissionId ||
      myRefresh !== refreshNonce
    ) {
      return panel();
    }

    if (res.status === 401 || res.status === 403) {
      invalidateSession(res.status === 401 ? "unauthorized" : "forbidden");
      return panel();
    }
    if (res.status !== 200) {
      invalidateSession(`http_${res.status}`);
      return panel();
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(res.bodyText);
    } catch {
      invalidateSession("invalid_snapshot_json");
      return panel();
    }

    const verifiedEnvelopeKeys = [
      "fixtureNotice",
      "version",
      "deliveryMode",
      "pushVerified",
      "admissionId",
      "principalId",
      "scopeId",
      "snapshotSeq",
      "observedAt",
      "expiresAt",
      "state",
      "questions",
    ] as const;
    const unknownEnvelopeKeys = [
      "fixtureNotice",
      "version",
      "deliveryMode",
      "pushVerified",
      "admissionId",
      "principalId",
      "scopeId",
      "snapshotSeq",
      "observedAt",
      "expiresAt",
      "state",
      "reason",
      "questions",
    ] as const;

    if (!isPlainObject(parsed)) {
      invalidateSession("invalid_snapshot_shape");
      return panel();
    }
    const isVerifiedEnvelope =
      parsed.state === "verified" && hasExactKeys(parsed, verifiedEnvelopeKeys);
    const isUnknownEnvelope =
      parsed.state === "unknown" &&
      hasExactKeys(parsed, unknownEnvelopeKeys) &&
      parsed.questions === null &&
      typeof parsed.reason === "string" &&
      parsed.reason.length > 0;
    if (!isVerifiedEnvelope && !isUnknownEnvelope) {
      invalidateSession("snapshot_envelope_mismatch");
      return panel();
    }
    if (
      parsed.fixtureNotice !== EXPECTED_FIXTURE_NOTICE ||
      parsed.version !== 1 ||
      parsed.deliveryMode !== "snapshot-only" ||
      parsed.pushVerified !== false ||
      parsed.admissionId !== session.admissionId ||
      parsed.principalId !== session.principalId ||
      parsed.scopeId !== session.scopeId ||
      !safeNat(parsed.snapshotSeq) ||
      parsed.snapshotSeq <= session.acceptedSnapshotSeq ||
      !safeNat(parsed.observedAt) ||
      !safeNat(parsed.expiresAt)
    ) {
      invalidateSession("snapshot_envelope_mismatch");
      return panel();
    }

    const currentTime = now();
    if (!safeNat(currentTime) || parsed.observedAt > currentTime || parsed.expiresAt > session.expiresAt) {
      invalidateSession("snapshot_expired");
      return panel();
    }

    if (isUnknownEnvelope) {
      // Unknown is never empty: hide any previous view immediately while keeping
      // the session fenced to unknown until a later complete verified snapshot.
      session.acceptedSnapshotSeq = parsed.snapshotSeq;
      session.snapshotExpiresAt = null;
      session.pendingEffectiveExpiry = null;
      session.setPendingReport(null);
      session.lease = null;
      session.cards = [];
      session.notifySource();
      lastReason = `server_unknown:${parsed.reason as string}`;
      return panel();
    }

    if (parsed.expiresAt <= currentTime || parsed.observedAt > parsed.expiresAt) {
      invalidateSession("snapshot_expired");
      return panel();
    }

    if (!Array.isArray(parsed.questions) || parsed.questions.length > MAX_QUESTIONS) {
      invalidateSession("invalid_snapshot_questions");
      return panel();
    }

    const validatedCards: ViewerQuestionCard[] = [];
    const seenCardIds = new Set<string>();
    const seenDialogIds = new Set<string>();
    for (const q of parsed.questions) {
      const card = validateCard(q, session.scopeId);
      if (!card || seenCardIds.has(card.cardId) || seenDialogIds.has(card.rpcDialogId)) {
        invalidateSession("invalid_projected_card");
        return panel();
      }
      seenCardIds.add(card.cardId);
      seenDialogIds.add(card.rpcDialogId);
      validatedCards.push(card);
    }

    const scopeTag = sha256Hex("qov-viewer-scope-v1", session.principalId, session.scopeId);
    const effectiveExpiry = Math.min(parsed.expiresAt, session.expiresAt);
    const leaseReport: LeaseReport = {
      version: 1,
      scopeTag,
      watermark: parsed.snapshotSeq,
      rows: validatedCards.map((card) => ({
        occurrence: card.binding.bindingDigest,
        category: card.category,
        revision: card.revision,
        expiresAt: effectiveExpiry,
        draftKey: sha256Hex(
          "qov-viewer-draft-v1",
          session.principalId,
          session.scopeId,
          card.binding.bindingDigest,
          card.revision,
        ),
      })),
    };

    session.pendingEffectiveExpiry = effectiveExpiry;
    session.setPendingReport(leaseReport);
    session.refreshingLease = true;
    let lease: Lease | null = null;
    try {
      lease = session.controller.refresh();
    } finally {
      session.refreshingLease = false;
    }
    // Re-entrancy guard: if a callback started a newer session or closed the
    // viewer while refreshing, never clobber the newer session!
    if (closed || active !== session || connectionEpoch !== attemptEpoch || myRefresh !== refreshNonce) {
      return panel();
    }
    if (!lease) {
      invalidateSession("lease_acquisition_failed");
      return panel();
    }
    const postLeaseTime = now();
    if (!safeNat(postLeaseTime) || postLeaseTime >= effectiveExpiry) {
      invalidateSession("snapshot_expired");
      return panel();
    }
    const rows = session.controller.rows(lease);
    if (closed || active !== session || connectionEpoch !== attemptEpoch || myRefresh !== refreshNonce) {
      return panel();
    }
    if (!rows || rows.length !== validatedCards.length) {
      invalidateSession("lease_rows_failed");
      return panel();
    }
    session.acceptedSnapshotSeq = parsed.snapshotSeq;
    session.snapshotExpiresAt = effectiveExpiry;
    session.lease = lease;
    session.cards = rows.map((row, idx) => Object.freeze({ handle: row.handle, card: validatedCards[idx] }));
    lastReason = "verified";
    return panel();
  }

  async function connectAndSnapshot(credentials: ViewerCredentials): Promise<ViewerPanel> {
    if (closed) return panel();
    // Immediately invalidate and hide any existing view BEFORE signing in again.
    invalidateSession("reconnecting");
    const attemptEpoch = connectionEpoch;
    const abortController = new AbortController();
    pendingSignInAbort = abortController;

    if (
      !credentials ||
      typeof credentials.principalId !== "string" ||
      !PRINCIPAL_RE.test(credentials.principalId) ||
      typeof credentials.secret !== "string" ||
      credentials.secret.length < 1 ||
      typeof credentials.scopeId !== "string" ||
      !SCOPE_RE.test(credentials.scopeId)
    ) {
      pendingSignInAbort = null;
      lastReason = "invalid_credentials_format";
      return panel();
    }

    let signInRes: TransportResponse;
    try {
      signInRes = await transport.request({
        method: "POST",
        path: "/fixture/v1/viewer/sign-in",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          principalId: credentials.principalId,
          secret: credentials.secret,
          scopeId: credentials.scopeId,
        }),
        signal: abortController.signal,
      });
    } catch {
      if (pendingSignInAbort === abortController) pendingSignInAbort = null;
      if (!closed && connectionEpoch === attemptEpoch) {
        lastReason = "sign_in_transport_error";
      }
      return panel();
    }
    if (pendingSignInAbort === abortController) pendingSignInAbort = null;

    // Discard stale in-flight sign-in if disconnect/close/reconnect happened.
    if (closed || connectionEpoch !== attemptEpoch) {
      return panel();
    }
    if (signInRes.status === 401 || signInRes.status === 403) {
      lastReason = signInRes.status === 401 ? "sign_in_unauthorized" : "sign_in_forbidden";
      return panel();
    }
    if (signInRes.status !== 200) {
      lastReason = `sign_in_http_${signInRes.status}`;
      return panel();
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(signInRes.bodyText);
    } catch {
      lastReason = "sign_in_invalid_json";
      return panel();
    }

    if (
      !hasExactKeys(parsed, [
        "fixtureNotice",
        "version",
        "admissionId",
        "token",
        "principalId",
        "scopeId",
        "issuedAt",
        "expiresAt",
        "deliveryMode",
        "pushVerified",
      ]) ||
      parsed.fixtureNotice !== EXPECTED_FIXTURE_NOTICE ||
      parsed.version !== 1 ||
      parsed.deliveryMode !== "snapshot-only" ||
      parsed.pushVerified !== false ||
      typeof parsed.admissionId !== "string" ||
      !ADMISSION_ID_RE.test(parsed.admissionId) ||
      typeof parsed.token !== "string" ||
      parsed.token.length < 16 ||
      parsed.principalId !== credentials.principalId ||
      parsed.scopeId !== credentials.scopeId ||
      !safeNat(parsed.issuedAt) ||
      !safeNat(parsed.expiresAt)
    ) {
      lastReason = "sign_in_invalid_payload";
      return panel();
    }

    const t = now();
    if (!safeNat(t) || parsed.expiresAt <= t) {
      lastReason = "sign_in_expired";
      return panel();
    }

    let currentReport: LeaseReport | null = null;
    const listeners = new Set<Listener>();
    const notifySource = () => {
      for (const fn of [...listeners]) fn();
    };
    let sessionRef: ActiveSession | null = null;

    const controller = openLeaseConsole(
      {
        capture: () => {
          if (closed || !sessionRef || active !== sessionRef || connectionEpoch !== attemptEpoch) {
            return null;
          }
          const bound = sessionRef.pendingEffectiveExpiry ?? sessionRef.snapshotExpiresAt;
          const tNow = now();
          if (!safeNat(tNow) || tNow >= sessionRef.expiresAt || (bound !== null && tNow >= bound)) {
            return null;
          }
          return currentReport;
        },
        subscribe: (fn) => {
          listeners.add(fn);
          return () => listeners.delete(fn);
        },
      },
      {
        now,
        // Clamp lease timer strictly to snapshot/admission expiry, including empty (idle) snapshots.
        schedule(fn, delay) {
          const bound = sessionRef?.pendingEffectiveExpiry ?? sessionRef?.expiresAt ?? null;
          const checked = now();
          if (bound === null || !safeNat(checked) || checked >= bound) {
            fn();
            return null;
          }
          return scheduleFn(fn, Math.min(delay, bound - checked));
        },
        cancelTimer: cancelTimerFn,
        storage: {
          getItem(key) {
            if (closed || !sessionRef || active !== sessionRef || connectionEpoch !== attemptEpoch) {
              throw new Error("Refused draft read outside verified session");
            }
            draftStorageReads += 1;
            return drafts.get(key) ?? null;
          },
          setItem(key, value) {
            if (closed || !sessionRef || active !== sessionRef || connectionEpoch !== attemptEpoch) {
              throw new Error("Refused draft write outside verified session");
            }
            if (!drafts.has(key) && drafts.size >= MAX_DRAFTS) {
              throw new Error("Local draft store capacity reached");
            }
            drafts.set(key, value);
          },
        },
        onInvalidate() {
          if (!sessionRef || active !== sessionRef) return;
          if (sessionRef.refreshingLease) return;
          sessionRef.lease = null;
          sessionRef.snapshotExpiresAt = null;
          sessionRef.pendingEffectiveExpiry = null;
          sessionRef.cards = [];
          lastReason = "lease_invalidated";
          onInvalidate();
        },
      },
    );

    const session: ActiveSession = {
      epoch: attemptEpoch,
      admissionId: parsed.admissionId,
      token: parsed.token,
      principalId: parsed.principalId,
      scopeId: parsed.scopeId,
      expiresAt: parsed.expiresAt,
      snapshotExpiresAt: null,
      pendingEffectiveExpiry: null,
      refreshingLease: false,
      acceptedSnapshotSeq: 0,
      controller,
      notifySource,
      setPendingReport(report) {
        currentReport = report;
      },
      lease: null,
      cards: [],
      abortController,
    };
    sessionRef = session;
    active = session;
    lastReason = "awaiting_complete_snapshot";

    // Must obtain a complete current snapshot before displaying anything.
    return fetchSnapshotForSession(session);
  }

  async function refresh(): Promise<ViewerPanel> {
    if (closed || !active) return panel();
    return fetchSnapshotForSession(active);
  }

  function disconnect(reason = "disconnected"): void {
    if (closed) return;
    invalidateSession(reason);
  }

  async function signOutAndDisconnect(): Promise<void> {
    const prev = active;
    // Immediately invalidate locally before the network sign-out call so stale
    // views are hidden at once even if the server is slow or unreachable.
    invalidateSession("signed_out");
    if (!prev) return;
    try {
      await transport.request({
        method: "POST",
        path: "/fixture/v1/viewer/sign-out",
        headers: {
          Authorization: `Bearer ${prev.token}`,
          "X-Fixture-Admission-Id": prev.admissionId,
          "X-Fixture-Scope": prev.scopeId,
        },
      });
    } catch {
      // Best-effort remote sign-out; local session is already invalidated.
    }
  }

  function close(): void {
    if (closed) return;
    closed = true;
    invalidateSession("closed");
    drafts.clear();
  }

  function readDraft(cardIndex: number): string | null {
    const verified = currentVerified();
    if (!verified || !Number.isInteger(cardIndex) || cardIndex < 0 || cardIndex >= verified.session.cards.length) {
      return null;
    }
    const target = verified.session.cards[cardIndex];
    const value = verified.session.controller.readDraft(verified.lease, target.handle);
    if (!currentVerified() || active !== verified.session) return null;
    return value;
  }

  function saveDraft(cardIndex: number, text: string): boolean {
    const verified = currentVerified();
    if (!verified || !Number.isInteger(cardIndex) || cardIndex < 0 || cardIndex >= verified.session.cards.length) {
      return false;
    }
    const target = verified.session.cards[cardIndex];
    const ok = verified.session.controller.saveDraft(verified.lease, target.handle, text);
    return ok && currentVerified()?.session === verified.session;
  }

  function status() {
    return Object.freeze({
      connected: currentVerified() !== null,
      closed,
      connectionEpoch,
      admissionId: active?.admissionId ?? null,
      principalId: active?.principalId ?? null,
      scopeId: active?.scopeId ?? null,
      lastReason: closed ? "closed" : lastReason,
      deliveryMode: "snapshot-only" as const,
      pushVerified: false as const,
      draftStorageEntries: drafts.size,
      draftStorageReads,
    });
  }

  // Strictly read-only + local draft surface: no answer, approve, or daemon browse API.
  return Object.freeze({
    connectAndSnapshot,
    refresh,
    disconnect,
    signOutAndDisconnect,
    close,
    panel,
    readDraft,
    saveDraft,
    status,
  });
}

const quoteSafe = (value: string): string =>
  JSON.stringify(value).replace(
    /[\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/gu,
    (ch) => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0"),
  );

export function formatViewerPanel(panel: ViewerPanel): string {
  const header = [
    "ADE Question-Only Viewer | DISPOSABLE FIXTURE (not native Paseo auth)",
    `Delivery: ${panel.deliveryMode} (pushVerified=${panel.pushVerified}) | Read-only: no answer/approval route`,
  ];
  if (panel.kind === "unknown") {
    return [
      ...header,
      `Scope: ${panel.scopeId ?? "none"} | Principal: ${panel.principalId ?? "none"}`,
      "",
      `Questions: UNKNOWN (${panel.reason}). This is NOT an empty queue.`,
      "No question cards or local drafts are shown until fresh sign-in and a complete verified snapshot.",
    ].join("\n");
  }
  if (panel.kind === "idle") {
    return [
      ...header,
      `Scope: ${panel.scopeId} | Principal: ${panel.principalId} | Snapshot #${panel.snapshotSeq}`,
      "",
      "Verified current snapshot: 0 pending questions in this scope.",
    ].join("\n");
  }
  const lines = [
    ...header,
    `Scope: ${panel.scopeId} | Principal: ${panel.principalId} | Snapshot #${panel.snapshotSeq}`,
    `Pending questions: ${panel.questions.length}`,
  ];
  panel.questions.forEach(({ card, draft }, idx) => {
    lines.push("");
    lines.push(`[Card ${idx + 1}/${panel.questions.length}] ${card.cardId} (${card.category}, rev ${card.revision})`);
    lines.push(
      `Binding: launchGen=${card.binding.producerGeneration} launch=${card.binding.producerLaunchId.slice(0, 12)} turn=${card.binding.turnId} toolCall=${card.binding.toolCallId}`,
    );
    lines.push(`RPC dialog UUID (separate): ${card.rpcDialogId}`);
    for (const q of card.questionnaire.questions) {
      lines.push(`[${q.header}] ${q.question} (multiSelect=${q.multiSelect}, allowOther=${q.allowOther})`);
      q.options.forEach((opt, optIdx) => {
        lines.push(`  ${optIdx + 1}. ${opt.label}${opt.description ? ` — ${opt.description}` : ""}`);
      });
    }
    const draftLine =
      draft === null
        ? "Local draft: unavailable"
        : draft === ""
          ? "Local draft (this process only): empty"
          : `Local draft (this process only): ${quoteSafe(draft)}`;
    lines.push(draftLine);
  });
  return lines.join("\n");
}
