import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { chmodSync, unlinkSync } from "node:fs";
import { createServer } from "node:http";
import type { IncomingMessage, Server, ServerResponse } from "node:http";
import { createConnection } from "node:net";
import type { ChildProcess } from "node:child_process";
import { setTimeout as delay } from "node:timers/promises";

/**
 * DISPOSABLE QUESTION-ONLY PROJECTION FIXTURE (NOT NATIVE PASEO AUTH).
 *
 * Wraps a private daemon reader behind an independently authenticated,
 * loopback-only (or private Unix-socket) question-only HTTP boundary.
 * Native Paseo daemon permissions expose broad workspace.read and clientId is
 * preference identity only; this fixture does NOT claim native Paseo support,
 * does NOT expose broad daemon/file/timeline/agent APIs, and has ZERO answer,
 * approval, or write routes.
 */

export const FIXTURE_NOTICE =
  "DISPOSABLE_QUESTION_ONLY_PROJECTION_FIXTURE_NOT_NATIVE_PASEO_AUTH" as const;
export const MAX_REQUEST_BYTES = 4_096;
export const MAX_SNAPSHOT_BYTES = 16 * 1024;
export const MAX_QUESTIONS = 8; // aligned with scratch-console-lease.cjs MAX_ROWS
export const DEFAULT_ADMISSION_TTL_MS = 15_000;
export const MAX_ADMISSION_TTL_MS = 60_000;
export const DEFAULT_SNAPSHOT_TTL_MS = 5_000;
export const DEFAULT_READ_TIMEOUT_MS = 2_000;
export const DEFAULT_MAX_CONCURRENT_READS_PER_ADMISSION = 2;
export const DEFAULT_MAX_CONCURRENT_READS_GLOBAL = 8;

const PRINCIPAL_RE = /^[a-z0-9][a-z0-9._-]{1,47}$/;
const SCOPE_RE = /^[a-z0-9][a-z0-9:_-]{1,63}$/;
const SAFE_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
const TOOL_CALL_RE = /^[A-Za-z0-9._:-]{1,96}$/;
const HEX64_RE = /^[a-f0-9]{64}$/;
const ADMISSION_ID_RE = /^adm_[a-f0-9]{32}$/;
const CATEGORIES = new Set(["clarification", "priority", "scope"] as const);

export type QuestionCategory = "clarification" | "priority" | "scope";

export interface QuestionnaireOption {
  label: string;
  description: string;
  preview?: string;
}

export interface QuestionnairePrompt {
  question: string;
  header: string;
  multiSelect: boolean;
  allowOther: boolean;
  options: QuestionnaireOption[];
}

export interface NativeQuestionnaire {
  questions: QuestionnairePrompt[];
}

export interface PrivateAttestedBinding {
  daemonId: string;
  scopeId: string;
  producerLaunchId: string;
  producerGeneration: number;
  handshakeAttested: true;
  turnId: string;
  toolCallId: string;
}

export interface PrivateQuestionRecord {
  cardId: string;
  kind: "question";
  category: QuestionCategory;
  revision: number;
  binding: PrivateAttestedBinding;
  rpcDialogId: string;
  questionnaire: NativeQuestionnaire;
}

export type PrivateScopeReadResult =
  | {
      state: "verified";
      observedAt: number;
      questions: readonly PrivateQuestionRecord[];
    }
  | {
      state: "unknown";
      observedAt?: number;
      reason: string;
    };

export interface PrivateQuestionReader {
  readScopeSnapshot(
    scopeId: string,
    nowMs: number,
    signal?: AbortSignal,
  ): Promise<PrivateScopeReadResult> | PrivateScopeReadResult;
}

export interface DisposableViewerAccount {
  principalId: string;
  secret: string;
  allowedScopes: readonly string[];
  role: "question-only-viewer";
}

export interface ProjectedQuestionCard {
  cardId: string;
  kind: "question";
  category: QuestionCategory;
  revision: number;
  binding: PrivateAttestedBinding & { bindingDigest: string };
  rpcDialogId: string;
  questionnaire: NativeQuestionnaire;
}

export interface ViewerSignInResponse {
  fixtureNotice: typeof FIXTURE_NOTICE;
  version: 1;
  admissionId: string;
  token: string;
  principalId: string;
  scopeId: string;
  issuedAt: number;
  expiresAt: number;
  deliveryMode: "snapshot-only";
  pushVerified: false;
}

export type ViewerSnapshotResponse =
  | {
      fixtureNotice: typeof FIXTURE_NOTICE;
      version: 1;
      deliveryMode: "snapshot-only";
      pushVerified: false;
      admissionId: string;
      principalId: string;
      scopeId: string;
      snapshotSeq: number;
      observedAt: number;
      expiresAt: number;
      state: "verified";
      questions: ProjectedQuestionCard[];
    }
  | {
      fixtureNotice: typeof FIXTURE_NOTICE;
      version: 1;
      deliveryMode: "snapshot-only";
      pushVerified: false;
      admissionId: string;
      principalId: string;
      scopeId: string;
      snapshotSeq: number;
      observedAt: number;
      expiresAt: number;
      state: "unknown";
      reason: string;
      questions: null;
    };

export interface ProjectionServerOptions {
  viewers: readonly DisposableViewerAccount[];
  privateReader: PrivateQuestionReader;
  host?: string;
  port?: number;
  socketPath?: string;
  admissionTtlMs?: number;
  snapshotTtlMs?: number;
  readTimeoutMs?: number;
  maxConcurrentReadsPerAdmission?: number;
  maxConcurrentReadsGlobal?: number;
  now?: () => number;
}

interface StoredViewerAccount {
  principalId: string;
  secretDigest: Buffer;
  allowedScopes: Set<string>;
}

interface ActiveAdmission {
  admissionId: string;
  tokenDigest: Buffer;
  principalId: string;
  scopeId: string;
  issuedAt: number;
  expiresAt: number;
  active: boolean;
  nextReadSeq: number;
  completedReadSeq: number;
  inFlightReads: number;
}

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

function noControlChars(s: string, allowNewline = false): boolean {
  return allowNewline ? !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(s) : !/[\x00-\x1f\x7f]/.test(s);
}

export function sha256Hex(...parts: Array<string | number | boolean>): string {
  return createHash("sha256").update(JSON.stringify(parts), "utf8").digest("hex");
}

function validateQuestionnaire(raw: unknown): NativeQuestionnaire | null {
  if (!hasExactKeys(raw, ["questions"]) || !Array.isArray(raw.questions)) return null;
  if (raw.questions.length < 1 || raw.questions.length > 4) return null;
  const seenQuestions = new Set<string>();
  const questions: QuestionnairePrompt[] = [];

  for (const item of raw.questions) {
    if (!hasExactKeys(item, ["question", "header", "multiSelect", "allowOther", "options"])) return null;
    if (
      typeof item.question !== "string" ||
      item.question.length < 1 ||
      item.question.length > 512 ||
      !noControlChars(item.question, true)
    ) {
      return null;
    }
    if (seenQuestions.has(item.question)) return null;
    seenQuestions.add(item.question);

    if (
      typeof item.header !== "string" ||
      item.header.length < 1 ||
      item.header.length > 32 ||
      !noControlChars(item.header)
    ) {
      return null;
    }
    if (typeof item.multiSelect !== "boolean" || typeof item.allowOther !== "boolean") return null;
    if (!Array.isArray(item.options) || item.options.length < 2 || item.options.length > 4) return null;

    const seenLabels = new Set<string>();
    const options: QuestionnaireOption[] = [];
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
        seenLabels.has(opt.label)
      ) {
        return null;
      }
      seenLabels.add(opt.label);
      if (
        typeof opt.description !== "string" ||
        opt.description.length > 256 ||
        !noControlChars(opt.description, true)
      ) {
        return null;
      }
      const normalizedOpt: QuestionnaireOption = {
        label: opt.label,
        description: opt.description,
      };
      if (opt.preview !== undefined) {
        if (
          typeof opt.preview !== "string" ||
          opt.preview.length > 512 ||
          !noControlChars(opt.preview, true)
        ) {
          return null;
        }
        normalizedOpt.preview = opt.preview;
      }
      options.push(normalizedOpt);
    }

    questions.push({
      question: item.question,
      header: item.header,
      multiSelect: item.multiSelect,
      allowOther: item.allowOther,
      options,
    });
  }

  return { questions };
}

export function computeBindingDigest(
  binding: PrivateAttestedBinding,
  cardId: string,
  questionnaire: NativeQuestionnaire,
): string {
  return sha256Hex(
    "qov-binding-v1",
    binding.daemonId,
    binding.scopeId,
    binding.producerLaunchId,
    binding.producerGeneration,
    binding.turnId,
    binding.toolCallId,
    cardId,
    JSON.stringify(questionnaire),
  );
}

function validateAndProjectQuestion(
  raw: unknown,
  expectedScopeId: string,
): ProjectedQuestionCard | null {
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
  if (raw.kind !== "question") return null;
  if (typeof raw.category !== "string" || !CATEGORIES.has(raw.category as QuestionCategory)) return null;
  if (!safeNat(raw.revision) || raw.revision < 1) return null;
  if (
    !hasExactKeys(raw.binding, [
      "daemonId",
      "scopeId",
      "producerLaunchId",
      "producerGeneration",
      "handshakeAttested",
      "turnId",
      "toolCallId",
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
    !TOOL_CALL_RE.test(b.toolCallId)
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

  const attestedBinding: PrivateAttestedBinding = {
    daemonId: b.daemonId,
    scopeId: b.scopeId,
    producerLaunchId: b.producerLaunchId,
    producerGeneration: b.producerGeneration,
    handshakeAttested: true,
    turnId: b.turnId,
    toolCallId: b.toolCallId,
  };
  const bindingDigest = computeBindingDigest(attestedBinding, raw.cardId, questionnaire);

  return {
    cardId: raw.cardId,
    kind: "question",
    category: raw.category as QuestionCategory,
    revision: raw.revision,
    binding: { ...attestedBinding, bindingDigest },
    rpcDialogId: raw.rpcDialogId,
    questionnaire,
  };
}

function readBoundedJsonBody(req: IncomingMessage, maxBytes: number): Promise<{ ok: true; value: unknown } | { ok: false; status: number }> {
  return new Promise((resolve) => {
    const contentLengthHeader = req.headers["content-length"];
    if (contentLengthHeader !== undefined) {
      const declared = Number(contentLengthHeader);
      if (!Number.isSafeInteger(declared) || declared < 0 || declared > maxBytes) {
        req.resume();
        resolve({ ok: false, status: 413 });
        return;
      }
    }
    const chunks: Buffer[] = [];
    let total = 0;
    let settled = false;
    const done = (result: { ok: true; value: unknown } | { ok: false; status: number }) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };
    req.on("data", (chunk: Buffer) => {
      total += chunk.byteLength;
      if (total > maxBytes) {
        req.pause();
        done({ ok: false, status: 413 });
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      try {
        const text = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks));
        done({ ok: true, value: JSON.parse(text) });
      } catch {
        done({ ok: false, status: 400 });
      }
    });
    req.on("error", () => done({ ok: false, status: 400 }));
    req.on("close", () => {
      if (!req.complete) done({ ok: false, status: 400 });
    });
  });
}

function writeJson(res: ServerResponse, status: number, payload: unknown): void {
  const body = JSON.stringify(payload);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-ADE-Fixture-Boundary": "disposable-question-only-not-native-paseo",
    "Content-Length": String(Buffer.byteLength(body)),
  });
  res.end(body);
}

export interface QuestionOnlyProjectionServer {
  readonly baseUrl: string | null;
  readonly port: number | null;
  readonly socketPath: string | null;
  readonly server: Server;
  readonly stats: () => Readonly<{
    privateReaderCalls: number;
    authFailures: number;
    deniedRoutes: number;
    answersSent: 0;
    activeAdmissions: number;
  }>;
  revokeAdmission(admissionId: string): boolean;
  revokePrincipal(principalId: string): void;
  setAllowedScopes(principalId: string, scopes: readonly string[]): void;
  close(): Promise<void>;
}

export async function startQuestionOnlyProjectionServer(
  options: ProjectionServerOptions,
): Promise<QuestionOnlyProjectionServer> {
  const host = options.host ?? "127.0.0.1";
  const socketPath = options.socketPath ?? null;
  if (!socketPath && host !== "127.0.0.1") {
    throw new Error("Disposable viewer fixture must bind strictly to 127.0.0.1 loopback or a private Unix socket");
  }
  const portOption = options.port ?? 0;
  if (!socketPath && (!Number.isSafeInteger(portOption) || portOption < 0 || portOption > 65535)) {
    throw new Error("Invalid loopback port");
  }
  const admissionTtlMs = options.admissionTtlMs ?? DEFAULT_ADMISSION_TTL_MS;
  const snapshotTtlMs = options.snapshotTtlMs ?? DEFAULT_SNAPSHOT_TTL_MS;
  const readTimeoutMs = options.readTimeoutMs ?? DEFAULT_READ_TIMEOUT_MS;
  const maxConcurrentReadsPerAdmission =
    options.maxConcurrentReadsPerAdmission ?? DEFAULT_MAX_CONCURRENT_READS_PER_ADMISSION;
  const maxConcurrentReadsGlobal =
    options.maxConcurrentReadsGlobal ?? DEFAULT_MAX_CONCURRENT_READS_GLOBAL;
  if (
    !safeNat(admissionTtlMs) ||
    admissionTtlMs < 100 ||
    admissionTtlMs > MAX_ADMISSION_TTL_MS ||
    !safeNat(snapshotTtlMs) ||
    snapshotTtlMs < 100 ||
    snapshotTtlMs > MAX_ADMISSION_TTL_MS ||
    !safeNat(readTimeoutMs) ||
    readTimeoutMs < 20 ||
    readTimeoutMs > MAX_ADMISSION_TTL_MS ||
    !safeNat(maxConcurrentReadsPerAdmission) ||
    maxConcurrentReadsPerAdmission < 1 ||
    maxConcurrentReadsPerAdmission > 8 ||
    !safeNat(maxConcurrentReadsGlobal) ||
    maxConcurrentReadsGlobal < 1 ||
    maxConcurrentReadsGlobal > 32
  ) {
    throw new Error("Invalid fixture TTL or concurrency configuration");
  }
  if (!Array.isArray(options.viewers) || options.viewers.length === 0) {
    throw new Error("At least one disposable viewer account is required");
  }

  const secretKey = randomBytes(32);
  const hashSecret = (principalId: string, secret: string): Buffer =>
    createHmac("sha256", secretKey)
      .update(JSON.stringify(["qov-cred-v1", principalId, secret]), "utf8")
      .digest();
  const hashToken = (token: string): Buffer =>
    createHmac("sha256", secretKey)
      .update(JSON.stringify(["qov-token-v1", token]), "utf8")
      .digest();

  const accounts = new Map<string, StoredViewerAccount>();
  for (const v of options.viewers) {
    if (
      !v ||
      v.role !== "question-only-viewer" ||
      typeof v.principalId !== "string" ||
      !PRINCIPAL_RE.test(v.principalId) ||
      typeof v.secret !== "string" ||
      v.secret.length < 12 ||
      v.secret.length > 256 ||
      !Array.isArray(v.allowedScopes) ||
      v.allowedScopes.length === 0 ||
      v.allowedScopes.some((s) => typeof s !== "string" || !SCOPE_RE.test(s)) ||
      accounts.has(v.principalId)
    ) {
      throw new Error("Invalid disposable viewer account configuration");
    }
    accounts.set(v.principalId, {
      principalId: v.principalId,
      secretDigest: hashSecret(v.principalId, v.secret),
      allowedScopes: new Set(v.allowedScopes),
    });
  }

  const readClock = options.now ?? Date.now;
  let clockFloor = -1;
  const now = (): number | null => {
    const t = readClock();
    if (!safeNat(t) || t < clockFloor) return null;
    clockFloor = t;
    return t;
  };

  const admissions = new Map<string, ActiveAdmission>();
  const revokedPrincipals = new Set<string>();
  const activeReadAborts = new Set<AbortController>();
  let privateReaderCalls = 0;
  let globalInFlightReads = 0;
  let authFailures = 0;
  let deniedRoutes = 0;
  let closed = false;

  function authenticateAdmission(
    req: IncomingMessage,
    currentTime: number,
  ): { ok: true; admission: ActiveAdmission } | { ok: false; status: 401 | 403 } {
    const authHeader = req.headers.authorization;
    const admissionIdHeader = req.headers["x-fixture-admission-id"];
    const scopeHeader = req.headers["x-fixture-scope"];
    if (
      typeof authHeader !== "string" ||
      !authHeader.startsWith("Bearer ") ||
      authHeader.length < 20 ||
      authHeader.length > 256 ||
      typeof admissionIdHeader !== "string" ||
      !ADMISSION_ID_RE.test(admissionIdHeader) ||
      typeof scopeHeader !== "string" ||
      !SCOPE_RE.test(scopeHeader)
    ) {
      authFailures++;
      return { ok: false, status: 401 };
    }
    const rawToken = authHeader.slice("Bearer ".length);
    if (!rawToken || /\s/.test(rawToken)) {
      authFailures++;
      return { ok: false, status: 401 };
    }

    const admission = admissions.get(admissionIdHeader);
    if (!admission || !admission.active) {
      authFailures++;
      return { ok: false, status: 401 };
    }
    const candidateDigest = hashToken(rawToken);
    if (
      candidateDigest.byteLength !== admission.tokenDigest.byteLength ||
      !timingSafeEqual(candidateDigest, admission.tokenDigest)
    ) {
      authFailures++;
      return { ok: false, status: 401 };
    }
    if (currentTime >= admission.expiresAt) {
      admission.active = false;
      authFailures++;
      return { ok: false, status: 401 };
    }
    if (revokedPrincipals.has(admission.principalId)) {
      admission.active = false;
      authFailures++;
      return { ok: false, status: 403 };
    }
    if (admission.scopeId !== scopeHeader) {
      authFailures++;
      return { ok: false, status: 403 };
    }
    const account = accounts.get(admission.principalId);
    if (!account || !account.allowedScopes.has(admission.scopeId)) {
      admission.active = false;
      authFailures++;
      return { ok: false, status: 403 };
    }
    return { ok: true, admission };
  }

  const server = createServer({ maxHeaderSize: 4096 }, async (req, res) => {
    if (closed) {
      writeJson(res, 503, { fixtureNotice: FIXTURE_NOTICE, error: "closed" });
      return;
    }
    const method = req.method ?? "";
    const url = req.url ?? "";

    // Reject query strings, path traversal, or any non-allowlisted path fail-closed.
    if (url === "/fixture/v1/viewer/sign-in") {
      if (method !== "POST") {
        deniedRoutes++;
        writeJson(res, 405, { fixtureNotice: FIXTURE_NOTICE, error: "method_not_allowed" });
        return;
      }
      const ct = req.headers["content-type"] ?? "";
      if (!ct.toLowerCase().startsWith("application/json")) {
        authFailures++;
        writeJson(res, 415, { fixtureNotice: FIXTURE_NOTICE, error: "unsupported_media_type" });
        return;
      }
      const parsed = await readBoundedJsonBody(req, MAX_REQUEST_BYTES);
      if (!parsed.ok) {
        authFailures++;
        writeJson(res, parsed.status, { fixtureNotice: FIXTURE_NOTICE, error: "invalid_request" });
        return;
      }
      if (!hasExactKeys(parsed.value, ["principalId", "secret", "scopeId"])) {
        authFailures++;
        writeJson(res, 400, { fixtureNotice: FIXTURE_NOTICE, error: "invalid_sign_in_payload" });
        return;
      }
      const { principalId, secret, scopeId } = parsed.value;
      if (
        typeof principalId !== "string" ||
        !PRINCIPAL_RE.test(principalId) ||
        typeof secret !== "string" ||
        secret.length < 1 ||
        secret.length > 256 ||
        typeof scopeId !== "string" ||
        !SCOPE_RE.test(scopeId)
      ) {
        authFailures++;
        writeJson(res, 401, { fixtureNotice: FIXTURE_NOTICE, error: "unauthorized" });
        return;
      }

      const account = accounts.get(principalId);
      const candidate = hashSecret(principalId, secret);
      const dummy = hashSecret("__dummy_principal__", "__dummy_secret__");
      const matched =
        account !== undefined &&
        timingSafeEqual(candidate, account.secretDigest) &&
        !revokedPrincipals.has(principalId);
      if (!matched) {
        // Touch dummy comparison to keep timing path uniform.
        timingSafeEqual(dummy, dummy);
        authFailures++;
        writeJson(res, 401, { fixtureNotice: FIXTURE_NOTICE, error: "unauthorized" });
        return;
      }
      if (!account.allowedScopes.has(scopeId)) {
        authFailures++;
        writeJson(res, 403, { fixtureNotice: FIXTURE_NOTICE, error: "scope_forbidden" });
        return;
      }
      const issuedAt = now();
      if (issuedAt === null) {
        writeJson(res, 503, { fixtureNotice: FIXTURE_NOTICE, error: "clock_unavailable" });
        return;
      }

      // Supersede prior admissions for the same (principalId, scopeId) so old
      // or in-flight reconnect admissions can never be reused.
      for (const prior of admissions.values()) {
        if (prior.principalId === principalId && prior.scopeId === scopeId) {
          prior.active = false;
        }
      }
      // Keep bounded admission table.
      if (admissions.size >= 128) {
        for (const [id, rec] of admissions) {
          if (!rec.active || currentExpired(rec, issuedAt)) admissions.delete(id);
        }
      }

      const admissionId = `adm_${randomBytes(16).toString("hex")}`;
      const token = randomBytes(32).toString("base64url");
      const expiresAt = issuedAt + admissionTtlMs;
      admissions.set(admissionId, {
        admissionId,
        tokenDigest: hashToken(token),
        principalId,
        scopeId,
        issuedAt,
        expiresAt,
        active: true,
        nextReadSeq: 0,
        completedReadSeq: 0,
        inFlightReads: 0,
      });

      const response: ViewerSignInResponse = {
        fixtureNotice: FIXTURE_NOTICE,
        version: 1,
        admissionId,
        token,
        principalId,
        scopeId,
        issuedAt,
        expiresAt,
        deliveryMode: "snapshot-only",
        pushVerified: false,
      };
      writeJson(res, 200, response);
      return;
    }

    if (url === "/fixture/v1/viewer/sign-out") {
      if (method !== "POST") {
        deniedRoutes++;
        writeJson(res, 405, { fixtureNotice: FIXTURE_NOTICE, error: "method_not_allowed" });
        return;
      }
      const t = now();
      if (t === null) {
        writeJson(res, 503, { fixtureNotice: FIXTURE_NOTICE, error: "clock_unavailable" });
        return;
      }
      const auth = authenticateAdmission(req, t);
      if (!auth.ok) {
        writeJson(res, auth.status, { fixtureNotice: FIXTURE_NOTICE, error: "unauthorized" });
        return;
      }
      auth.admission.active = false;
      writeJson(res, 200, { fixtureNotice: FIXTURE_NOTICE, version: 1, signedOut: true });
      return;
    }

    if (url === "/fixture/v1/viewer/snapshot") {
      if (method !== "GET") {
        deniedRoutes++;
        writeJson(res, 405, { fixtureNotice: FIXTURE_NOTICE, error: "read_only_viewer_method_not_allowed" });
        return;
      }
      const t = now();
      if (t === null) {
        writeJson(res, 503, { fixtureNotice: FIXTURE_NOTICE, error: "clock_unavailable" });
        return;
      }
      // Authenticate FIRST before touching the private daemon reader.
      const auth = authenticateAdmission(req, t);
      if (!auth.ok) {
        writeJson(res, auth.status, {
          fixtureNotice: FIXTURE_NOTICE,
          error: auth.status === 401 ? "unauthorized" : "forbidden",
        });
        return;
      }

      const admission = auth.admission;
      const readStartTime = t;
      const remainingAdmissionMs = admission.expiresAt - readStartTime;
      if (remainingAdmissionMs <= 0) {
        admission.active = false;
        authFailures++;
        writeJson(res, 401, { fixtureNotice: FIXTURE_NOTICE, error: "unauthorized" });
        return;
      }
      if (
        admission.inFlightReads >= maxConcurrentReadsPerAdmission ||
        globalInFlightReads >= maxConcurrentReadsGlobal
      ) {
        writeJson(res, 429, { fixtureNotice: FIXTURE_NOTICE, error: "too_many_concurrent_reads" });
        return;
      }

      // Assign monotonic readSeq BEFORE awaiting the private reader so an older
      // slow read can never receive a higher snapshotSeq than a newer read.
      const readSeq = ++admission.nextReadSeq;
      const effectiveTimeoutMs = Math.min(readTimeoutMs, remainingAdmissionMs, snapshotTtlMs);
      const readAbort = new AbortController();
      activeReadAborts.add(readAbort);

      let clientDisconnected = false;
      let timedOut = false;
      let finishWait: (() => void) | null = null;
      const onResClose = () => {
        if (!res.writableFinished) {
          clientDisconnected = true;
          readAbort.abort();
          finishWait?.();
        }
      };
      res.once("close", onResClose);

      const timeoutHandle = setTimeout(() => {
        timedOut = true;
        readAbort.abort();
        finishWait?.();
      }, effectiveTimeoutMs);

      admission.inFlightReads += 1;
      globalInFlightReads += 1;
      privateReaderCalls += 1;

      const readerPromise: Promise<{ ok: true; value: PrivateScopeReadResult } | { ok: false }> =
        Promise.resolve()
          .then(() => options.privateReader.readScopeSnapshot(admission.scopeId, readStartTime, readAbort.signal))
          .then(
            (value) => ({ ok: true as const, value }),
            () => ({ ok: false as const }),
          );

      // Always release in-flight slot once the underlying promise settles (even if abandoned on timeout/abort).
      void readerPromise.finally(() => {
        admission.inFlightReads = Math.max(0, admission.inFlightReads - 1);
        globalInFlightReads = Math.max(0, globalInFlightReads - 1);
        activeReadAborts.delete(readAbort);
      });

      const waitAbort = new Promise<{ aborted: true }>((resolve) => {
        finishWait = () => resolve({ aborted: true });
        if (closed || clientDisconnected || timedOut) resolve({ aborted: true });
      });

      const outcome = await Promise.race([
        readerPromise.then((r) => ({ aborted: false as const, r })),
        waitAbort,
      ]);

      clearTimeout(timeoutHandle);
      res.off("close", onResClose);

      if (closed || clientDisconnected || res.writableFinished) {
        return;
      }
      if (outcome.aborted || timedOut) {
        writeJson(res, 504, { fixtureNotice: FIXTURE_NOTICE, error: "private_reader_timeout" });
        return;
      }

      const rawResult: PrivateScopeReadResult = outcome.r.ok
        ? outcome.r.value
        : { state: "unknown", observedAt: readStartTime, reason: "private_reader_error" };

      // Re-verify admission and monotonic clock after async private read.
      const postReadTime = now();
      if (postReadTime === null) {
        writeJson(res, 503, { fixtureNotice: FIXTURE_NOTICE, error: "clock_unavailable" });
        return;
      }
      if (
        !admission.active ||
        postReadTime >= admission.expiresAt ||
        revokedPrincipals.has(admission.principalId) ||
        !accounts.get(admission.principalId)?.allowedScopes.has(admission.scopeId)
      ) {
        authFailures++;
        writeJson(res, 401, { fixtureNotice: FIXTURE_NOTICE, error: "admission_invalidated_during_read" });
        return;
      }

      // Reject out-of-order stale read whose readSeq was already superseded by a newer completed read.
      if (readSeq <= admission.completedReadSeq) {
        writeJson(res, 409, { fixtureNotice: FIXTURE_NOTICE, error: "stale_read_superseded" });
        return;
      }
      admission.completedReadSeq = readSeq;

      const unknownExpiresAt = Math.min(admission.expiresAt, readStartTime + snapshotTtlMs);
      const sendUnknown = (reason: string, expiresAt = unknownExpiresAt): void => {
        const body: ViewerSnapshotResponse = {
          fixtureNotice: FIXTURE_NOTICE,
          version: 1,
          deliveryMode: "snapshot-only",
          pushVerified: false,
          admissionId: admission.admissionId,
          principalId: admission.principalId,
          scopeId: admission.scopeId,
          snapshotSeq: readSeq,
          observedAt: postReadTime,
          expiresAt,
          state: "unknown",
          reason,
          questions: null,
        };
        writeJson(res, 200, body);
      };

      if (!rawResult || typeof rawResult !== "object" || rawResult.state !== "verified") {
        sendUnknown(
          rawResult && typeof rawResult === "object" && typeof (rawResult as { reason?: unknown }).reason === "string"
            ? (rawResult as { reason: string }).reason
            : "unverified_private_state",
        );
        return;
      }

      // Strict observedAt validation: never coerce invalid or future observedAt to postReadTime.
      if (!safeNat(rawResult.observedAt) || rawResult.observedAt > postReadTime) {
        sendUnknown("invalid_observed_at");
        return;
      }

      // Bound snapshot TTL from readStartTime / observedAt (never extend TTL after a slow async read).
      const ttlBase = Math.min(readStartTime, rawResult.observedAt);
      const snapshotExpiresAt = Math.min(admission.expiresAt, ttlBase + snapshotTtlMs);
      if (postReadTime >= snapshotExpiresAt) {
        sendUnknown("snapshot_expired_during_read", snapshotExpiresAt);
        return;
      }

      if (!Array.isArray(rawResult.questions) || rawResult.questions.length > MAX_QUESTIONS) {
        sendUnknown("question_inventory_out_of_bounds", snapshotExpiresAt);
        return;
      }

      const projected: ProjectedQuestionCard[] = [];
      const seenCards = new Set<string>();
      const seenDialogs = new Set<string>();
      for (const q of rawResult.questions) {
        const card = validateAndProjectQuestion(q, admission.scopeId);
        if (!card || seenCards.has(card.cardId) || seenDialogs.has(card.rpcDialogId)) {
          sendUnknown("unattested_or_invalid_question_record", snapshotExpiresAt);
          return;
        }
        seenCards.add(card.cardId);
        seenDialogs.add(card.rpcDialogId);
        projected.push(card);
      }

      const verifiedBody: ViewerSnapshotResponse = {
        fixtureNotice: FIXTURE_NOTICE,
        version: 1,
        deliveryMode: "snapshot-only",
        pushVerified: false,
        admissionId: admission.admissionId,
        principalId: admission.principalId,
        scopeId: admission.scopeId,
        snapshotSeq: readSeq,
        observedAt: rawResult.observedAt,
        expiresAt: snapshotExpiresAt,
        state: "verified",
        questions: projected,
      };
      if (Buffer.byteLength(JSON.stringify(verifiedBody), "utf8") > MAX_SNAPSHOT_BYTES) {
        sendUnknown("snapshot_exceeds_frame_bound", snapshotExpiresAt);
        return;
      }
      writeJson(res, 200, verifiedBody);
      return;
    }

    // Fail closed on every other route (no agents, timelines, files, ws, answers, approvals).
    deniedRoutes++;
    writeJson(res, 404, { fixtureNotice: FIXTURE_NOTICE, error: "route_not_allowed" });
  });

  server.requestTimeout = 5_000;
  server.headersTimeout = 5_000;

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    if (socketPath) {
      server.listen(socketPath, () => {
        try {
          chmodSync(socketPath, 0o600);
        } catch (err) {
          server.close(() => {
            try {
              unlinkSync(socketPath);
            } catch {
              // Ignore cleanup error after failed chmod.
            }
            reject(err);
          });
          return;
        }
        resolve();
      });
    } else {
      server.listen(portOption, "127.0.0.1", () => resolve());
    }
  });

  const addr = server.address();
  const boundPort = !socketPath && addr && typeof addr === "object" ? addr.port : null;
  const baseUrl = boundPort !== null ? `http://127.0.0.1:${boundPort}` : null;

  return Object.freeze({
    baseUrl,
    port: boundPort,
    socketPath,
    server,
    stats: () => {
      const sample = readClock();
      const liveTime = safeNat(sample) && sample >= clockFloor ? sample : null;
      return Object.freeze({
        privateReaderCalls,
        authFailures,
        deniedRoutes,
        answersSent: 0 as const,
        activeAdmissions:
          liveTime === null
            ? 0
            : [...admissions.values()].filter(
                (a) => a.active && liveTime < a.expiresAt && !revokedPrincipals.has(a.principalId),
              ).length,
      });
    },
    revokeAdmission(admissionId: string) {
      const rec = admissions.get(admissionId);
      if (!rec) return false;
      rec.active = false;
      return true;
    },
    revokePrincipal(principalId: string) {
      revokedPrincipals.add(principalId);
      for (const rec of admissions.values()) {
        if (rec.principalId === principalId) rec.active = false;
      }
    },
    setAllowedScopes(principalId: string, scopes: readonly string[]) {
      const acc = accounts.get(principalId);
      if (!acc) return;
      acc.allowedScopes = new Set(scopes.filter((s) => SCOPE_RE.test(s)));
      for (const rec of admissions.values()) {
        if (rec.principalId === principalId && !acc.allowedScopes.has(rec.scopeId)) {
          rec.active = false;
        }
      }
    },
    async close() {
      if (closed) return;
      closed = true;
      for (const ac of activeReadAborts) ac.abort();
      activeReadAborts.clear();
      for (const rec of admissions.values()) rec.active = false;
      admissions.clear();
      secretKey.fill(0);
      server.closeAllConnections?.();
      await new Promise<void>((resolve) => server.close(() => resolve()));
      if (socketPath) {
        try {
          unlinkSync(socketPath);
        } catch {
          // Ignore already removed socket.
        }
      }
    },
  });
}

function currentExpired(rec: ActiveAdmission, t: number): boolean {
  return t >= rec.expiresAt;
}

/**
 * Owned-fixture cleanup registry. Tracks only explicitly registered owned
 * fixture child processes and loopback/socket listeners so teardown never
 * affects unrelated processes.
 */
export interface OwnedFixtureCleanup {
  trackChild(child: ChildProcess, label: string): void;
  trackListener(entry: { close(): Promise<void> | void; host?: string; port?: number | null; socketPath?: string | null; label: string }): void;
  cleanup(): Promise<{
    childrenTerminated: number;
    childrenAlreadyExited: number;
    listenersClosed: number;
    portsVerifiedClosed: number[];
  }>;
}

export function createOwnedFixtureCleanup(): OwnedFixtureCleanup {
  const children: Array<{ child: ChildProcess; label: string }> = [];
  const listeners: Array<{
    close(): Promise<void> | void;
    host?: string;
    port?: number | null;
    socketPath?: string | null;
    label: string;
  }> = [];

  return Object.freeze({
    trackChild(child, label) {
      children.push({ child, label });
    },
    trackListener(entry) {
      listeners.push(entry);
    },
    async cleanup() {
      let listenersClosed = 0;
      const portsVerifiedClosed: number[] = [];
      for (const entry of [...listeners].reverse()) {
        try {
          await entry.close();
          listenersClosed++;
        } catch {
          // Continue closing remaining owned resources.
        }
        if (typeof entry.port === "number" && entry.port > 0) {
          const closedOk = await verifyPortRefused(entry.host ?? "127.0.0.1", entry.port);
          if (closedOk) portsVerifiedClosed.push(entry.port);
        }
      }
      listeners.length = 0;

      let childrenTerminated = 0;
      let childrenAlreadyExited = 0;
      for (const { child } of [...children].reverse()) {
        if (child.exitCode !== null || child.signalCode !== null) {
          childrenAlreadyExited++;
          continue;
        }
        const exited = new Promise<void>((resolve) => {
          child.once("close", () => resolve());
          child.once("exit", () => resolve());
        });
        try {
          child.kill("SIGTERM");
        } catch {
          // Process may have exited between check and signal.
        }
        await Promise.race([exited, delay(800)]);
        if (child.exitCode === null && child.signalCode === null) {
          try {
            child.kill("SIGKILL");
          } catch {
            // Ignore race if already exited.
          }
          await Promise.race([exited, delay(1_200)]);
        }
        childrenTerminated++;
      }
      children.length = 0;

      return { childrenTerminated, childrenAlreadyExited, listenersClosed, portsVerifiedClosed };
    },
  });
}

async function verifyPortRefused(host: string, port: number): Promise<boolean> {
  return new Promise<boolean>((resolve) => {
    const socket = createConnection({ host, port });
    socket.once("connect", () => {
      socket.destroy();
      resolve(false);
    });
    socket.once("error", () => {
      socket.destroy();
      resolve(true);
    });
    socket.setTimeout(500, () => {
      socket.destroy();
      resolve(false);
    });
  });
}
