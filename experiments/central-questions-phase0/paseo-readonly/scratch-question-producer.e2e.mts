import { strict as assert } from "node:assert";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { setTimeout as delay } from "node:timers/promises";
import { createRequire } from "node:module";
import { createConnection } from "node:net";

const require = createRequire(import.meta.url);
const { openScratchProducer, openScratchConsole } = require("./scratch-question-producer.cjs");
const root = resolve(process.argv[2]);
const source = (file: string) =>
  import(pathToFileURL(resolve(root, "packages/server/src/server", file)).href);

const { createDaemonTestContext } = await source("test-utils/daemon-test-context.ts");
const { MockLoadTestAgentClient, MockLoadTestAgentSession } =
  await source("agent/providers/mock-load-test-agent.ts");
let approvalCalls = 0;
class AssertionMockSession extends MockLoadTestAgentSession {
  async respondToPermission() {
    approvalCalls++;
    throw new Error("No permission responses belong in this fixture");
  }
}
class AssertionMock extends MockLoadTestAgentClient {
  async createSession(config: any) {
    return new AssertionMockSession({ config, sessionId: crypto.randomUUID() });
  }
}
const waitFor = async (f: () => boolean) => {
  const end = Date.now() + 5_000;
  while (!f()) {
    assert(Date.now() < end, "synthetic event deadline");
    await delay(25);
  }
};

const h = await mkdtemp(resolve(tmpdir(), "ade-local-daemon-owner-"));
const staticDir = await mkdtemp(resolve(tmpdir(), "ade-local-daemon-workspace-"));
const readers: Array<{close(): void}> = [];
let ctx;
let port;
try {
  ctx = await createDaemonTestContext({
    agentClients: { mock: new AssertionMock() },
    daemonVersion: "0.19.1", paseoHomeRoot: h, staticDir, listen: "127.0.0.1", listenPort: 0,
    mcpEnabled: false, isDev: true, pluginsEnabled: false, relayEnabled: false,
    resumeOnStartup: false, lazyTerminalWorker: true,
  });
  const daemon = ctx.daemon.daemon;
  port = ctx.daemon.port;
  assert.equal(daemon.getListenTarget()?.host, "127.0.0.1");
  assert.equal((await fetch("http://127.0.0.1:" + port + "/api/health")).status, 200);
  const { workspace } = await ctx.client.createWorkspace({ source: { kind: "directory", path: staticDir } });
  assert(workspace);
  const addSeat = () => ctx.client.createAgent({ workspaceId: workspace.id, provider: "mock", cwd: staticDir });
  const a = await addSeat(), b = await addSeat();
  const viewerA = Object.freeze({}), viewerB = Object.freeze({});
  const grantListeners = new Set<() => void>();
  let grantA = true;
  const authority = {
    authorize(viewer: object, policy: { agentId: string, workspaceId: string }) {
      return policy.workspaceId === workspace.id && (
        (viewer === viewerA && policy.agentId === a.id && grantA) || (viewer === viewerB && policy.agentId === b.id));
    },
    subscribe(listener: () => void) {
      grantListeners.add(listener);
      return () => grantListeners.delete(listener);
    },
  };
  const notifyGrants = () => { for (const l of [...grantListeners]) l(); };
  const policy = {
    host: "scratch", daemonId: daemon.getServerId(), workspaceId: workspace.id, agentId: a.id,
    owner: "a".repeat(64), ownerEpoch: 7, category: "clarification",
  };
  const lookup = (id: string) => id === policy.agentId ? policy : null;
  const attach = (id: string, get = lookup) => {
    const reader = openScratchProducer(daemon, id, get, Date.now, { authority });
    readers.push(reader);
    return reader;
  };
  const enrolled = attach(a.id);
  const paints: string[] = [];
  const localDrafts = new Map<string, string>();
  let storeReads = 0;
  const consoleView = openScratchConsole(enrolled, viewerA, {
    paint: (s: string) => paints.push(s),
    storage: {
      getItem(k: string) { storeReads++; return localDrafts.get(k) ?? null; },
      setItem(k: string, value: string) { localDrafts.set(k, value); },
    },
  });
  readers.push(consoleView);
  assert.deepEqual(enrolled.view(viewerA), { coverage: "unknown", pending: null }, "startup lacks a witnessed inventory");
  assert.equal(consoleView.refresh(), null);
  const unverified = attach(b.id);
  assert.deepEqual(unverified.view(viewerB), { coverage: "unknown", pending: null });
  const wrongScope = attach(a.id, () => ({ ...policy, workspaceId: "not-the-enrolled-workspace" }));
  assert.equal(wrongScope.view(viewerA).pending, null);
  await ctx.client.sendMessage(a.id, "Emit synthetic questions.");
  await waitFor(() => enrolled.view(viewerA).pending?.length === 1);
  assert.equal(enrolled.view(viewerB).pending, null, "producer enrollment is not a viewer grant");
  assert.equal(enrolled.evidence(viewerB), null);
  const row1 = enrolled.view(viewerA).pending[0];
  assert.equal(row1.revision, 1); assert.equal(row1.category, "clarification");
  assert.match(row1.occurrence, /^[a-f0-9]{64}$/);
  assert.equal(typeof enrolled.observe, "undefined", "no API for client-supplied events");
  const initialSession = daemon.agentManager.getAgent(a.id)?.session;
  assert(initialSession);
  const readOnly = await ctx.client.fetchAgent(a.id);
  assert.equal(readOnly?.agent.id, a.id);
  assert.equal(daemon.agentManager.getAgent(a.id)?.session, initialSession,
    "a read-only agent fetch must not be counted as a provider reopen");
  assert.deepEqual(enrolled.view(viewerA).pending, [row1]);

  let lease = consoleView.refresh();
  const firstLease = lease;
  assert.equal(lease?.version, 1);
  const firstHandle = consoleView.rows(lease)[0].handle;
  assert.equal(consoleView.saveDraft(lease, firstHandle, "private synthetic draft"), true);
  let operatorView = consoleView.text(lease);
  assert.match(operatorView, /Clarification \(revision 1\)/);

  await ctx.client.sendMessage(b.id, "Emit synthetic questions.");
  await waitFor(() => daemon.agentManager.getAgent(b.id)?.pendingPermissions.size === 1);
  const response = await ctx.client.fetchAgentTimeline(b.id, { direction: "tail", limit: 1 });
  const native = response.agent?.pendingPermissions?.[0];
  assert.equal(native?.kind, "question");
  for (const missing of ["producer", "producerSession", "occurrence", "revision", "owner", "ownerEpoch", "scope"])
    assert.equal(Object.hasOwn(native, missing), false);
  assert.equal(Object.hasOwn(response.agent, "owner"), false);
  assert.equal(unverified.view(viewerB).pending, null, "native daemon reply doesn't enroll");
  const late = attach(b.id, () => ({ ...policy, agentId: b.id }));
  assert.equal(late.view(viewerB).pending, null, "can't use prior pending list as trusted history");
  assert.deepEqual(enrolled.view(viewerA).pending, [row1], "other scope is nonblocking");
  const rendered = JSON.stringify(enrolled.view(viewerA)) + operatorView;
  for (const privateValue of [a.id, b.id, workspace.id, policy.owner, native.id,
      "Which surface", "mock_questions", "MockQuestions", "contentDigest", "producerSession", "private synthetic draft"]) {
    assert(!rendered.includes(privateValue));
  }

  grantA = false; notifyGrants();
  assert.match(paints.at(-1)!, /Questions: unknown/, "revocation clears an already painted screen");
  assert.equal(consoleView.readDraft(lease, firstHandle), null);
  assert.equal(storeReads, 0, "no storage reads for a revoked view");
  grantA = true; notifyGrants();
  assert.equal(consoleView.rows(lease), null, "a re-grant does not restore old handles");
  lease = consoleView.refresh();
  const resumedHandle = consoleView.rows(lease)[0].handle;
  assert.equal(consoleView.readDraft(lease, resumedHandle), "private synthetic draft");
  assert.equal(consoleView.rows(firstLease), null);
  operatorView = consoleView.text(lease);

  await ctx.client.cancelAgent(a.id); // stop the synthetic turn; never answer a permission
  await waitFor(() => enrolled.evidence(viewerA).retired === 1);
  assert.equal(enrolled.evidence(viewerA).maxRetiredRevision, 2);
  assert.match(paints.at(-1)!, /Questions: unknown/);
  assert.equal(consoleView.readDraft(lease, resumedHandle), null);
  const stopped = daemon.agentManager.getAgent(a.id);
  assert.equal(stopped.pendingPermissions.size, 0);
  assert.equal(stopped.session.getPendingPermissions().length, 1,
    "v0.19.1 mock provider still reports the canceled request");
  assert.deepEqual(enrolled.view(viewerA), { coverage: "unknown", pending: null });
  assert.equal(consoleView.refresh(), null, "manager empty, provider not: no verified empty claim");
  const reopened = await ctx.client.refreshAgent(a.id); // v0.19.1 wire operation that reopens the provider
  assert.equal(reopened.agentId, a.id);
  const replacement = daemon.agentManager.getAgent(a.id)?.session;
  assert(replacement);
  assert.notEqual(replacement, initialSession, "the daemon must replace the provider session object");
  assert.equal(replacement.id, initialSession.id, "the mock resumes the same provider session ID");
  assert.deepEqual(enrolled.view(viewerA), { coverage: "unknown", pending: null });
  assert.equal(consoleView.readDraft(lease, resumedHandle), null);
  assert.equal(consoleView.refresh(), null, "an old enrollment cannot adopt the replacement session");

  const replacementReader = attach(a.id);
  const replacementConsole = openScratchConsole(replacementReader, viewerA, {
    storage: {
      getItem(k: string) { return localDrafts.get(k) ?? null; },
      setItem(k: string, value: string) { localDrafts.set(k, value); },
    },
  });
  readers.push(replacementConsole);
  assert.equal(replacementConsole.refresh(), null, "re-enrollment alone has no verified current inventory");
  await ctx.client.sendMessage(a.id, "Emit synthetic questions.");
  await waitFor(() => replacementReader.view(viewerA).pending?.length === 1);
  const row2 = replacementReader.view(viewerA).pending[0];
  assert.equal(row2.category, row1.category);
  assert.notEqual(row2.occurrence, row1.occurrence);
  const replacementLease = replacementConsole.refresh();
  assert(replacementLease);
  const replacementHandle = replacementConsole.rows(replacementLease)[0].handle;
  assert.equal(replacementConsole.readDraft(replacementLease, replacementHandle), "");
  assert.deepEqual(enrolled.view(viewerA), { coverage: "unknown", pending: null },
    "even current evidence for the replacement cannot revive the original enrollment");
  assert.equal(consoleView.refresh(), null);
  assert.equal(approvalCalls, 0);
  console.log("PASS read-only fetch preserved the provider object; daemon reopen replaced it under the same agent and session IDs. Old view and draft stayed hidden; new synthetic occurrence required re-enrollment.");
  console.log(operatorView);
  console.log("Pinned native mock: scoped rev 1 lease; viewer revocation cleared prior paint and local draft access; correct re-grant preserved the draft only through a new lease. After cancel, manager empty but native inventory retained the request; unknown, not empty. Zero approvals.");
} finally {
  for (const r of readers) r.close();
  if (ctx) await ctx.cleanup();
  await Promise.all([rm(h, { recursive: true, force: true }), rm(staticDir, { recursive: true, force: true })]);
  if (port) await assert.rejects(new Promise<void>((ok, fail) => {
    const socket = createConnection({ host: "127.0.0.1", port });
    socket.on("connect", () => { socket.destroy(); ok(); });
    socket.on("error", fail);
    socket.setTimeout(1_000, () => { socket.destroy(); fail(new Error("cleanup check timed out")); });
  }), { code: "ECONNREFUSED" });
}
