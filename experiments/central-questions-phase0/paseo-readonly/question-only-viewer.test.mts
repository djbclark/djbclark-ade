import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { EventEmitter } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { request as httpRequest } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PassThrough } from "node:stream";
import { setTimeout as delay } from "node:timers/promises";

import {
  FIXTURE_NOTICE,
  createOwnedFixtureCleanup,
  sha256Hex,
  startQuestionOnlyProjectionServer,
  type PrivateQuestionRecord,
  type PrivateScopeReadResult,
} from "./question-only-projection-server.mts";
import {
  createLoopbackHttpTransport,
  createQuestionOnlyViewerClient,
  formatViewerPanel,
  type TransportRequest,
  type TransportResponse,
  type ViewerTransport,
} from "./question-only-viewer-client.mts";
import { createPiPrivateQuestionReader } from "./pi-private-reader.mts";

const VIEWER_A = {
  principalId: "fixture-viewer-alpha",
  secret: "disposable-alpha-secret-only",
  allowedScopes: ["scope-alpha"],
  role: "question-only-viewer" as const,
};

const VIEWER_B = {
  principalId: "fixture-viewer-beta",
  secret: "disposable-beta-secret-only",
  allowedScopes: ["scope-beta"],
  role: "question-only-viewer" as const,
};

const VIEWER_ALPHA_2 = {
  principalId: "fixture-viewer-alpha-2",
  secret: "disposable-alpha2-secret-only",
  allowedScopes: ["scope-alpha"],
  role: "question-only-viewer" as const,
};

function makeCedarMapleQuestion(overrides: {
  daemonId?: string;
  scopeId?: string;
  producerLaunchId?: string;
  producerGeneration?: number;
  turnId?: string;
  toolCallId?: string;
  rpcDialogId?: string;
} = {}): PrivateQuestionRecord {
  const toolCallId = overrides.toolCallId ?? "call_fixture_tree_1";
  return {
    cardId: `rpiv-question:${toolCallId}`,
    kind: "question",
    category: "clarification",
    revision: 1,
    binding: {
      daemonId: overrides.daemonId ?? "daemon-fixture-1",
      scopeId: overrides.scopeId ?? "scope-alpha",
      producerLaunchId: overrides.producerLaunchId ?? sha256Hex("launch-1", 101),
      producerGeneration: overrides.producerGeneration ?? 1,
      handshakeAttested: true,
      turnId: overrides.turnId ?? "turn-fixture-1",
      toolCallId,
    },
    rpcDialogId: overrides.rpcDialogId ?? "11111111-2222-4333-8444-555555555555",
    questionnaire: {
      questions: [
        {
          question: "Which fictional tree?",
          header: "Tree",
          multiSelect: false,
          allowOther: true,
          options: [
            { label: "Cedar", description: "A fictional cedar" },
            { label: "Maple", description: "A fictional maple" },
          ],
        },
      ],
    },
  };
}

function rawHttp(
  baseUrl: string,
  method: string,
  path: string,
  headers: Record<string, string> = {},
  body?: string,
): Promise<{ status: number; bodyText: string; headers: Record<string, string | string[] | undefined> }> {
  const u = new URL(baseUrl);
  return new Promise((resolve, reject) => {
    const reqHeaders: Record<string, string> = { ...headers };
    if (body !== undefined && reqHeaders["Content-Length"] === undefined) {
      reqHeaders["Content-Length"] = String(Buffer.byteLength(body, "utf8"));
    }
    const req = httpRequest(
      {
        hostname: u.hostname,
        port: Number(u.port),
        method,
        path,
        headers: reqHeaders,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (c: Buffer) => chunks.push(c));
        res.on("end", () =>
          resolve({
            status: res.statusCode ?? 0,
            bodyText: Buffer.concat(chunks).toString("utf8"),
            headers: res.headers,
          }),
        );
      },
    );
    req.on("error", reject);
    if (body !== undefined) req.write(body);
    req.end();
  });
}

test("server and client refuse non-loopback hosts and broad non-viewer roles", async () => {
  await assert.rejects(
    startQuestionOnlyProjectionServer({
      host: "0.0.0.0",
      viewers: [VIEWER_A],
      privateReader: { readScopeSnapshot: () => ({ state: "unknown", reason: "none" }) },
    }),
    /127\.0\.0\.1/,
  );

  await assert.rejects(
    startQuestionOnlyProjectionServer({
      host: "localhost",
      viewers: [VIEWER_A],
      privateReader: { readScopeSnapshot: () => ({ state: "unknown", reason: "none" }) },
    }),
    /127\.0\.0\.1/,
  );

  await assert.rejects(
    startQuestionOnlyProjectionServer({
      viewers: [
        {
          ...VIEWER_A,
          role: "workspace.read" as unknown as "question-only-viewer",
        },
      ],
      privateReader: { readScopeSnapshot: () => ({ state: "unknown", reason: "none" }) },
    }),
    /Invalid disposable viewer account/,
  );

  assert.throws(
    () => createLoopbackHttpTransport({ baseUrl: "http://localhost:9999" }),
    /127\.0\.0\.1/,
  );
  assert.throws(
    () => createLoopbackHttpTransport({ baseUrl: "https://127.0.0.1:9999" }),
    /127\.0\.0\.1/,
  );
  assert.throws(
    () => createLoopbackHttpTransport({ baseUrl: "http://192.0.2.10:9999" }),
    /127\.0\.0\.1/,
  );
});

test("transport auth, wrong scope, old admission, arbitrary read routes, and write attempts fail closed before private reader", async () => {
  let currentNow = 1_733_770_000_000;
  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A, VIEWER_B],
    now: () => currentNow,
    admissionTtlMs: 5_000,
    privateReader: {
      readScopeSnapshot: (scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [makeCedarMapleQuestion({ scopeId })],
      }),
    },
  });

  try {
    const base = server.baseUrl!;

    // 1. Absent credentials on snapshot -> 401, zero private reader calls.
    const rNoAuth = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot");
    assert.equal(rNoAuth.status, 401);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 2. Paseo clientId / broad owner token impersonation fails closed.
    const rClientId = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_A.principalId,
        secret: VIEWER_A.secret,
        scopeId: "scope-alpha",
        clientId: "clid_owner_1",
      }),
    );
    assert.equal(rClientId.status, 400);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 3. Invalid secret / unknown principal -> 401.
    const rWrongSecret = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_A.principalId,
        secret: "wrong-disposable-secret",
        scopeId: "scope-alpha",
      }),
    );
    assert.equal(rWrongSecret.status, 401);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 4. Wrong scope for valid principal -> 403.
    const rWrongScopeSignIn = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_B.principalId,
        secret: VIEWER_B.secret,
        scopeId: "scope-alpha",
      }),
    );
    assert.equal(rWrongScopeSignIn.status, 403);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 5. Oversized sign-in payload (> 4096 bytes) -> 413.
    const rOversized = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_A.principalId,
        secret: "x".repeat(5_000),
        scopeId: "scope-alpha",
      }),
    );
    assert.equal(rOversized.status, 413);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 6. Sign in viewer A cleanly -> still zero private reader calls until snapshot.
    const rSignIn1 = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_A.principalId,
        secret: VIEWER_A.secret,
        scopeId: "scope-alpha",
      }),
    );
    assert.equal(rSignIn1.status, 200);
    const adm1 = JSON.parse(rSignIn1.bodyText);
    assert.equal(adm1.fixtureNotice, FIXTURE_NOTICE);
    assert.equal(adm1.deliveryMode, "snapshot-only");
    assert.equal(adm1.pushVerified, false);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 7. Mismatched scope header with valid admission -> 403, zero private reads.
    const rMismatchScope = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", {
      Authorization: `Bearer ${adm1.token}`,
      "X-Fixture-Admission-Id": adm1.admissionId,
      "X-Fixture-Scope": "scope-beta",
    });
    assert.equal(rMismatchScope.status, 403);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 8. Mismatched admissionId with valid token -> 401, zero private reads.
    const rMismatchSession = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", {
      Authorization: `Bearer ${adm1.token}`,
      "X-Fixture-Admission-Id": "adm_" + "0".repeat(32),
      "X-Fixture-Scope": "scope-alpha",
    });
    assert.equal(rMismatchSession.status, 401);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 9. Arbitrary read routes and write/answer/control attempts fail closed, zero private reads.
    const forbiddenCalls: Array<[string, string]> = [
      ["GET", "/api/health"],
      ["GET", "/api/agents"],
      ["GET", "/api/workspaces"],
      ["GET", "/api/files"],
      ["GET", "/api/timeline"],
      ["GET", "/ws"],
      ["GET", "/fixture/v1/agents"],
      ["GET", "/fixture/v1/viewer/snapshot?scope=scope-alpha"],
      ["POST", "/fixture/v1/viewer/answer"],
      ["POST", "/fixture/v1/viewer/respond"],
      ["POST", "/fixture/v1/viewer/permission"],
      ["POST", "/fixture/v1/viewer/snapshot"],
      ["PUT", "/fixture/v1/viewer/snapshot"],
      ["PATCH", "/fixture/v1/viewer/snapshot"],
      ["DELETE", "/fixture/v1/viewer/snapshot"],
      ["GET", "/fixture/v1/viewer/sign-in"],
    ];
    for (const [method, path] of forbiddenCalls) {
      const r = await rawHttp(base, method, path, {
        Authorization: `Bearer ${adm1.token}`,
        "X-Fixture-Admission-Id": adm1.admissionId,
        "X-Fixture-Scope": "scope-alpha",
      });
      assert.ok(
        r.status === 404 || r.status === 405 || r.status === 403,
        `${method} ${path} expected 403/404/405, got ${r.status}`,
      );
    }
    assert.equal(server.stats().privateReaderCalls, 0);
    assert.equal(server.stats().answersSent, 0);

    // 10. Fresh sign-in supersedes old admission -> old admission fails closed (401), zero private reads.
    const rSignIn2 = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_A.principalId,
        secret: VIEWER_A.secret,
        scopeId: "scope-alpha",
      }),
    );
    assert.equal(rSignIn2.status, 200);
    const adm2 = JSON.parse(rSignIn2.bodyText);
    assert.notEqual(adm2.admissionId, adm1.admissionId);

    const rOldAdm = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", {
      Authorization: `Bearer ${adm1.token}`,
      "X-Fixture-Admission-Id": adm1.admissionId,
      "X-Fixture-Scope": "scope-alpha",
    });
    assert.equal(rOldAdm.status, 401);
    assert.equal(server.stats().privateReaderCalls, 0);

    // 11. Valid current admission reaches private reader once and returns verified Cedar/Maple card.
    const rValid = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", {
      Authorization: `Bearer ${adm2.token}`,
      "X-Fixture-Admission-Id": adm2.admissionId,
      "X-Fixture-Scope": "scope-alpha",
    });
    assert.equal(rValid.status, 200);
    assert.equal(server.stats().privateReaderCalls, 1);
    const snap = JSON.parse(rValid.bodyText);
    assert.equal(snap.state, "verified");
    assert.equal(snap.questions.length, 1);
    assert.equal(snap.questions[0].cardId, "rpiv-question:call_fixture_tree_1");
    assert.notEqual(snap.questions[0].rpcDialogId, snap.questions[0].binding.toolCallId);

    // 12. Expired admission fails closed before private reader.
    currentNow += 6_000;
    const rExpired = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", {
      Authorization: `Bearer ${adm2.token}`,
      "X-Fixture-Admission-Id": adm2.admissionId,
      "X-Fixture-Scope": "scope-alpha",
    });
    assert.equal(rExpired.status, 401);
    assert.equal(server.stats().privateReaderCalls, 1);

    // 13. Revoked principal fails closed on new sign-in.
    server.revokePrincipal(VIEWER_A.principalId);
    const rRevoked = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({
        principalId: VIEWER_A.principalId,
        secret: VIEWER_A.secret,
        scopeId: "scope-alpha",
      }),
    );
    assert.equal(rRevoked.status, 401);
  } finally {
    await server.close();
  }
});

test("reconnect invalidates immediately, preserves same-binding local drafts, and never inherits drafts across launch, turn, daemon, or principal changes", async () => {
  let currentNow = 1_733_770_100_000;
  let state: PrivateScopeReadResult = {
    state: "verified",
    observedAt: currentNow,
    questions: [makeCedarMapleQuestion()],
  };

  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A, VIEWER_ALPHA_2],
    now: () => currentNow,
    privateReader: {
      readScopeSnapshot: () => state,
    },
  });

  const invalidations: number[] = [];
  const viewer = createQuestionOnlyViewerClient({
    baseUrl: server.baseUrl!,
    now: () => currentNow,
    schedule: () => null,
    cancelTimer: () => {},
    onInvalidate: () => invalidations.push(currentNow),
  });

  try {
    // Initially unauthenticated -> unknown (never empty).
    assert.equal(viewer.panel().kind, "unknown");
    assert.equal(viewer.panel().questions, null);

    // Fresh sign-in + complete snapshot -> Cedar/Maple card shown.
    const p1 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p1.kind, "cards");
    assert.equal(p1.questions.length, 1);
    assert.equal(p1.questions[0].card.cardId, "rpiv-question:call_fixture_tree_1");
    assert.equal(p1.questions[0].card.questionnaire.questions[0].options[0].label, "Cedar");
    assert.equal(p1.questions[0].card.questionnaire.questions[0].options[1].label, "Maple");
    const firstAdmissionId = p1.admissionId;

    // Save local draft on card 0.
    assert.equal(viewer.saveDraft(0, "Prefer Cedar for synthetic fixture"), true);
    assert.equal(viewer.readDraft(0), "Prefer Cedar for synthetic fixture");

    // Disconnect immediately hides view and blocks draft reads without touching storage.
    const readsBeforeDisconnect = viewer.status().draftStorageReads;
    viewer.disconnect();
    assert.equal(viewer.panel().kind, "unknown");
    assert.equal(viewer.readDraft(0), null);
    assert.equal(viewer.saveDraft(0, "should fail"), false);
    assert.equal(viewer.status().draftStorageReads, readsBeforeDisconnect);
    assert.ok(invalidations.length >= 1);

    // Reconnect while server reports unknown -> stays unknown, NOT empty!
    state = { state: "unknown", observedAt: currentNow, reason: "pi_handshake_pending" };
    const pUnknown = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(pUnknown.kind, "unknown");
    assert.match(pUnknown.reason, /pi_handshake_pending/);

    // Reconnect with fresh admission & exact same verified binding -> draft preserved!
    currentNow += 200;
    state = {
      state: "verified",
      observedAt: currentNow,
      questions: [makeCedarMapleQuestion()],
    };
    const p2 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p2.kind, "cards");
    assert.notEqual(p2.admissionId, firstAdmissionId);
    assert.equal(viewer.readDraft(0), "Prefer Cedar for synthetic fixture");

    // Different viewer principal on same scope & exact same question -> does NOT inherit draft.
    const pOtherPrincipal = await viewer.connectAndSnapshot({
      principalId: VIEWER_ALPHA_2.principalId,
      secret: VIEWER_ALPHA_2.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(pOtherPrincipal.kind, "cards");
    assert.equal(viewer.readDraft(0), "");

    // Reconnect original viewer A -> still has draft for original binding.
    await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(viewer.readDraft(0), "Prefer Cedar for synthetic fixture");

    // Producer launch/process-generation changes (reopen/replacement) with SAME toolCallId & Cedar/Maple labels!
    currentNow += 200;
    state = {
      state: "verified",
      observedAt: currentNow,
      questions: [
        makeCedarMapleQuestion({
          producerLaunchId: sha256Hex("launch-2", 202),
          producerGeneration: 2,
          rpcDialogId: "66666666-7777-4888-8999-aaaaaaaaaaaa",
        }),
      ],
    };
    const pReopen = await viewer.refresh();
    assert.equal(pReopen.kind, "cards");
    assert.equal(pReopen.questions[0].card.cardId, "rpiv-question:call_fixture_tree_1");
    assert.equal(viewer.readDraft(0), "", "reopened producer launch must never inherit prior draft");

    // Turn changes on same launch with SAME toolCallId -> must NOT inherit draft saved on launch 2 turn 1.
    assert.equal(viewer.saveDraft(0, "Launch 2 turn 1 draft"), true);
    currentNow += 200;
    state = {
      state: "verified",
      observedAt: currentNow,
      questions: [
        makeCedarMapleQuestion({
          producerLaunchId: sha256Hex("launch-2", 202),
          producerGeneration: 2,
          turnId: "turn-fixture-2",
          rpcDialogId: "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
        }),
      ],
    };
    const pNewTurn = await viewer.refresh();
    assert.equal(pNewTurn.kind, "cards");
    assert.equal(viewer.readDraft(0), "", "new native turn must never inherit prior draft");

    // Verified empty is distinct from unknown.
    currentNow += 200;
    state = { state: "verified", observedAt: currentNow, questions: [] };
    const pIdle = await viewer.refresh();
    assert.equal(pIdle.kind, "idle");
    assert.deepEqual(pIdle.questions, []);
  } finally {
    viewer.close();
    await server.close();
  }
});

test("adversarial ordering: delayed/stale in-flight sign-in, stale snapshot, and out-of-order concurrent refreshes cannot repopulate viewer", async () => {
  let currentNow = 1_733_770_200_000;
  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [makeCedarMapleQuestion()],
      }),
    },
  });

  const realTransport = createLoopbackHttpTransport({ baseUrl: server.baseUrl! });
  const gates: Array<{ path: string; release: () => void }> = [];

  const gatedTransport: ViewerTransport = {
    async request(req: TransportRequest): Promise<TransportResponse> {
      const response = await realTransport.request(req);
      await new Promise<void>((resolve) => {
        gates.push({ path: req.path, release: resolve });
      });
      return response;
    },
  };

  const viewer = createQuestionOnlyViewerClient({
    transport: gatedTransport,
    now: () => currentNow,
    schedule: () => null,
    cancelTimer: () => {},
  });

  try {
    // Case A: sign-in in flight, then disconnect() before sign-in resolves -> must stay unknown.
    const stalledSignIn = viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    while (gates.length < 1) await delay(5);
    assert.equal(gates[0].path, "/fixture/v1/viewer/sign-in");
    viewer.disconnect("operator_disconnected");
    gates.shift()!.release();
    const resAfterDisconnect = await stalledSignIn;
    assert.equal(resAfterDisconnect.kind, "unknown");
    assert.equal(viewer.panel().kind, "unknown");

    // Case B: concurrent reconnect race — reconnect #1 stalls at snapshot; reconnect #2 completes first;
    // then reconnect #1's stale snapshot resolves later -> viewer MUST keep reconnect #2's admission.
    const r1 = viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    while (gates.length < 1) await delay(5);
    gates.shift()!.release(); // let r1 sign-in finish
    while (gates.length < 1) await delay(5);
    const r1StaleSnapshotGate = gates.shift()!;
    assert.equal(r1StaleSnapshotGate.path, "/fixture/v1/viewer/snapshot");

    // Start reconnect #2 while r1's snapshot is still in flight.
    const r2 = viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    while (gates.length < 1) await delay(5);
    gates.shift()!.release(); // let r2 sign-in finish
    while (gates.length < 1) await delay(5);
    gates.shift()!.release(); // let r2 snapshot finish
    const p2 = await r2;
    assert.equal(p2.kind, "cards");
    const r2AdmissionId = p2.admissionId;

    // Now release stale r1 snapshot -> MUST be ignored!
    r1StaleSnapshotGate.release();
    await r1;
    const afterStale = viewer.panel();
    assert.equal(afterStale.kind, "cards");
    assert.equal(afterStale.admissionId, r2AdmissionId);

    // Case C: out-of-order concurrent refreshes within the same admission.
    // Refresh 1 gets snapshotSeq=2, Refresh 2 gets snapshotSeq=3; release Refresh 2 FIRST, then Refresh 1.
    const ref1 = viewer.refresh();
    while (gates.length < 1) await delay(5);
    const ref1Gate = gates.shift()!;
    const ref2 = viewer.refresh();
    while (gates.length < 1) await delay(5);
    const ref2Gate = gates.shift()!;

    ref2Gate.release();
    const pRef2 = await ref2;
    assert.equal(pRef2.kind, "cards");
    assert.equal(pRef2.snapshotSeq, 3);

    ref1Gate.release();
    await ref1;
    const pFinal = viewer.panel();
    assert.equal(pFinal.kind, "cards");
    assert.equal(pFinal.snapshotSeq, 3, "older out-of-order snapshotSeq must not overwrite newer snapshot");

    // Case D: close() while a refresh is in flight -> resolving refresh MUST NOT repopulate closed viewer.
    const refWhileClosing = viewer.refresh();
    while (gates.length < 1) await delay(5);
    const closingGate = gates.shift()!;
    viewer.close();
    closingGate.release();
    await refWhileClosing;
    assert.equal(viewer.panel().kind, "unknown");
    assert.equal(viewer.status().closed, true);
  } finally {
    viewer.close();
    await server.close();
  }
});

test("server rejects unattested bindings, colliding rpcDialogId, and mid-read admission revocation", async () => {
  let currentNow = 1_733_770_300_000;
  let releaseSlowRead: (() => void) | null = null;
  let mode: "colliding_dialog" | "unattested" | "slow_valid" = "colliding_dialog";

  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    privateReader: {
      async readScopeSnapshot(_scopeId, t) {
        if (mode === "colliding_dialog") {
          const bad = makeCedarMapleQuestion();
          bad.rpcDialogId = bad.binding.toolCallId; // illegal: raw RPC dialog UUID equals toolCallId
          return { state: "verified", observedAt: t, questions: [bad] };
        }
        if (mode === "unattested") {
          const bad = makeCedarMapleQuestion();
          (bad.binding as { handshakeAttested: unknown }).handshakeAttested = false;
          return { state: "verified", observedAt: t, questions: [bad] };
        }
        await new Promise<void>((resolve) => {
          releaseSlowRead = resolve;
        });
        return { state: "verified", observedAt: t, questions: [makeCedarMapleQuestion()] };
      },
    },
  });

  const viewer = createQuestionOnlyViewerClient({
    baseUrl: server.baseUrl!,
    now: () => currentNow,
    schedule: () => null,
    cancelTimer: () => {},
  });

  try {
    const p1 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p1.kind, "unknown");
    assert.match(p1.reason, /unattested_or_invalid_question_record/);

    mode = "unattested";
    const p2 = await viewer.refresh();
    assert.equal(p2.kind, "unknown");
    assert.match(p2.reason, /unattested_or_invalid_question_record/);

    // Mid-read admission revocation: revoke while privateReader is awaiting -> server returns 401.
    mode = "slow_valid";
    const admissionId = viewer.status().admissionId!;
    const pendingRefresh = viewer.refresh();
    while (!releaseSlowRead) await delay(5);
    assert.equal(server.revokeAdmission(admissionId), true);
    releaseSlowRead();
    const p3 = await pendingRefresh;
    assert.equal(p3.kind, "unknown");
    assert.equal(p3.reason, "unauthorized");
  } finally {
    viewer.close();
    await server.close();
  }
});

test("private Unix socket transport and minimal CLI adapter work cleanly and never leak secrets", async () => {
  const dir = mkdtempSync(join(tmpdir(), "ade-qov-sock-"));
  const socketPath = join(dir, "viewer.sock");
  const server = await startQuestionOnlyProjectionServer({
    socketPath,
    viewers: [VIEWER_A],
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [makeCedarMapleQuestion()],
      }),
    },
  });

  try {
    const viewer = createQuestionOnlyViewerClient({ socketPath });
    const panel = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(panel.kind, "cards");
    const rendered = formatViewerPanel(panel);
    assert.match(rendered, /DISPOSABLE FIXTURE \(not native Paseo auth\)/);
    assert.match(rendered, /rpiv-question:call_fixture_tree_1/);
    assert.match(rendered, /Cedar/);
    assert.match(rendered, /Maple/);
    assert.match(rendered, /11111111-2222-4333-8444-555555555555/);
    assert.ok(!rendered.includes(VIEWER_A.secret));
    await viewer.signOutAndDisconnect();
    viewer.close();

    // Also run the minimal CLI adapter in --once mode over the private Unix socket.
    const cliOut = await new Promise<{ code: number | null; stdout: string; stderr: string }>((resolve, reject) => {
      const child = spawn(
        process.execPath,
        [join(import.meta.dirname, "question-only-viewer-cli.mts"), "--socket", socketPath, "--once"],
        {
          env: {
            PATH: process.env.PATH,
            ADE_QOV_PRINCIPAL: VIEWER_A.principalId,
            ADE_QOV_SECRET: VIEWER_A.secret,
            ADE_QOV_SCOPE: "scope-alpha",
          },
          stdio: ["ignore", "pipe", "pipe"],
        },
      );
      let stdout = "";
      let stderr = "";
      child.stdout.on("data", (d) => (stdout += d));
      child.stderr.on("data", (d) => (stderr += d));
      child.on("error", reject);
      child.on("close", (code) => resolve({ code, stdout, stderr }));
    });
    assert.equal(cliOut.code, 0, cliOut.stderr);
    assert.match(cliOut.stdout, /rpiv-question:call_fixture_tree_1/);
    assert.match(cliOut.stdout, /snapshot-only/);
    assert.match(cliOut.stdout, /pushVerified=false/);
    assert.ok(!cliOut.stdout.includes(VIEWER_A.secret));
    assert.ok(!cliOut.stderr.includes(VIEWER_A.secret));
  } finally {
    await server.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("pi private reader requires actual launch handshake, distinct rpcDialogId, and witness before verifying", async () => {
  const pendingMap = new Map<string, Record<string, unknown>>();
  let listener: ((entry: Record<string, unknown>) => void) | null = null;
  const fakeManager = {
    getAgent: (id: string) =>
      id === "agent-pi-1"
        ? {
            id: "agent-pi-1",
            workspaceId: "ws-1",
            provider: "pi",
            pendingPermissions: pendingMap,
          }
        : undefined,
    subscribe: (fn: (entry: Record<string, unknown>) => void) => {
      listener = fn;
      return () => {
        listener = null;
      };
    },
  };

  const reader = createPiPrivateQuestionReader({
    daemonId: "daemon-1",
    scopeId: "scope-pi",
    workspaceId: "ws-1",
    agentId: "agent-pi-1",
    agentManager: fakeManager,
  });

  // Fake child process streams (unit check of reader gating; real Pi runs in e2e).
  const fakeChild = Object.assign(new EventEmitter(), {
    pid: 4242,
    stdout: new PassThrough(),
    stderr: new PassThrough(),
    exitCode: null,
    signalCode: null,
  });
  reader.observeSpawnedPiChild(fakeChild as unknown as ReturnType<typeof spawn>);

  // Before get_state handshake -> unknown.
  assert.equal(reader.readScopeSnapshot("scope-pi", Date.now()).state, "unknown");

  // Emit real get_state handshake response on stdout.
  fakeChild.stdout.write(JSON.stringify({ type: "response", command: "get_state", success: true }) + "\n");
  await delay(10);

  // Emit permission_requested on agentManager.
  const reqObj = {
    id: "rpiv-question:call_fixture_tree_1",
    provider: "pi",
    kind: "question",
    input: makeCedarMapleQuestion().questionnaire,
  };
  pendingMap.set(reqObj.id, reqObj);
  listener!({
    type: "agent_stream",
    agentId: "agent-pi-1",
    event: { type: "permission_requested", provider: "pi", request: reqObj, turnId: "turn-real-1" },
  });

  // Still missing RPIV witness and RPC dialog UUID -> unknown.
  assert.equal(reader.readScopeSnapshot("scope-pi", Date.now()).state, "unknown");

  // Emit RPIV_FIXTURE stderr witness + distinct extension_ui_request select UUID.
  fakeChild.stderr.write('RPIV_FIXTURE {"toolCallId":"call_fixture_tree_1"}\n');
  fakeChild.stdout.write(
    JSON.stringify({
      type: "extension_ui_request",
      method: "select",
      id: "99999999-aaaa-4bbb-8ccc-dddddddddddd",
      title: "[Tree] Which fictional tree?",
    }) + "\n",
  );
  await delay(10);

  const verified = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(verified.state, "verified");
  if (verified.state === "verified") {
    assert.equal(verified.questions.length, 1);
    assert.equal(verified.questions[0].cardId, "rpiv-question:call_fixture_tree_1");
    assert.equal(verified.questions[0].rpcDialogId, "99999999-aaaa-4bbb-8ccc-dddddddddddd");
    assert.equal(verified.questions[0].binding.turnId, "turn-real-1");
    assert.equal(verified.questions[0].binding.producerGeneration, 1);
  }

  // Once child exits -> immediately unknown.
  fakeChild.emit("close", 0, null);
  assert.equal(reader.readScopeSnapshot("scope-pi", Date.now()).state, "unknown");
  reader.close();
});

test("owned-fixture cleanup terminates owned children and listeners while preserving an unrelated sentinel process", async () => {
  const cleanup = createOwnedFixtureCleanup();
  const sentinel = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], {
    stdio: "ignore",
  });
  const ownedChild = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], {
    stdio: "ignore",
  });

  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    privateReader: { readScopeSnapshot: () => ({ state: "unknown", reason: "cleanup_test" }) },
  });
  const ownedPort = server.port!;
  cleanup.trackChild(ownedChild, "owned-fixture-child");
  cleanup.trackListener({
    close: () => server.close(),
    host: "127.0.0.1",
    port: ownedPort,
    label: "owned-viewer-server",
  });

  try {
    assert.ok(typeof sentinel.pid === "number" && sentinel.pid > 0);
    assert.ok(typeof ownedChild.pid === "number" && ownedChild.pid > 0);

    const summary = await cleanup.cleanup();
    assert.equal(summary.childrenTerminated, 1);
    assert.equal(summary.listenersClosed, 1);
    assert.deepEqual(summary.portsVerifiedClosed, [ownedPort]);
    assert.ok(ownedChild.exitCode !== null || ownedChild.signalCode !== null);

    // Unrelated sentinel MUST still be alive!
    assert.equal(sentinel.exitCode, null);
    assert.equal(sentinel.signalCode, null);
    assert.doesNotThrow(() => process.kill(sentinel.pid!, 0));
  } finally {
    if (sentinel.exitCode === null && sentinel.signalCode === null) {
      sentinel.kill("SIGKILL");
      await new Promise<void>((resolve) => sentinel.once("close", () => resolve()));
    }
  }
});

test("lease TTL expiry clears view and denies draft access without hitting storage", async () => {
  let currentNow = 1_733_770_400_000;
  let scheduledExpiry: (() => void) | null = null;
  let invalidations = 0;

  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    admissionTtlMs: 10_000,
    snapshotTtlMs: 2_000,
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [makeCedarMapleQuestion()],
      }),
    },
  });

  const viewer = createQuestionOnlyViewerClient({
    baseUrl: server.baseUrl!,
    now: () => currentNow,
    schedule: (fn) => {
      scheduledExpiry = fn;
      return fn;
    },
    cancelTimer: (timer) => {
      if (scheduledExpiry === timer) scheduledExpiry = null;
    },
    onInvalidate: () => {
      invalidations++;
    },
  });

  try {
    const p1 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p1.kind, "cards");
    assert.equal(viewer.saveDraft(0, "bounded lease draft"), true);
    assert.ok(scheduledExpiry !== null);

    // Capture storage read count before advancing past snapshot TTL and firing timer.
    const readsBefore = viewer.status().draftStorageReads;
    currentNow += 2_500;
    scheduledExpiry!();
    assert.ok(invalidations >= 1);
    assert.equal(viewer.panel().kind, "unknown");
    assert.equal(viewer.readDraft(0), null);
    assert.equal(viewer.saveDraft(0, "after expiry"), false);
    assert.equal(viewer.status().draftStorageReads, readsBefore);
  } finally {
    viewer.close();
    await server.close();
  }
});

test("viewer client rejects tampered bindingDigest, wrong deliveryMode, or pushVerified=true", async () => {
  const currentNow = 1_733_770_500_000;
  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [makeCedarMapleQuestion()],
      }),
    },
  });
  const realTransport = createLoopbackHttpTransport({ baseUrl: server.baseUrl! });
  let tamperMode: "digest" | "push" | "scope" = "digest";

  const tamperingTransport: ViewerTransport = {
    async request(req: TransportRequest): Promise<TransportResponse> {
      const res = await realTransport.request(req);
      if (req.path !== "/fixture/v1/viewer/snapshot" || res.status !== 200) return res;
      const body = JSON.parse(res.bodyText);
      if (tamperMode === "digest") {
        body.questions[0].binding.bindingDigest = "f".repeat(64);
      } else if (tamperMode === "push") {
        body.pushVerified = true;
      } else if (tamperMode === "scope") {
        body.scopeId = "scope-beta";
      }
      return { status: 200, bodyText: JSON.stringify(body) };
    },
  };

  const viewer = createQuestionOnlyViewerClient({
    transport: tamperingTransport,
    now: () => currentNow,
    schedule: () => null,
    cancelTimer: () => {},
  });

  try {
    const pDigest = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(pDigest.kind, "unknown");
    assert.equal(pDigest.reason, "invalid_projected_card");

    tamperMode = "push";
    const pPush = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(pPush.kind, "unknown");
    assert.equal(pPush.reason, "snapshot_envelope_mismatch");

    tamperMode = "scope";
    const pScope = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(pScope.kind, "unknown");
    assert.equal(pScope.reason, "snapshot_envelope_mismatch");
  } finally {
    viewer.close();
    await server.close();
  }
});

test("interactive CLI preserves local draft across disconnect and fresh reconnect", async () => {
  const dir = mkdtempSync(join(tmpdir(), "ade-qov-cli-"));
  const socketPath = join(dir, "viewer.sock");
  const server = await startQuestionOnlyProjectionServer({
    socketPath,
    viewers: [VIEWER_A],
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [makeCedarMapleQuestion()],
      }),
    },
  });

  try {
    const cliOut = await new Promise<{ code: number | null; stdout: string; stderr: string }>((resolve, reject) => {
      const child = spawn(
        process.execPath,
        [join(import.meta.dirname, "question-only-viewer-cli.mts"), "--socket", socketPath],
        {
          env: {
            PATH: process.env.PATH,
            ADE_QOV_PRINCIPAL: VIEWER_A.principalId,
            ADE_QOV_SECRET: VIEWER_A.secret,
            ADE_QOV_SCOPE: "scope-alpha",
          },
          stdio: ["pipe", "pipe", "pipe"],
        },
      );
      let stdout = "";
      let stderr = "";
      child.stdout.on("data", (d) => (stdout += d));
      child.stderr.on("data", (d) => (stderr += d));
      child.on("error", reject);
      child.on("close", (code) => resolve({ code, stdout, stderr }));

      // Wait briefly for initial sign-in/render, then save draft, disconnect, fresh reconnect, quit.
      setTimeout(() => child.stdin.write("d CLI synthetic note\n"), 200);
      setTimeout(() => child.stdin.write("x\n"), 400);
      setTimeout(() => child.stdin.write("c\n"), 600);
      setTimeout(() => child.stdin.write("q\n"), 900);
    });
    assert.equal(cliOut.code, 0, cliOut.stderr);
    assert.match(cliOut.stdout, /Questions: UNKNOWN \(signed_out\)/);
    assert.match(cliOut.stdout, /Local draft \(this process only\): "CLI synthetic note"/);
    assert.ok(!cliOut.stdout.includes(VIEWER_A.secret));
    assert.equal(server.stats().answersSent, 0);
  } finally {
    await server.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("Finding 1: verified-empty (idle) snapshots enforce snapshot TTL and remaining admission expiry on both timer and clock", async () => {
  let currentNow = 1_733_770_600_000;
  let scheduledFn: (() => void) | null = null;
  let scheduledDelay: number | null = null;
  let invalidations = 0;

  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    admissionTtlMs: 10_000,
    snapshotTtlMs: 1_500,
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: [],
      }),
    },
  });

  const viewer = createQuestionOnlyViewerClient({
    baseUrl: server.baseUrl!,
    now: () => currentNow,
    schedule: (fn, delayMs) => {
      scheduledFn = fn;
      scheduledDelay = delayMs;
      return fn;
    },
    cancelTimer: (timer) => {
      if (scheduledFn === timer) scheduledFn = null;
    },
    onInvalidate: () => {
      invalidations += 1;
    },
  });

  try {
    // 1. Timer-driven expiry on empty (idle) snapshot with snapshotTtlMs=1500 (< 5000ms).
    const p1 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p1.kind, "idle");
    assert.ok(scheduledFn !== null);
    assert.ok(scheduledDelay !== null && scheduledDelay <= 1_500, `expected delay <= 1500, got ${scheduledDelay}`);

    currentNow += 1_500;
    scheduledFn!();
    assert.ok(invalidations >= 1);
    assert.equal(viewer.panel().kind, "unknown");

    // 2. Clock-read-driven expiry on empty (idle) snapshot without firing timer.
    const p2 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p2.kind, "idle");
    currentNow += 1_600;
    assert.equal(viewer.panel().kind, "unknown", "empty snapshot must not outlive snapshotTtlMs on clock read");

    // 3. Remaining admission TTL shorter than 5000ms clamps timer and expires at session.expiresAt.
    const serverShortAdm = await startQuestionOnlyProjectionServer({
      viewers: [VIEWER_A],
      now: () => currentNow,
      admissionTtlMs: 2_000,
      snapshotTtlMs: 4_000,
      privateReader: {
        readScopeSnapshot: (_scopeId, t) => ({
          state: "verified",
          observedAt: t,
          questions: [],
        }),
      },
    });
    const viewer2 = createQuestionOnlyViewerClient({
      baseUrl: serverShortAdm.baseUrl!,
      now: () => currentNow,
      schedule: (fn, delayMs) => {
        scheduledFn = fn;
        scheduledDelay = delayMs;
        return fn;
      },
      cancelTimer: (timer) => {
        if (scheduledFn === timer) scheduledFn = null;
      },
      onInvalidate: () => {
        invalidations += 1;
      },
    });
    try {
      const p3 = await viewer2.connectAndSnapshot({
        principalId: VIEWER_A.principalId,
        secret: VIEWER_A.secret,
        scopeId: "scope-alpha",
      });
      assert.equal(p3.kind, "idle");
      assert.ok(scheduledDelay !== null && scheduledDelay <= 2_000, `expected delay <= 2000, got ${scheduledDelay}`);
      currentNow += 2_000;
      assert.equal(viewer2.panel().kind, "unknown");
      assert.equal(serverShortAdm.stats().activeAdmissions, 0, "expired admission must not count as active");
    } finally {
      viewer2.close();
      await serverShortAdm.close();
    }
  } finally {
    viewer.close();
    await server.close();
  }
});

test("Finding 2: async read timeout/abort, concurrency cap, pre-await readSeq order fence, no TTL extension or future observedAt coercion", async () => {
  let currentNow = 1_733_770_700_000;
  let mode: "hang" | "out_of_order" | "slow_expire" | "future_obs" | "stale_obs" | "clock_rollback" = "hang";
  let abortedCount = 0;
  const resolvers: Array<() => void> = [];

  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    admissionTtlMs: 20_000,
    snapshotTtlMs: 2_000,
    readTimeoutMs: 80,
    maxConcurrentReadsPerAdmission: 2,
    privateReader: {
      async readScopeSnapshot(_scopeId, t, signal) {
        signal?.addEventListener("abort", () => {
          abortedCount += 1;
        });
        if (mode === "hang") {
          await new Promise<void>((resolve) => {
            signal?.addEventListener("abort", () => resolve(), { once: true });
          });
          return { state: "unknown", observedAt: t, reason: "aborted" };
        }
        if (mode === "out_of_order") {
          const idx = resolvers.length;
          await new Promise<void>((resolve) => resolvers.push(resolve));
          return {
            state: "verified",
            observedAt: t,
            questions: [
              makeCedarMapleQuestion({
                turnId: idx === 0 ? "turn-older-1" : "turn-newer-2",
                rpcDialogId:
                  idx === 0
                    ? "11111111-1111-4111-8111-111111111111"
                    : "22222222-2222-4222-8222-222222222222",
              }),
            ],
          };
        }
        if (mode === "slow_expire") {
          // Simulate clock advancing past readStartTime + snapshotTtlMs during async read.
          currentNow += 2_500;
          return { state: "verified", observedAt: t, questions: [makeCedarMapleQuestion()] };
        }
        if (mode === "future_obs") {
          return { state: "verified", observedAt: t + 500, questions: [makeCedarMapleQuestion()] };
        }
        if (mode === "stale_obs") {
          return { state: "verified", observedAt: t - 3_000, questions: [makeCedarMapleQuestion()] };
        }
        // clock_rollback
        currentNow -= 10;
        return { state: "verified", observedAt: t, questions: [makeCedarMapleQuestion()] };
      },
    },
  });

  try {
    const base = server.baseUrl!;
    const signIn = await rawHttp(
      base,
      "POST",
      "/fixture/v1/viewer/sign-in",
      { "Content-Type": "application/json" },
      JSON.stringify({ principalId: VIEWER_A.principalId, secret: VIEWER_A.secret, scopeId: "scope-alpha" }),
    );
    assert.equal(signIn.status, 200);
    const adm = JSON.parse(signIn.bodyText);
    const headers = {
      Authorization: `Bearer ${adm.token}`,
      "X-Fixture-Admission-Id": adm.admissionId,
      "X-Fixture-Scope": "scope-alpha",
    };

    // 1. Hung async read times out promptly (504) and triggers AbortSignal.
    const rTimeout = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    assert.equal(rTimeout.status, 504);
    assert.ok(abortedCount >= 1);

    // 2. Out-of-order async server reads + concurrency cap (3rd concurrent returns 429).
    mode = "out_of_order";
    const req1 = rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    while (resolvers.length < 1) await delay(5);
    const req2 = rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    while (resolvers.length < 2) await delay(5);
    // 3rd concurrent request exceeds maxConcurrentReadsPerAdmission=2 -> 429 without calling privateReader.
    const callsBeforeCap = server.stats().privateReaderCalls;
    const req3 = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    assert.equal(req3.status, 429);
    assert.equal(server.stats().privateReaderCalls, callsBeforeCap);

    // Release newer read #2 FIRST, then older read #1.
    resolvers[1]();
    const res2 = await req2;
    assert.equal(res2.status, 200);
    const snap2 = JSON.parse(res2.bodyText);
    assert.equal(snap2.state, "verified");
    assert.equal(snap2.questions[0].binding.turnId, "turn-newer-2");

    resolvers[0]();
    const res1 = await req1;
    assert.equal(res1.status, 409, "older read completing after newer readSeq must fail closed with 409");

    // 3. Slow read that exceeds snapshotTtlMs during await -> unknown (no post-read TTL extension).
    mode = "slow_expire";
    const resSlow = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    assert.equal(resSlow.status, 200);
    const snapSlow = JSON.parse(resSlow.bodyText);
    assert.equal(snapSlow.state, "unknown");
    assert.equal(snapSlow.reason, "snapshot_expired_during_read");

    // 4. Future observedAt -> unknown (never silently coerced to postReadTime).
    mode = "future_obs";
    const resFuture = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    assert.equal(resFuture.status, 200);
    const snapFuture = JSON.parse(resFuture.bodyText);
    assert.equal(snapFuture.state, "unknown");
    assert.equal(snapFuture.reason, "invalid_observed_at");

    // 5. Already-stale observedAt -> unknown (snapshot_expired_during_read).
    mode = "stale_obs";
    const resStale = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    assert.equal(resStale.status, 200);
    const snapStale = JSON.parse(resStale.bodyText);
    assert.equal(snapStale.state, "unknown");
    assert.equal(snapStale.reason, "snapshot_expired_during_read");

    // 6. Clock rollback during async read -> 503 clock_unavailable.
    mode = "clock_rollback";
    const resRollback = await rawHttp(base, "GET", "/fixture/v1/viewer/snapshot", headers);
    assert.equal(resRollback.status, 503);
  } finally {
    await server.close();
  }
});

test("Finding 3: pi-private-reader requires positive title match, retires per-turn witnesses, enforces workspaceId, single-agent binding, chunked stderr, and exact inventory identity", async () => {
  const pendingMap = new Map<string, Record<string, unknown>>();
  let providerInventory: unknown[] | null = null;
  let workspaceId: string | undefined = "ws-1";
  let agentSession: { id: string; getPendingPermissions?: () => unknown[] } = {
    id: "sess-1",
    getPendingPermissions: () => providerInventory ?? [...pendingMap.values()],
  };
  let listener: ((entry: Record<string, unknown>) => void) | null = null;

  const fakeManager = {
    getAgent: (id: string) =>
      id === "agent-pi-1" || id === "agent-pi-2"
        ? {
            id,
            workspaceId,
            provider: "pi",
            session: agentSession,
            pendingPermissions: pendingMap,
          }
        : undefined,
    subscribe: (fn: (entry: Record<string, unknown>) => void) => {
      listener = fn;
      return () => {
        listener = null;
      };
    },
  };

  const reader = createPiPrivateQuestionReader({
    daemonId: "daemon-1",
    scopeId: "scope-pi",
    workspaceId: "ws-1",
    agentId: "agent-pi-1",
    agentManager: fakeManager,
  });

  const makeFakeChild = (pid: number) =>
    Object.assign(new EventEmitter(), {
      pid,
      stdout: new PassThrough(),
      stderr: new PassThrough(),
      exitCode: null,
      signalCode: null,
    });

  const child1 = makeFakeChild(5101);
  reader.observeSpawnedPiChild(child1 as unknown as ReturnType<typeof spawn>, "agent-pi-1");
  child1.stdout.write(JSON.stringify({ type: "response", command: "get_state", success: true }) + "\n");
  await delay(15);

  const req1 = {
    id: "rpiv-question:call_fixture_tree_1",
    provider: "pi",
    kind: "question",
    input: makeCedarMapleQuestion().questionnaire,
  };
  pendingMap.set(req1.id, req1);
  listener!({
    type: "agent_stream",
    agentId: "agent-pi-1",
    event: { type: "permission_requested", provider: "pi", request: req1, turnId: "turn-1" },
  });

  // Chunk-split stderr witness across two writes (tests line buffering).
  child1.stderr.write('RPIV_FIXTURE {"toolCall');
  await delay(10);
  child1.stderr.write('Id":"call_fixture_tree_1"}\n');
  await delay(15);

  // Unmatched/wrong-title select dialog MUST NOT correlate (no untitled fallback!).
  child1.stdout.write(
    JSON.stringify({
      type: "extension_ui_request",
      method: "select",
      id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      title: "[Other] Unrelated dialog title",
    }) + "\n",
  );
  await delay(15);
  const wrongTitle = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(wrongTitle.state, "unknown");
  if (wrongTitle.state === "unknown") assert.equal(wrongTitle.reason, "rpc_dialog_uuid_not_observed");

  // Positively matched dialog correlates cleanly.
  child1.stdout.write(
    JSON.stringify({
      type: "extension_ui_request",
      method: "select",
      id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      title: "[Tree] Which fictional tree?",
    }) + "\n",
  );
  await delay(15);
  const turn1Snap = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(turn1Snap.state, "verified");
  if (turn1Snap.state === "verified") {
    assert.equal(turn1Snap.questions[0].rpcDialogId, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb");
  }

  // Exact inventory identity mismatch (same length 1, cloned object) -> unknown!
  providerInventory = [{ ...req1 }];
  const invMismatch = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(invMismatch.state, "unknown");
  if (invMismatch.state === "unknown") assert.equal(invMismatch.reason, "provider_inventory_disagreement");
  providerInventory = null;

  // Missing/undefined workspaceId fails closed (not skipped).
  workspaceId = undefined;
  const noWs = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(noWs.state, "unknown");
  if (noWs.state === "unknown") assert.equal(noWs.reason, "workspace_mismatch");
  workspaceId = "ws-1";

  // Foreign-agent child does not hijack agent-pi-1's active launch.
  const foreignChild = makeFakeChild(5999);
  reader.observeSpawnedPiChild(foreignChild as unknown as ReturnType<typeof spawn>, "agent-foreign");
  foreignChild.stdout.write(JSON.stringify({ type: "response", command: "get_state", success: true }) + "\n");
  await delay(10);
  assert.equal(reader.activeLaunch()?.pid, 5101);

  // Retire Turn 1 on the SAME Pi child -> then start Turn 2 reusing call_fixture_tree_1.
  // Turn 1's stderr witness and dialog UUID MUST be retired and NOT reused by Turn 2!
  pendingMap.delete(req1.id);
  listener!({
    type: "agent_stream",
    agentId: "agent-pi-1",
    event: { type: "permission_resolved", provider: "pi", requestId: req1.id },
  });

  const req2 = {
    id: "rpiv-question:call_fixture_tree_1",
    provider: "pi",
    kind: "question",
    input: makeCedarMapleQuestion().questionnaire,
  };
  pendingMap.set(req2.id, req2);
  listener!({
    type: "agent_stream",
    agentId: "agent-pi-1",
    event: { type: "permission_requested", provider: "pi", request: req2, turnId: "turn-2" },
  });

  // Without fresh Turn 2 witness/dialog -> MUST stay unknown!
  const turn2BeforeWitness = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(turn2BeforeWitness.state, "unknown");
  if (turn2BeforeWitness.state === "unknown") {
    assert.equal(turn2BeforeWitness.reason, "rpiv_tool_call_not_witnessed");
  }

  // Fresh Turn 2 witness alone (still missing fresh dialog) -> MUST stay unknown!
  child1.stderr.write('RPIV_FIXTURE {"toolCallId":"call_fixture_tree_1"}\n');
  await delay(15);
  const turn2BeforeDialog = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(turn2BeforeDialog.state, "unknown");
  if (turn2BeforeDialog.state === "unknown") {
    assert.equal(turn2BeforeDialog.reason, "rpc_dialog_uuid_not_observed");
  }

  // Fresh Turn 2 dialog arrives -> verifies with Turn 2's NEW dialog UUID!
  child1.stdout.write(
    JSON.stringify({
      type: "extension_ui_request",
      method: "select",
      id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
      title: "[Tree] Which fictional tree?",
    }) + "\n",
  );
  await delay(15);
  const turn2Snap = reader.readScopeSnapshot("scope-pi", Date.now());
  assert.equal(turn2Snap.state, "verified");
  if (turn2Snap.state === "verified") {
    assert.equal(turn2Snap.questions[0].binding.turnId, "turn-2");
    assert.equal(turn2Snap.questions[0].rpcDialogId, "cccccccc-cccc-4ccc-8ccc-cccccccccccc");
  }

  // Rebinding to agent-pi-2 retires agent-pi-1's launch so agent-pi-2 cannot inherit it.
  reader.bindAgent("agent-pi-2");
  assert.equal(reader.activeLaunch(), null);
  reader.close();
});

test("Finding 4: aligned MAX_QUESTIONS=8 cap accepts 8 questions and fails closed to unknown at 9", async () => {
  const currentNow = 1_733_770_800_000;
  const makeNQuestions = (n: number): PrivateQuestionRecord[] =>
    Array.from({ length: n }, (_, i) =>
      makeCedarMapleQuestion({
        toolCallId: `call_fixture_tree_${i + 1}`,
        rpcDialogId: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
      }),
    );

  let count = 8;
  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    privateReader: {
      readScopeSnapshot: (_scopeId, t) => ({
        state: "verified",
        observedAt: t,
        questions: makeNQuestions(count),
      }),
    },
  });

  const viewer = createQuestionOnlyViewerClient({
    baseUrl: server.baseUrl!,
    now: () => currentNow,
    schedule: () => null,
    cancelTimer: () => {},
  });

  try {
    const p8 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p8.kind, "cards");
    assert.equal(p8.questions.length, 8);

    count = 9;
    const p9 = await viewer.refresh();
    assert.equal(p9.kind, "unknown");
    assert.match(p9.reason, /question_inventory_out_of_bounds/);
  } finally {
    viewer.close();
    await server.close();
  }
});

test("low hardening: strict envelope keys, routine refresh suppresses false onInvalidate, and CLI --once exits 1 on unknown", async () => {
  const currentNow = 1_733_770_900_000;
  let stateMode: "valid" | "unknown" = "valid";
  const server = await startQuestionOnlyProjectionServer({
    viewers: [VIEWER_A],
    now: () => currentNow,
    privateReader: {
      readScopeSnapshot: (_scopeId, t) =>
        stateMode === "valid"
          ? { state: "verified", observedAt: t, questions: [makeCedarMapleQuestion()] }
          : { state: "unknown", observedAt: t, reason: "not_ready" },
    },
  });

  let invalidations = 0;
  const viewer = createQuestionOnlyViewerClient({
    baseUrl: server.baseUrl!,
    now: () => currentNow,
    schedule: () => null,
    cancelTimer: () => {},
    onInvalidate: () => {
      invalidations += 1;
    },
  });

  try {
    const p1 = await viewer.connectAndSnapshot({
      principalId: VIEWER_A.principalId,
      secret: VIEWER_A.secret,
      scopeId: "scope-alpha",
    });
    assert.equal(p1.kind, "cards");
    const invAfterConnect = invalidations;
    const p2 = await viewer.refresh();
    assert.equal(p2.kind, "cards");
    assert.equal(invalidations, invAfterConnect, "routine refresh must not fire spurious onInvalidate");

    // Corrupt snapshot envelope with extra unknown key must fail closed without advancing seq.
    const realTransport = createLoopbackHttpTransport({ baseUrl: server.baseUrl! });
    const extraKeyViewer = createQuestionOnlyViewerClient({
      now: () => currentNow,
      schedule: () => null,
      cancelTimer: () => {},
      transport: {
        async request(req) {
          const res = await realTransport.request(req);
          if (req.path === "/fixture/v1/viewer/snapshot" && res.status === 200) {
            const obj = JSON.parse(res.bodyText);
            obj.unexpectedExtraField = true;
            return { status: 200, bodyText: JSON.stringify(obj) };
          }
          return res;
        },
      },
    });
    try {
      const bad = await extraKeyViewer.connectAndSnapshot({
        principalId: VIEWER_A.principalId,
        secret: VIEWER_A.secret,
        scopeId: "scope-alpha",
      });
      assert.equal(bad.kind, "unknown");
      assert.equal(bad.reason, "snapshot_envelope_mismatch");
    } finally {
      extraKeyViewer.close();
    }

    // CLI --once exits 1 when server returns unknown.
    stateMode = "unknown";
    const cliUnknown = await new Promise<{ code: number | null; stdout: string }>((resolve, reject) => {
      const child = spawn(
        process.execPath,
        [join(import.meta.dirname, "question-only-viewer-cli.mts"), "--url", server.baseUrl!, "--once"],
        {
          env: {
            PATH: process.env.PATH,
            ADE_QOV_PRINCIPAL: VIEWER_A.principalId,
            ADE_QOV_SECRET: VIEWER_A.secret,
            ADE_QOV_SCOPE: "scope-alpha",
          },
          stdio: ["ignore", "pipe", "pipe"],
        },
      );
      let stdout = "";
      child.stdout.on("data", (d) => (stdout += d));
      child.on("error", reject);
      child.on("close", (code) => resolve({ code, stdout }));
    });
    assert.equal(cliUnknown.code, 1);
    assert.match(cliUnknown.stdout, /Questions: UNKNOWN/);
  } finally {
    viewer.close();
    await server.close();
  }
});
