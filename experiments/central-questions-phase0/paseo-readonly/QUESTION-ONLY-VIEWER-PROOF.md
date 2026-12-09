# Disposable Question-Only Viewer Proof (Issue #1271)

**Status:** Disposable experimental projection fixture (NOT native Paseo daemon auth, NOT installed Paseo support, NOT live push).

**Executive summary.** This slice adds a disposable, independently authenticated, question-only projection boundary around the private daemon reader of a disposable Fork 12 daemon (`b26c8fc52c70bef5175a74c061a1cd1be5d6c897`). An independent viewer client signs in with disposable fixture credentials only, has zero Paseo SDK/daemon/owner imports or answer routes, invalidates immediately on disconnect, requires fresh sign-in plus a complete current snapshot before display, preserves local drafts only on the exact same verified binding, and never inherits drafts when the Pi producer relaunches or starts a new turn even if the fictional `toolCallId` and Cedar/Maple questionnaire repeat.

## Boundary and non-claims

- **Not native Paseo auth.** As verified in Fork 12 `a36f15fb682c2fe944ebbe018e5b1b17544e188f` (`docs/permissions.md` and `public-docs/sdk/reference.md`), native Paseo permissions expose broad `workspace.read` (projects, workspaces, agents, timelines, files, diffs, terminal output), and `clientId` is a preference/log/subscription identifier rather than an independent question-only grant. This fixture wraps a private daemon reader behind a separate loopback-only / private-Unix-socket projection boundary and labels every response `DISPOSABLE_QUESTION_ONLY_PROJECTION_FIXTURE_NOT_NATIVE_PASEO_AUTH`.
- **Snapshot-only delivery (`pushVerified: false`) and bounded leases.** No live push subscription is claimed or relied upon. Reconnect always clears the prior view to `unknown`, requires fresh sign-in (`POST /fixture/v1/viewer/sign-in`), and requires a complete current snapshot (`GET /fixture/v1/viewer/snapshot`) before rendering any card or empty-queue state. Verified-empty (`idle`) snapshots enforce server `expiresAt` and remaining admission TTL via both real timers and monotonic clock reads; record counts are capped at `MAX_QUESTIONS = 8` on server, client, and Pi reader (matching `scratch-console-lease.cjs`'s `MAX_ROWS = 8`). Async private reads are cancellable via `AbortSignal`, bounded by timeout and per-admission/global concurrency limits, fenced by pre-await monotonic `readSeq` (preventing out-of-order `snapshotSeq` inversion), and never extend TTL or coerce future/invalid `observedAt`.
- **Zero answer/approval/control surface.** The viewer server fails closed (`401`/`403`/`404`/`405`) before calling the private reader on absent/invalid credentials, broad non-viewer roles, Paseo `clientId` injection, wrong principal/scope, mismatched or superseded/revoked/expired admissions, arbitrary read routes (`/api/*`, `/ws`, `/fixture/v1/agents`, query variants), and all write/answer/control attempts. `answersSent` stays `0`.
- **Binding and questionnaire preservation.** Each RPIV grouped-question card uses `cardId = "rpiv-question:<toolCallId>"` and retains the observed Pi RPC `extension_ui_request` (`select`) UUID separately (`rpcDialogId`, positively title-matched with no untitled fallback and verified distinct from `toolCallId` and `cardId`). Per-turn stderr `RPIV_FIXTURE` witnesses (line-buffered) and select dialogs are retired on `permission_resolved`/exit/rebind so a reused Pi child cannot carry Turn 1 witnesses into Turn 2. `workspaceId` is enforced fail-closed, provider pending inventory is checked by exact ID and object identity, and launches are bound to a single enrolled agent. The binding commits `daemonId`, `scopeId`, attested `producerLaunchId` (actual spawned Pi child PID + launch generation + verified `get_state` RPC handshake + per-launch nonce), `producerGeneration`, native daemon `turnId`, `toolCallId`, and canonical questionnaire digest. One-question cards preserve the native Cedar/Maple questionnaire shape (`header`, `question`, `multiSelect`, `allowOther`, `options` with labels/descriptions) without adding batching consent or an answer route.
- **Reused controllers.** The independent viewer client (`question-only-viewer-client.mts`) composes `openLeaseConsole` from `scratch-console-lease.cjs` unchanged for bounded lease TTLs, monotonic clock/watermark checks, opaque handles, and local-only draft storage.
- **Disposable credentials only.** All fixture credentials are synthetic test inputs; never use real credentials, copy real agent configs, or point the fixture at an installed daemon or live broker.

## Files added in this slice

- `question-only-projection-server.mts`: Loopback-only (`127.0.0.1`) or private `0o600` Unix-socket disposable projection server, fail-closed auth/admission lifecycle, RPIV/Cedar-Maple card validation, and `createOwnedFixtureCleanup` helper.
- `question-only-viewer-client.mts`: Independent viewer client (zero Paseo SDK/daemon imports) with `connectionEpoch` + `refreshNonce` stale-response fencing, `openLeaseConsole` composition, local binding-scoped drafts, and plain-text panel formatter.
- `question-only-viewer-cli.mts`: Minimal read-only terminal/CLI adapter (`--url http://127.0.0.1:<port>` or `--socket <path>`, `--once` or interactive `r`/`c`/`x`/`d <text>`/`q`).
- `pi-private-reader.mts`: Private Fork 12 Pi reader correlating actual Pi child launch + `get_state` handshake + `RPIV_FIXTURE` witness + separate `extension_ui_request` dialog UUID + `AgentManager` `permission_requested` native `turnId`.
- `question-only-viewer.test.mts`: Focused unit, transport-auth, adversarial concurrency/ordering, empty-snapshot/admission TTL, bounded async-read/readSeq, positive witness-retirement, `MAX_QUESTIONS = 8` boundary, CLI, and cleanup-sentinel suite (16 cases).
- `pi-question-only-viewer.e2e.mts`: Disposable real-Pi 1.5.0 / RPIV 2.16.0 + Fork 12 `b26c8fc5` integration harness with runtime `package-lock.json` SHA-256 and Fork 12 provenance checks, extending `pi-daemon-receipt/check.mts` without altering the original check or receipts (`pi-daemon-receipt/final-1.log`, `final-2.log`).

## Operator demo / usage (disposable only)

Run focused offline/transport/adversarial tests from `experiments/central-questions-phase0/paseo-readonly/` using Node v24.22.3 (or Bun):

```sh
node --test question-only-viewer.test.mts
```

Connect the minimal read-only CLI to a running disposable projection fixture endpoint (loopback or private Unix socket only; disposable credentials via env):

```sh
ADE_QOV_PRINCIPAL=fixture-viewer-alpha \
ADE_QOV_SECRET=disposable-alpha-secret-only \
ADE_QOV_SCOPE=scope-alpha \
node question-only-viewer-cli.mts --url http://127.0.0.1:<port> --once
```

Interactive CLI commands (no answer/approval commands exist): `r` refresh snapshot, `c` fresh reconnect/re-sign-in, `x` sign out and disconnect (immediately hides view to `UNKNOWN`), `d <text>` save local-only draft for card 1, `q` quit.

## Real-Pi Fork 12 integration reproduction

Use the same isolated disposable Linux scratch setup as `ADAM-HANDOFF-2026-12-09.md` (Node v24.22.3 / npm 11.19.1, pinned `pi-daemon-receipt/package-lock.json`, exact Fork 12 `b26c8fc52c70bef5175a74c061a1cd1be5d6c897`, bounded workspace install/build, fresh writable `HOME`/`TMPDIR`, no hosted models or real keys):

```sh
H=$(mktemp -d) && mkdir -p "$H/home" "$H/tmp"
env -i PATH="$PATH" HOME="$H/home" TMPDIR="$H/tmp" \
  timeout --kill-after=3s 60s node --import tsx \
  /abs/path/to/experiments/central-questions-phase0/paseo-readonly/pi-question-only-viewer.e2e.mts "$S"
```

## Verification receipts (2026-12-09 — post-review remediation)

### 1. Focused unit, transport-auth, adversarial ordering, CLI, and cleanup suite (16 cases)

- **Command (Bun `1.3.13` via `bgrun`):** `~/ops/site-private/bin/bgrun bun test question-only-viewer.test.mts` -> exit `0`, `16 pass, 0 fail`.
- **Command (Node `v24.22.3` via `bgrun`):** `~/ops/site-private/bin/bgrun node --test /abs/path/to/question-only-viewer.test.mts` -> exit `0`, `16 pass, 0 fail`.
- **Original receipts untouched:** `pi-daemon-receipt/check.mts`, `pi-daemon-receipt/final-1.log`, and `pi-daemon-receipt/final-2.log` were not modified. Historical pre-remediation receipts for `bc8efb2fc` remain preserved separately outside the repo.

### 2. Real-Pi 1.5.0 / RPIV 2.16.0 + disposable Fork 12 `b26c8fc5` E2E proof (2 independent fresh-`HOME` runs)

Executed against exact Fork 12 `b26c8fc52c70bef5175a74c061a1cd1be5d6c897` (tree SHA `fb74bf2a1bad95ebf611fd6bf4ae058270c3d60f`, bounded 5-workspace install + `client`/`plugin`/`build:highlight` only) and `pi-daemon-receipt/package-lock.json` (runtime-verified SHA-256 `b4bac5df54d3d6d100348ef35ecb716896e3ae56c23c9a3236d9365cdf8062ea`), Node v24.22.3 / npm 11.19.1, fresh `HOME`/`TMPDIR`, loopback-only responder, zero hosted models, `answersSent = 0`. Both runs passed with exit `0` and established **actual stable-agent Pi reopen** (`cancelAgent` + `refreshAgent` on the same `agentId` spawning a new real Pi child process with a new PID, new `get_state` handshake, new native daemon `turnId`, and distinct positively matched `rpcDialogId`, while reusing fictional `toolCallId = "call_fixture_tree_1"`).

Redacted synthetic receipts (host PIDs redacted to `<distinct-pid-1..4>`, verified distinct):

```json
// Run 1 (exit 0)
{
  "fixtureNotice": "DISPOSABLE_QUESTION_ONLY_PROJECTION_FIXTURE_NOT_NATIVE_PASEO_AUTH",
  "fork12SourceRev": "b26c8fc52c70bef5175a74c061a1cd1be5d6c897",
  "runtimeProvenance": {
    "piLockSha256": "b4bac5df54d3d6d100348ef35ecb716896e3ae56c23c9a3236d9365cdf8062ea",
    "piLockMatchesPinned": true,
    "fork12PackageVersion": "0.20.1",
    "fork12ProvenanceVerified": true,
    "fork12TreeSha": "fb74bf2a1bad95ebf611fd6bf4ae058270c3d60f"
  },
  "deliveryMode": "snapshot-only",
  "viewerPushVerified": false,
  "viewerAuthVerified": true,
  "reopenKind": "stable_agent_reopen",
  "sameAgentIdOnReopen": true,
  "modelCalls": 2,
  "reusedToolCallId": "call_fixture_tree_1",
  "launch1": {
    "generation": 2,
    "childPid": "<distinct-pid-1>",
    "handshake": true,
    "turnId": "fe415d26-8e32-47b7-9fac-1d7e193730e9",
    "rpcDialogId": "ed8faac4-4f93-4bf6-a351-8df3a20e2fb9",
    "cardId": "rpiv-question:call_fixture_tree_1",
    "bindingDigestPrefix": "0792f494d4a5a6d9"
  },
  "launch2": {
    "generation": 3,
    "childPid": "<distinct-pid-2>",
    "handshake": true,
    "turnId": "604ec25d-35cc-4c69-9d37-ef2ffc98a0a9",
    "rpcDialogId": "e57ff280-c971-468f-9eba-2f18c27738bf",
    "cardId": "rpiv-question:call_fixture_tree_1",
    "bindingDigestPrefix": "a3b0a04ab6007374"
  },
  "sameBindingDraftPreservedOnReconnect": true,
  "oldDraftInheritedAfterReopen": false,
  "choices": ["Cedar", "Maple"],
  "answersSent": 0,
  "serverStats": {
    "privateReaderCalls": 4,
    "authFailures": 4,
    "deniedRoutes": 5,
    "answersSent": 0,
    "activeAdmissions": 1
  },
  "cleanupSummary": {
    "childrenTerminated": 0,
    "childrenAlreadyExited": 3,
    "listenersClosed": 2,
    "portsVerifiedClosedCount": 2,
    "unrelatedSentinelPreserved": true
  }
}

// Run 2 (fresh HOME/TMPDIR, exit 0)
{
  "fixtureNotice": "DISPOSABLE_QUESTION_ONLY_PROJECTION_FIXTURE_NOT_NATIVE_PASEO_AUTH",
  "fork12SourceRev": "b26c8fc52c70bef5175a74c061a1cd1be5d6c897",
  "runtimeProvenance": {
    "piLockSha256": "b4bac5df54d3d6d100348ef35ecb716896e3ae56c23c9a3236d9365cdf8062ea",
    "piLockMatchesPinned": true,
    "fork12PackageVersion": "0.20.1",
    "fork12ProvenanceVerified": true,
    "fork12TreeSha": "fb74bf2a1bad95ebf611fd6bf4ae058270c3d60f"
  },
  "deliveryMode": "snapshot-only",
  "viewerPushVerified": false,
  "viewerAuthVerified": true,
  "reopenKind": "stable_agent_reopen",
  "sameAgentIdOnReopen": true,
  "modelCalls": 2,
  "reusedToolCallId": "call_fixture_tree_1",
  "launch1": {
    "generation": 2,
    "childPid": "<distinct-pid-3>",
    "handshake": true,
    "turnId": "e2fe7dfc-f9ef-4459-b609-8a9da89dda32",
    "rpcDialogId": "3a046fc5-1aba-4a4f-ba9d-99f51dd1630a",
    "cardId": "rpiv-question:call_fixture_tree_1",
    "bindingDigestPrefix": "ab480598bcb06c11"
  },
  "launch2": {
    "generation": 3,
    "childPid": "<distinct-pid-4>",
    "handshake": true,
    "turnId": "1a025e2d-0705-4918-8231-e0a40479fe07",
    "rpcDialogId": "a9b6b6a1-0fe4-4a42-9807-07a65c9788ac",
    "cardId": "rpiv-question:call_fixture_tree_1",
    "bindingDigestPrefix": "405d8e55f5636165"
  },
  "sameBindingDraftPreservedOnReconnect": true,
  "oldDraftInheritedAfterReopen": false,
  "choices": ["Cedar", "Maple"],
  "answersSent": 0,
  "serverStats": {
    "privateReaderCalls": 4,
    "authFailures": 4,
    "deniedRoutes": 5,
    "answersSent": 0,
    "activeAdmissions": 1
  },
  "cleanupSummary": {
    "childrenTerminated": 0,
    "childrenAlreadyExited": 3,
    "listenersClosed": 2,
    "portsVerifiedClosedCount": 2,
    "unrelatedSentinelPreserved": true
  }
}
```

## Substantive limitations

1. **Disposable projection fixture only — not native Paseo auth.** Native Paseo `a36f15fb` permissions (`docs/permissions.md`) still expose daemon-wide `workspace.read` without an installed question-only principal/grant. Moving beyond a disposable lab fixture requires native daemon-side question-only permission and attested provider-launch contracts in Paseo itself.
2. **Snapshot-only (`viewerPushVerified: false`).** Live push subscription delivery to the independent viewer was not implemented or verified; the viewer relies exclusively on authenticated complete snapshots and fails closed to `unknown` on disconnect, expiry, or uncertainty.
3. **Single disposable daemon & single enrolled scope in E2E.** Real-Pi E2E proves one disposable Fork 12 `b26c8fc5` daemon and one enrolled Pi scope (including actual `stable_agent_reopen`). Multi-host failover, persistent cross-restart replay checkpoints, production NATS, and non-Pi providers are out of scope for this slice.
4. **No answer/approval/consent route.** By design, `answersSent = 0`; submission, consent verification, and effect execution remain gated behind independent review and later Queue 67 phases.
