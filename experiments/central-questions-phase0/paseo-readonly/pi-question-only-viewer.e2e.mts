import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer, request as httpRequest } from "node:http";
import { createRequire } from "node:module";
import { join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";

import {
  FIXTURE_NOTICE,
  createOwnedFixtureCleanup,
  startQuestionOnlyProjectionServer,
} from "./question-only-projection-server.mts";
import { createQuestionOnlyViewerClient } from "./question-only-viewer-client.mts";
import { createPiPrivateQuestionReader, type AgentManagerLike } from "./pi-private-reader.mts";

/**
 * REAL-PI DISPOSABLE FORK 12 QUESTION-ONLY VIEWER INTEGRATION PROOF.
 *
 * Extends the pinned pi-daemon-receipt reproduction (Fork 12 b26c8fc5 +
 * Pi 1.5.0 + RPIV 2.16.0 Cedar/Maple, deterministic loopback responder, zero
 * hosted models, fresh HOME/TMPDIR, answersSent=0) with:
 *  1. An independently authenticated disposable question-only viewer boundary
 *     around the private daemon reader (NOT native Paseo auth).
 *  2. Fail-closed auth, scope, old-admission, arbitrary-route, and write checks.
 *  3. Disconnect -> immediate invalidation -> fresh sign-in + complete snapshot
 *     preserving local draft on the exact same verified binding.
 *  4. Real Pi producer reopen (stable agent ID if supported, else explicit
 *     replacement agent) reusing fictional toolCallId ("call_fixture_tree_1")
 *     and proving old drafts are NOT inherited.
 *  5. Owned-fixture cleanup verification with an unrelated sentinel preserved.
 */

const scratchRoot = resolve(process.argv[2] ?? "");
if (!process.argv[2]) {
  process.stderr.write("Usage: node --import tsx pi-question-only-viewer.e2e.mts <scratch-root>\n");
  process.exit(2);
}

const home = process.env.HOME;
if (!home) {
  throw new Error("Fresh disposable HOME is required");
}
const agentDir = join(home, "agent");
mkdirSync(agentDir, { recursive: true });

const fork12Root = join(scratchRoot, "fork12");
const piBinary = join(scratchRoot, "node_modules/.bin/pi");
const rpivExtension = join(scratchRoot, "node_modules/@juicesharp/rpiv-ask-user-question/index.ts");
const observeExtension = join(scratchRoot, "observe-question.ts");
const source = (rel: string) =>
  import(pathToFileURL(join(fork12Root, "packages/server/src/server", rel)).href);
const logger = createRequire(join(fork12Root, "package.json"))("pino")({ level: "silent" });

const PINNED_PI_LOCK_SHA256 = "b4bac5df54d3d6d100348ef35ecb716896e3ae56c23c9a3236d9365cdf8062ea";
const PINNED_FORK12_REV = "b26c8fc52c70bef5175a74c061a1cd1be5d6c897";

const piLockSha256 = createHash("sha256")
  .update(readFileSync(join(scratchRoot, "package-lock.json")))
  .digest("hex");
assert.equal(
  piLockSha256,
  PINNED_PI_LOCK_SHA256,
  `Scratch package-lock.json SHA-256 mismatch: ${piLockSha256}`,
);

const fork12Pkg = JSON.parse(readFileSync(join(fork12Root, "package.json"), "utf8")) as {
  name?: string;
  version?: string;
};
assert.equal(fork12Pkg.version, "0.20.1", `Unexpected Fork 12 package.json version: ${fork12Pkg.version}`);

const provenanceFile = join(scratchRoot, ".fork12-provenance.json");
let fork12SourceRev = "unattested_external_scratch";
let fork12ProvenanceVerified = false;
let fork12TreeSha: string | null = null;
if (existsSync(provenanceFile)) {
  const prov = JSON.parse(readFileSync(provenanceFile, "utf8")) as {
    commit?: string;
    treeSha?: string;
    archiveSha256?: string;
  };
  if (typeof prov.commit === "string" && /^[a-f0-9]{40}$/.test(prov.commit)) {
    assert.equal(prov.commit, PINNED_FORK12_REV, `Scratch Fork 12 commit mismatch: ${prov.commit}`);
    fork12SourceRev = prov.commit;
    fork12ProvenanceVerified = true;
    fork12TreeSha = typeof prov.treeSha === "string" ? prov.treeSha : null;
  }
}

const QUESTION_TEXT = "Which fictional tree?";
const REUSED_TOOL_CALL_ID = "call_fixture_tree_1";
const VIEWER_A_CRED = {
  principalId: "fixture-viewer-pi",
  secret: "disposable-pi-viewer-secret-01",
  scopeId: "scope-pi-fixture",
};
const VIEWER_B_CRED = {
  principalId: "fixture-viewer-other",
  secret: "disposable-other-viewer-secret-02",
  scopeId: "scope-other-fixture",
};

let modelCalls = 0;
let emitQuestionOnNextCall = true;
let sawAskTool = false;
let answersSent = 0;

const modelServer = createServer((req, res) => {
  if (req.method !== "POST" || req.url !== "/v1/chat/completions") {
    res.writeHead(404).end();
    return;
  }
  let raw = "";
  req.on("data", (chunk) => {
    raw += chunk;
    if (raw.length > 200_000) req.destroy();
  });
  req.on("end", () => {
    let payload: { tools?: Array<{ function?: { name?: string } }> };
    try {
      payload = JSON.parse(raw);
    } catch {
      res.writeHead(400).end();
      return;
    }
    modelCalls += 1;
    const hasTool = (payload.tools ?? []).some((t) => t.function?.name === "ask_user_question");
    if (hasTool) sawAskTool = true;
    res.writeHead(200, { "Content-Type": "text/event-stream", Connection: "close" });
    const emit = (delta: Record<string, unknown>, finish_reason: string | null = null) =>
      res.write(
        "data: " +
          JSON.stringify({
            id: `chatcmpl-fixture-${modelCalls}`,
            object: "chat.completion.chunk",
            created: 1_000_000_000 + modelCalls,
            model: "fixture",
            choices: [{ index: 0, delta, finish_reason }],
          }) +
          "\n\n",
      );
    emit({ role: "assistant" });
    if (emitQuestionOnNextCall && hasTool) {
      emitQuestionOnNextCall = false;
      emit({
        tool_calls: [
          {
            index: 0,
            id: REUSED_TOOL_CALL_ID,
            type: "function",
            function: {
              name: "ask_user_question",
              arguments: JSON.stringify({
                questions: [
                  {
                    question: QUESTION_TEXT,
                    header: "Tree",
                    multiSelect: false,
                    options: [
                      { label: "Cedar", description: "A fictional cedar" },
                      { label: "Maple", description: "A fictional maple" },
                    ],
                  },
                ],
              }),
            },
          },
        ],
      });
      emit({}, "tool_calls");
    } else {
      emit({ content: "Fixture complete" });
      emit({}, "stop");
    }
    res.end("data: [DONE]\n\n");
  });
});

function rawHttp(
  baseUrl: string,
  method: string,
  path: string,
  headers: Record<string, string> = {},
  body?: string,
): Promise<{ status: number; bodyText: string }> {
  const u = new URL(baseUrl);
  return new Promise((resolvePromise, reject) => {
    const reqHeaders: Record<string, string> = { ...headers };
    if (body !== undefined && reqHeaders["Content-Length"] === undefined) {
      reqHeaders["Content-Length"] = String(Buffer.byteLength(body, "utf8"));
    }
    const req = httpRequest(
      { hostname: u.hostname, port: Number(u.port), method, path, headers: reqHeaders },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (c: Buffer) => chunks.push(c));
        res.on("end", () =>
          resolvePromise({
            status: res.statusCode ?? 0,
            bodyText: Buffer.concat(chunks).toString("utf8"),
          }),
        );
      },
    );
    req.on("error", reject);
    if (body !== undefined) req.write(body);
    req.end();
  });
}

const ownedCleanup = createOwnedFixtureCleanup();
const sentinel = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });
let ctx: {
  daemon: {
    daemon: {
      getListenTarget: () => { host?: string } | null;
      getServerId: () => string;
      agentManager: AgentManagerLike;
    };
    staticDir: string;
    port: number;
  };
  client: Record<string, (...args: unknown[]) => Promise<unknown>>;
  cleanup: () => Promise<void>;
} | null = null;
let piReader: ReturnType<typeof createPiPrivateQuestionReader> | null = null;
let viewerServer: Awaited<ReturnType<typeof startQuestionOnlyProjectionServer>> | null = null;
let viewerClient: ReturnType<typeof createQuestionOnlyViewerClient> | null = null;
let receipt: Record<string, unknown> | null = null;

try {
  await new Promise<void>((resolvePromise, reject) => {
    modelServer.once("error", reject);
    modelServer.listen(0, "127.0.0.1", () => resolvePromise());
  });
  const modelAddr = modelServer.address();
  assert(modelAddr && typeof modelAddr === "object");
  ownedCleanup.trackListener({
    close: () =>
      new Promise<void>((resolvePromise) => {
        modelServer.closeAllConnections?.();
        modelServer.close(() => resolvePromise());
      }),
    host: "127.0.0.1",
    port: modelAddr.port,
    label: "loopback-model-responder",
  });

  writeFileSync(
    join(agentDir, "models.json"),
    JSON.stringify({
      providers: {
        testloop: {
          baseUrl: `http://127.0.0.1:${modelAddr.port}/v1`,
          api: "openai-completions",
          apiKey: "synthetic-not-a-credential",
          models: [{ id: "fixture", name: "Fixture", reasoning: false }],
        },
      },
    }),
    { mode: 0o600 },
  );

  const { createDaemonTestContext } = await source("test-utils/daemon-test-context.ts");
  const { PiRpcAgentClient } = await source("agent/providers/pi/agent.ts");
  const { PiCliRuntime } = await source("agent/providers/pi/cli-runtime.ts");

  const spawnedChildren: ReturnType<typeof spawn>[] = [];
  const runtime = new PiCliRuntime({
    logger,
    command: [piBinary],
    requestTimeoutMs: 10_000,
    spawnProcess: (spec: { argv: string[]; cwd: string; wrap?: unknown }) => {
      assert.equal(spec.argv[0], piBinary);
      assert(spec.argv.includes("rpc"));
      assert(!spec.wrap, "Unexpected launch wrapper");
      const child = spawn(
        piBinary,
        [
          ...spec.argv.slice(1),
          "--provider",
          "testloop",
          "--model",
          "fixture",
          "--extension",
          rpivExtension,
          "--extension",
          observeExtension,
        ],
        {
          cwd: spec.cwd,
          env: {
            PATH: process.env.PATH,
            HOME: home,
            TMPDIR: process.env.TMPDIR,
            PI_CODING_AGENT_DIR: agentDir,
          },
          stdio: ["pipe", "pipe", "pipe"],
        },
      );
      spawnedChildren.push(child);
      ownedCleanup.trackChild(child, `pi-child-${spawnedChildren.length}`);
      piReader?.observeSpawnedPiChild(child);
      return child;
    },
  });

  class ZeroAnswerPiRpcAgentClient extends PiRpcAgentClient {
    async createSession(...args: unknown[]) {
      const session = await super.createSession(...args);
      if (typeof session.respondToPermission === "function") {
        session.respondToPermission = async () => {
          answersSent += 1;
          throw new Error("answersSent must remain 0 in question-only viewer fixture");
        };
      }
      return session;
    }
    async resumeSession(...args: unknown[]) {
      const session = await super.resumeSession(...args);
      if (typeof session.respondToPermission === "function") {
        session.respondToPermission = async () => {
          answersSent += 1;
          throw new Error("answersSent must remain 0 in question-only viewer fixture");
        };
      }
      return session;
    }
  }

  const pi = new ZeroAnswerPiRpcAgentClient({ logger, runtime });
  ctx = (await createDaemonTestContext({
    agentClients: { pi },
    daemonVersion: "0.20.1",
    mcpEnabled: false,
    isDev: true,
    pluginsEnabled: false,
    relayEnabled: false,
    resumeOnStartup: false,
    lazyTerminalWorker: true,
  })) as typeof ctx;
  assert.equal(ctx!.daemon.daemon.getListenTarget()?.host, "127.0.0.1");

  const wsResult = (await ctx!.client.createWorkspace({
    source: { kind: "directory", path: ctx!.daemon.staticDir },
  })) as { workspace: { id: string } };
  const workspaceId = wsResult.workspace.id;
  const daemonId = ctx!.daemon.daemon.getServerId();

  // Construct private Pi reader BEFORE createAgent so every spawned Pi child
  // is observed from byte 0 (including its get_state RPC handshake).
  piReader = createPiPrivateQuestionReader({
    daemonId,
    scopeId: VIEWER_A_CRED.scopeId,
    workspaceId,
    agentManager: ctx!.daemon.daemon.agentManager,
  });

  const row1 = (await ctx!.client.createAgent({
    workspaceId,
    cwd: ctx!.daemon.staticDir,
    provider: "pi",
    model: "testloop/fixture",
  })) as { id: string };
  piReader.bindAgent(row1.id);

  viewerServer = await startQuestionOnlyProjectionServer({
    host: "127.0.0.1",
    port: 0,
    viewers: [
      { ...VIEWER_A_CRED, allowedScopes: [VIEWER_A_CRED.scopeId], role: "question-only-viewer" },
      { ...VIEWER_B_CRED, allowedScopes: [VIEWER_B_CRED.scopeId], role: "question-only-viewer" },
    ],
    privateReader: piReader,
  });
  ownedCleanup.trackListener({
    close: () => viewerServer!.close(),
    host: "127.0.0.1",
    port: viewerServer.port,
    label: "question-only-viewer-server",
  });

  // Phase 0: Fail-closed auth/scope/route/write checks before any authorized read.
  const base = viewerServer.baseUrl!;
  assert.equal((await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot")).status, 401);
  assert.equal(
    (
      await rawHttp(
        base,
        "POST",
        "/fixture/v1/viewer/sign-in",
        { "Content-Type": "application/json" },
        JSON.stringify({
          principalId: VIEWER_B_CRED.principalId,
          secret: VIEWER_B_CRED.secret,
          scopeId: VIEWER_A_CRED.scopeId,
        }),
      )
    ).status,
    403,
  );
  assert.equal(
    (
      await rawHttp(
        base,
        "POST",
        "/fixture/v1/viewer/sign-in",
        { "Content-Type": "application/json" },
        JSON.stringify({ ...VIEWER_A_CRED, clientId: "clid_owner_impersonation" }),
      )
    ).status,
    400,
  );
  for (const [method, path] of [
    ["GET", "/api/agents"],
    ["GET", "/api/files"],
    ["GET", "/api/timeline"],
    ["POST", "/fixture/v1/viewer/answer"],
    ["POST", "/fixture/v1/viewer/snapshot"],
  ] as const) {
    const r = await rawHttp(base, method, path);
    assert(r.status === 404 || r.status === 405, `Expected 404/405 for ${method} ${path}, got ${r.status}`);
  }
  assert.equal(viewerServer.stats().privateReaderCalls, 0);

  // Phase 1: Real Pi turn 1 produces pending Cedar/Maple question.
  await ctx!.client.sendMessage(row1.id, "Use the question tool for the synthetic test.");
  const q1 = await piReader.waitForAttestedQuestion(20_000);
  assert.equal(modelCalls, 1);
  assert.equal(sawAskTool, true);
  assert.equal(q1.cardId, `rpiv-question:${REUSED_TOOL_CALL_ID}`);
  assert.notEqual(q1.rpcDialogId, REUSED_TOOL_CALL_ID);
  assert(q1.launch.handshakeVerified && q1.launch.pid && q1.launch.pid > 0);

  // Independent viewer client signs in with disposable fixture credentials.
  viewerClient = createQuestionOnlyViewerClient({ baseUrl: base });
  assert.equal(viewerClient.panel().kind, "unknown");

  const panel1 = await viewerClient.connectAndSnapshot(VIEWER_A_CRED);
  assert.equal(panel1.kind, "cards");
  assert.equal(panel1.fixtureNotice, FIXTURE_NOTICE);
  assert.equal(panel1.deliveryMode, "snapshot-only");
  assert.equal(panel1.pushVerified, false);
  assert.equal(panel1.questions.length, 1);
  const card1 = panel1.questions[0].card;
  assert.equal(card1.cardId, `rpiv-question:${REUSED_TOOL_CALL_ID}`);
  assert.equal(card1.rpcDialogId, q1.rpcDialogId);
  assert.equal(card1.binding.turnId, q1.turnId);
  assert.equal(card1.binding.producerGeneration, q1.launch.generation);
  assert.equal(card1.binding.handshakeAttested, true);
  assert.deepEqual(
    card1.questionnaire.questions[0].options.map((o) => o.label),
    ["Cedar", "Maple"],
  );
  const admission1 = panel1.admissionId;

  // Save local draft on real Pi launch 1.
  assert.equal(viewerClient.saveDraft(0, "Synthetic local draft for launch 1"), true);
  assert.equal(viewerClient.readDraft(0), "Synthetic local draft for launch 1");

  // Phase 2: Disconnect -> immediate hide -> old admission rejected -> fresh reconnect preserves same-binding draft.
  await viewerClient.signOutAndDisconnect();
  assert.equal(viewerClient.panel().kind, "unknown");
  assert.equal(viewerClient.readDraft(0), null);
  const readsBeforeStaleCheck = viewerServer.stats().privateReaderCalls;
  assert.equal(
    (
      await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", {
        Authorization: "Bearer invalid-or-old-token",
        "X-Fixture-Admission-Id": admission1,
        "X-Fixture-Scope": VIEWER_A_CRED.scopeId,
      })
    ).status,
    401,
  );
  assert.equal(viewerServer.stats().privateReaderCalls, readsBeforeStaleCheck);

  const panel2 = await viewerClient.connectAndSnapshot(VIEWER_A_CRED);
  assert.equal(panel2.kind, "cards");
  assert.notEqual(panel2.admissionId, admission1);
  assert.equal(panel2.questions[0].card.binding.bindingDigest, card1.binding.bindingDigest);
  assert.equal(viewerClient.readDraft(0), "Synthetic local draft for launch 1");

  // Phase 3: Real Pi producer reopen/replacement reusing fictional toolCallId ("call_fixture_tree_1").
  // Cancel without answering (answersSent stays 0), then try stable-agent refreshAgent reopen.
  await ctx!.client.cancelAgent(row1.id);
  let reopenKind: "stable_agent_reopen" | "replacement_agent_same_daemon" = "stable_agent_reopen";
  let agent2Id = row1.id;
  const launchesBeforeReopen = piReader.launches().length;

  try {
    await ctx!.client.refreshAgent(row1.id);
    // Allow brief settle for reopened Pi child spawn + verified get_state handshake.
    for (let i = 0; i < 60; i++) {
      const active = piReader.activeLaunch();
      if (active && active.generation > q1.launch.generation && !active.exited) break;
      await delay(50);
    }
  } catch {
    reopenKind = "replacement_agent_same_daemon";
  }

  // Verify viewer hides old card (unknown/idle, never showing launch 1's card).
  const midPanel = await viewerClient.refresh();
  assert.notEqual(midPanel.kind, "cards", "old launch 1 question must not remain visible after cancel/reopen");

  const activeAfterReopen = piReader.activeLaunch();
  if (
    reopenKind !== "stable_agent_reopen" ||
    piReader.launches().length <= launchesBeforeReopen ||
    !activeAfterReopen ||
    activeAfterReopen.generation <= q1.launch.generation
  ) {
    // refreshAgent did not leave a live handshaked replacement Pi child; fall back to
    // a replacement Pi agent on the same disposable daemon and record it honestly.
    reopenKind = "replacement_agent_same_daemon";
    const row2 = (await ctx!.client.createAgent({
      workspaceId,
      cwd: ctx!.daemon.staticDir,
      provider: "pi",
      model: "testloop/fixture",
    })) as { id: string };
    agent2Id = row2.id;
    piReader.bindAgent(row2.id);
  }

  // Re-arm deterministic loopback responder with the EXACT SAME fictional toolCallId and Cedar/Maple options.
  emitQuestionOnNextCall = true;
  await ctx!.client.sendMessage(agent2Id, "Use the question tool for the synthetic reopen test.");
  const q2 = await piReader.waitForAttestedQuestion(20_000);
  assert.equal(modelCalls, 2);
  assert.equal(q2.cardId, `rpiv-question:${REUSED_TOOL_CALL_ID}`);
  assert.notEqual(q2.rpcDialogId, REUSED_TOOL_CALL_ID);
  assert.notEqual(q2.rpcDialogId, q1.rpcDialogId);
  assert.notEqual(q2.turnId, q1.turnId);
  assert.notEqual(q2.launch.pid, q1.launch.pid);
  assert(q2.launch.generation > q1.launch.generation);

  // Fresh viewer sign-in + complete current snapshot after reopen/replacement.
  const panel3 = await viewerClient.connectAndSnapshot(VIEWER_A_CRED);
  assert.equal(panel3.kind, "cards");
  assert.notEqual(panel3.admissionId, panel2.admissionId);
  const card2 = panel3.questions[0].card;
  assert.equal(card2.cardId, `rpiv-question:${REUSED_TOOL_CALL_ID}`);
  assert.equal(card2.rpcDialogId, q2.rpcDialogId);
  assert.notEqual(card2.binding.producerLaunchId, card1.binding.producerLaunchId);
  assert.notEqual(card2.binding.turnId, card1.binding.turnId);
  assert.notEqual(card2.binding.bindingDigest, card1.binding.bindingDigest);
  assert.deepEqual(
    card2.questionnaire.questions[0].options.map((o) => o.label),
    ["Cedar", "Maple"],
  );
  // CRITICAL: reused fictional toolCallId & identical Cedar/Maple labels MUST NOT inherit old draft!
  assert.equal(viewerClient.readDraft(0), "", "reused toolCallId after reopen must not inherit old draft");

  assert.equal(answersSent, 0);
  assert.equal(viewerServer.stats().answersSent, 0);

  // Capture pre-cleanup stats, then verify owned teardown + unrelated sentinel preservation.
  const serverStats = viewerServer.stats();
  await viewerClient.signOutAndDisconnect();
  viewerClient.close();
  viewerClient = null;
  piReader.close();
  piReader = null;
  await ctx!.cleanup();
  ctx = null;

  const cleanupSummary = await ownedCleanup.cleanup();
  const sentinelAliveAfterCleanup =
    sentinel.exitCode === null &&
    sentinel.signalCode === null &&
    (() => {
      try {
        process.kill(sentinel.pid!, 0);
        return true;
      } catch {
        return false;
      }
    })();
  assert.equal(sentinelAliveAfterCleanup, true, "Unrelated sentinel must survive owned-fixture cleanup");

  receipt = {
    fixtureNotice: FIXTURE_NOTICE,
    fork12SourceRev,
    runtimeProvenance: {
      piLockSha256,
      piLockMatchesPinned: piLockSha256 === PINNED_PI_LOCK_SHA256,
      fork12PackageVersion: fork12Pkg.version,
      fork12ProvenanceVerified,
      fork12TreeSha,
    },
    deliveryMode: "snapshot-only",
    viewerPushVerified: false,
    viewerAuthVerified: true,
    reopenKind,
    sameAgentIdOnReopen: agent2Id === row1.id,
    modelCalls,
    reusedToolCallId: REUSED_TOOL_CALL_ID,
    launch1: {
      generation: q1.launch.generation,
      childPid: q1.launch.pid,
      handshake: q1.launch.handshakeVerified,
      turnId: q1.turnId,
      rpcDialogId: q1.rpcDialogId,
      cardId: card1.cardId,
      bindingDigestPrefix: card1.binding.bindingDigest.slice(0, 16),
    },
    launch2: {
      generation: q2.launch.generation,
      childPid: q2.launch.pid,
      handshake: q2.launch.handshakeVerified,
      turnId: q2.turnId,
      rpcDialogId: q2.rpcDialogId,
      cardId: card2.cardId,
      bindingDigestPrefix: card2.binding.bindingDigest.slice(0, 16),
    },
    sameBindingDraftPreservedOnReconnect: true,
    oldDraftInheritedAfterReopen: false,
    choices: ["Cedar", "Maple"],
    answersSent,
    serverStats,
    cleanupSummary: {
      childrenTerminated: cleanupSummary.childrenTerminated,
      childrenAlreadyExited: cleanupSummary.childrenAlreadyExited,
      listenersClosed: cleanupSummary.listenersClosed,
      portsVerifiedClosedCount: cleanupSummary.portsVerifiedClosed.length,
      unrelatedSentinelPreserved: sentinelAliveAfterCleanup,
    },
  };
  console.log(JSON.stringify(receipt));
} finally {
  if (viewerClient) viewerClient.close();
  if (piReader) piReader.close();
  if (ctx) {
    try {
      await ctx.cleanup();
    } catch {
      // Ignore secondary cleanup error.
    }
  }
  await ownedCleanup.cleanup();
  if (sentinel.exitCode === null && sentinel.signalCode === null) {
    sentinel.kill("SIGKILL");
    await new Promise<void>((resolvePromise) => sentinel.once("close", () => resolvePromise()));
  }
}
