import { randomBytes } from "node:crypto";
import { createInterface } from "node:readline";
import type { ChildProcess } from "node:child_process";
import {
  sha256Hex,
  type NativeQuestionnaire,
  type PrivateQuestionReader,
  type PrivateQuestionRecord,
  type PrivateScopeReadResult,
  type QuestionCategory,
} from "./question-only-projection-server.mts";

/**
 * PRIVATE DAEMON READER ADAPTER FOR REAL PI / RPIV IN A DISPOSABLE FORK 12 DAEMON.
 *
 * Lives strictly on the private daemon side (NEVER imported by the viewer
 * client). Correlates:
 *  1. Actual spawned Pi child process launch/generation + verified `get_state`
 *     JSON-RPC handshake on that child's stdout.
 *  2. Separate Pi RPC `extension_ui_request` (`select`) dialog UUID observed on
 *     that same child's stdout + `RPIV_FIXTURE` toolCallId witness on stderr.
 *  3. Real Fork 12 `AgentManager` `permission_requested` / `permission_resolved`
 *     events carrying the native `turnId` and `rpiv-question:<toolCallId>` card.
 *
 * Fail-closed: any missing handshake, exited child, missing turnId, missing or
 * colliding rpcDialogId, or inventory disagreement returns `{ state: "unknown" }`.
 */

export interface ObservedPiChildLaunch {
  readonly generation: number;
  readonly launchNonce: string;
  readonly child: ChildProcess;
  pid: number | null;
  launched: boolean;
  handshakeVerified: boolean;
  exited: boolean;
  readonly observedToolCallIds: Set<string>;
  readonly observedSelectDialogs: Array<{ id: string; title: string; observedAt: number }>;
  stderrTail: string;
}

interface PendingPermissionObservation {
  readonly request: Record<string, unknown>;
  readonly cardId: string;
  readonly toolCallId: string;
  readonly turnId: string;
  readonly launchGeneration: number;
  readonly observedAt: number;
}

export interface AgentManagerLike {
  getAgent(agentId: string): {
    id: string;
    workspaceId?: string;
    provider?: string;
    session?: { id?: string; getPendingPermissions?: () => unknown[] } | null;
    pendingPermissions?: Map<string, Record<string, unknown>>;
  } | undefined;
  subscribe(
    listener: (entry: Record<string, unknown>) => void,
    options?: { agentId?: string; replayState?: boolean },
  ): () => void;
}

export interface PiPrivateReaderOptions {
  daemonId: string;
  scopeId: string;
  workspaceId: string;
  agentId?: string;
  category?: QuestionCategory;
  agentManager: AgentManagerLike;
  now?: () => number;
}

export interface PiPrivateQuestionReader extends PrivateQuestionReader {
  bindAgent(agentId: string): void;
  observeSpawnedPiChild(child: ChildProcess): ObservedPiChildLaunch;
  activeLaunch(): ObservedPiChildLaunch | null;
  launches(): readonly ObservedPiChildLaunch[];
  waitForAttestedQuestion(timeoutMs?: number): Promise<{
    launch: ObservedPiChildLaunch;
    cardId: string;
    toolCallId: string;
    turnId: string;
    rpcDialogId: string;
  }>;
  close(): void;
}

function extractNativeQuestionnaire(request: Record<string, unknown>): NativeQuestionnaire | null {
  const input = request.input;
  if (!input || typeof input !== "object" || Array.isArray(input)) return null;
  const rawQuestions = (input as Record<string, unknown>).questions;
  if (!Array.isArray(rawQuestions) || rawQuestions.length < 1 || rawQuestions.length > 4) return null;

  const questions = [];
  for (const item of rawQuestions) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return null;
    const q = item as Record<string, unknown>;
    if (typeof q.question !== "string" || typeof q.header !== "string" || !Array.isArray(q.options)) {
      return null;
    }
    const options = [];
    for (const rawOpt of q.options) {
      if (!rawOpt || typeof rawOpt !== "object" || Array.isArray(rawOpt)) return null;
      const opt = rawOpt as Record<string, unknown>;
      if (typeof opt.label !== "string" || typeof opt.description !== "string") return null;
      const mapped: { label: string; description: string; preview?: string } = {
        label: opt.label,
        description: opt.description,
      };
      if (typeof opt.preview === "string") mapped.preview = opt.preview;
      options.push(mapped);
    }
    questions.push({
      question: q.question,
      header: q.header,
      multiSelect: Boolean(q.multiSelect),
      allowOther: q.allowOther === undefined ? true : Boolean(q.allowOther),
      options,
    });
  }
  return { questions };
}

export function createPiPrivateQuestionReader(
  options: PiPrivateReaderOptions,
): PiPrivateQuestionReader {
  const category = options.category ?? "clarification";
  const now = options.now ?? Date.now;
  const launches: ObservedPiChildLaunch[] = [];
  const pendingByCardId = new Map<string, PendingPermissionObservation>();
  const waiters = new Set<() => void>();
  let currentAgentId: string | null = options.agentId ?? null;
  let generationCounter = 0;
  let closed = false;
  let retiredAny = false;
  let unsubscribe: () => void = () => {};

  const notifyWaiters = () => {
    for (const fn of [...waiters]) fn();
  };

  function currentActiveLaunch(): ObservedPiChildLaunch | null {
    for (let i = launches.length - 1; i >= 0; i--) {
      const rec = launches[i];
      if (!rec.exited && rec.launched && rec.handshakeVerified && typeof rec.pid === "number" && rec.pid > 0) {
        return rec;
      }
    }
    return null;
  }

  function observeSpawnedPiChild(child: ChildProcess): ObservedPiChildLaunch {
    const rec: ObservedPiChildLaunch = {
      generation: ++generationCounter,
      launchNonce: randomBytes(16).toString("hex"),
      child,
      pid: typeof child.pid === "number" ? child.pid : null,
      launched: typeof child.pid === "number" && child.pid > 0,
      handshakeVerified: false,
      exited: false,
      observedToolCallIds: new Set<string>(),
      observedSelectDialogs: [],
      stderrTail: "",
    };
    launches.push(rec);

    child.once("spawn", () => {
      rec.launched = true;
      rec.pid = typeof child.pid === "number" ? child.pid : null;
      notifyWaiters();
    });
    child.once("close", () => {
      rec.exited = true;
      // Clear any pending observations tied to the exited child launch.
      for (const [cardId, obs] of pendingByCardId) {
        if (obs.launchGeneration === rec.generation) pendingByCardId.delete(cardId);
      }
      notifyWaiters();
    });

    if (child.stdout) {
      createInterface({ input: child.stdout }).on("line", (line: string) => {
        let frame: Record<string, unknown>;
        try {
          frame = JSON.parse(line) as Record<string, unknown>;
        } catch {
          return;
        }
        if (frame.type === "response" && frame.command === "get_state" && frame.success === true) {
          rec.handshakeVerified = true;
          notifyWaiters();
        }
        if (
          frame.type === "extension_ui_request" &&
          frame.method === "select" &&
          typeof frame.id === "string" &&
          frame.id.length > 0
        ) {
          rec.observedSelectDialogs.push({
            id: frame.id,
            title: typeof frame.title === "string" ? frame.title : "",
            observedAt: now(),
          });
          notifyWaiters();
        }
      });
    }

    if (child.stderr) {
      child.stderr.on("data", (chunk: Buffer | string) => {
        const text = String(chunk);
        rec.stderrTail = (rec.stderrTail + text).slice(-8_000);
        for (const line of text.split(/\r?\n/)) {
          const idx = line.indexOf("RPIV_FIXTURE ");
          if (idx === -1) continue;
          try {
            const payload = JSON.parse(line.slice(idx + "RPIV_FIXTURE ".length)) as { toolCallId?: unknown };
            if (typeof payload.toolCallId === "string" && payload.toolCallId.length > 0) {
              rec.observedToolCallIds.add(payload.toolCallId);
              notifyWaiters();
            }
          } catch {
            // Ignore malformed non-fixture stderr lines.
          }
        }
      });
    }

    return rec;
  }

  function subscribeAgent(agentId: string): void {
    unsubscribe();
    pendingByCardId.clear();
    retiredAny = false;
    currentAgentId = agentId;
    unsubscribe = options.agentManager.subscribe(
      (entry) => {
        if (closed || currentAgentId !== agentId) return;
        const entryAgentId =
          typeof entry.agentId === "string"
            ? entry.agentId
            : entry.agent && typeof entry.agent === "object"
              ? (entry.agent as { id?: unknown }).id
              : undefined;
        if (entryAgentId !== agentId) return;

        if (entry.type === "agent_removed" || entry.type === "timeline_retirement") {
          pendingByCardId.clear();
          notifyWaiters();
          return;
        }
        if (entry.type !== "agent_stream" || !entry.event || typeof entry.event !== "object") return;
        const event = entry.event as Record<string, unknown>;

        if (event.type === "permission_requested") {
          const request = event.request as Record<string, unknown> | undefined;
          const turnId = event.turnId;
          const launch = currentActiveLaunch();
          if (
            !launch ||
            !request ||
            request.provider !== "pi" ||
            request.kind !== "question" ||
            typeof request.id !== "string" ||
            !request.id.startsWith("rpiv-question:") ||
            typeof turnId !== "string" ||
            turnId.length === 0
          ) {
            return;
          }
          const toolCallId = request.id.slice("rpiv-question:".length);
          if (!toolCallId) return;
          pendingByCardId.set(request.id, {
            request,
            cardId: request.id,
            toolCallId,
            turnId,
            launchGeneration: launch.generation,
            observedAt: now(),
          });
          notifyWaiters();
        } else if (event.type === "permission_resolved") {
          const reqId = event.requestId;
          if (typeof reqId === "string" && pendingByCardId.delete(reqId)) {
            retiredAny = true;
            notifyWaiters();
          }
        }
      },
      { agentId, replayState: false },
    );
  }

  if (currentAgentId) {
    subscribeAgent(currentAgentId);
  }

  function readScopeSnapshot(scopeId: string, nowMs: number): PrivateScopeReadResult {
    if (closed || scopeId !== options.scopeId || !currentAgentId) {
      return { state: "unknown", observedAt: nowMs, reason: "scope_not_enrolled" };
    }
    const agent = options.agentManager.getAgent(currentAgentId);
    if (!agent || agent.id !== currentAgentId || agent.provider !== "pi") {
      return { state: "unknown", observedAt: nowMs, reason: "agent_unavailable" };
    }
    if (agent.workspaceId && agent.workspaceId !== options.workspaceId) {
      return { state: "unknown", observedAt: nowMs, reason: "workspace_mismatch" };
    }
    const launch = currentActiveLaunch();
    if (!launch || typeof launch.pid !== "number") {
      return { state: "unknown", observedAt: nowMs, reason: "pi_launch_unattested" };
    }
    const managerPending = agent.pendingPermissions;
    if (!(managerPending instanceof Map)) {
      return { state: "unknown", observedAt: nowMs, reason: "pending_map_unavailable" };
    }

    // Reconcile manager pending map against provider session inventory if available.
    if (agent.session && typeof agent.session.getPendingPermissions === "function") {
      const providerPending = agent.session.getPendingPermissions();
      if (!Array.isArray(providerPending) || providerPending.length !== managerPending.size) {
        return { state: "unknown", observedAt: nowMs, reason: "provider_inventory_disagreement" };
      }
    }

    const questionEntries: Array<[string, Record<string, unknown>]> = [];
    for (const [id, req] of managerPending) {
      if (req && req.kind === "question") {
        questionEntries.push([id, req]);
      }
    }

    if (questionEntries.length === 0) {
      // Only claim verified-empty after an attested launch + settled retirement
      // or explicitly zero pending with zero stale observations.
      if (pendingByCardId.size > 0) {
        return { state: "unknown", observedAt: nowMs, reason: "stale_pending_observation" };
      }
      if (!retiredAny) {
        return { state: "unknown", observedAt: nowMs, reason: "no_verified_turn_yet" };
      }
      return { state: "verified", observedAt: nowMs, questions: [] };
    }

    const producerLaunchId = sha256Hex(
      "pi-real-launch-v1",
      options.daemonId,
      currentAgentId,
      launch.generation,
      launch.pid,
      launch.launchNonce,
    );

    const records: PrivateQuestionRecord[] = [];
    for (const [id, req] of questionEntries) {
      const obs = pendingByCardId.get(id);
      if (!obs || obs.request !== req || obs.launchGeneration !== launch.generation) {
        return { state: "unknown", observedAt: nowMs, reason: "question_launch_not_attested" };
      }
      if (!launch.observedToolCallIds.has(obs.toolCallId)) {
        return { state: "unknown", observedAt: nowMs, reason: "rpiv_tool_call_not_witnessed" };
      }
      const questionnaire = extractNativeQuestionnaire(req);
      if (!questionnaire) {
        return { state: "unknown", observedAt: nowMs, reason: "questionnaire_shape_invalid" };
      }
      const firstQ = questionnaire.questions[0];
      const dialog =
        launch.observedSelectDialogs.find(
          (d) => d.title.includes(firstQ.question) && d.id !== obs.toolCallId && d.id !== obs.cardId,
        ) ??
        launch.observedSelectDialogs.find((d) => d.id !== obs.toolCallId && d.id !== obs.cardId);
      if (!dialog) {
        return { state: "unknown", observedAt: nowMs, reason: "rpc_dialog_uuid_not_observed" };
      }
      records.push({
        cardId: obs.cardId,
        kind: "question",
        category,
        revision: 1,
        binding: {
          daemonId: options.daemonId,
          scopeId: options.scopeId,
          producerLaunchId,
          producerGeneration: launch.generation,
          handshakeAttested: true,
          turnId: obs.turnId,
          toolCallId: obs.toolCallId,
        },
        rpcDialogId: dialog.id,
        questionnaire,
      });
    }

    return {
      state: "verified",
      observedAt: nowMs,
      questions: records,
    };
  }

  async function waitForAttestedQuestion(timeoutMs = 15_000) {
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const snap = readScopeSnapshot(options.scopeId, now());
      const launch = currentActiveLaunch();
      if (snap.state === "verified" && snap.questions.length > 0 && launch) {
        const q = snap.questions[0];
        return {
          launch,
          cardId: q.cardId,
          toolCallId: q.binding.toolCallId,
          turnId: q.binding.turnId,
          rpcDialogId: q.rpcDialogId,
        };
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new Error(
          `Timed out waiting for attested Pi question (last state: ${snap.state === "unknown" ? snap.reason : "empty"})`,
        );
      }
      await new Promise<void>((resolve) => {
        const timer = setTimeout(() => {
          waiters.delete(wake);
          resolve();
        }, Math.min(remaining, 100));
        const wake = () => {
          clearTimeout(timer);
          waiters.delete(wake);
          resolve();
        };
        waiters.add(wake);
      });
    }
  }

  return Object.freeze({
    bindAgent: subscribeAgent,
    readScopeSnapshot,
    observeSpawnedPiChild,
    activeLaunch: currentActiveLaunch,
    launches: () => [...launches],
    waitForAttestedQuestion,
    close() {
      if (closed) return;
      closed = true;
      unsubscribe();
      pendingByCardId.clear();
      waiters.clear();
    },
  });
}
