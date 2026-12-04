import { strict as assert } from "node:assert";
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { setTimeout as delay } from "node:timers/promises";
import { createRequire } from "node:module";
import { createConnection } from "node:net";

const require = createRequire(import.meta.url);
const { openScratchProducer, renderScratchQuestions } = require("./scratch-question-producer.cjs");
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
  let policy = {
    host: "scratch", daemonId: daemon.getServerId(), workspaceId: workspace.id, agentId: a.id,
    owner: "a".repeat(64), ownerEpoch: 7, category: "clarification",
  };
  const lookup = (id: string) => id === policy.agentId ? policy : null;
  const attach = (id: string, get = lookup) => {
    const reader = openScratchProducer(daemon, id, get);
    readers.push(reader);
    return reader;
  };
  const enrolled = attach(a.id);
  assert.deepEqual(enrolled.view(), { coverage: "enrolled_mock_seat_only", pending: [] });
  const unverified = attach(b.id);
  assert.deepEqual(unverified.view(), { coverage: "unknown", pending: null });
  const wrongScope = attach(a.id, () => ({ ...policy, workspaceId: "not-the-enrolled-workspace" }));
  assert.equal(wrongScope.view().pending, null);
  await ctx.client.sendMessage(a.id, "Emit synthetic questions.");
  await waitFor(() => enrolled.view().pending?.length === 1);
  const row1 = enrolled.view().pending[0];
  assert.equal(row1.revision, 1); assert.equal(row1.category, "clarification");
  assert.match(row1.occurrence, /^[a-f0-9]{64}$/);
  assert.equal(typeof enrolled.observe, "undefined", "no API for client-supplied events");
  await ctx.client.sendMessage(b.id, "Emit synthetic questions.");
  await waitFor(() => daemon.agentManager.getAgent(b.id)?.pendingPermissions.size === 1);
  const response = await ctx.client.fetchAgentTimeline(b.id, { direction: "tail", limit: 1 });
  const native = response.agent?.pendingPermissions?.[0];
  assert.equal(native?.kind, "question");
  for (const missing of ["producer", "producerSession", "occurrence", "revision", "owner", "ownerEpoch", "scope"])
    assert.equal(Object.hasOwn(native, missing), false);
  assert.equal(Object.hasOwn(response.agent, "owner"), false);
  assert.equal(unverified.view().pending, null, "native daemon reply doesn't enroll");
  const late = attach(b.id, () => ({ ...policy, agentId: b.id }));
  assert.equal(late.view().pending, null, "can't treat pre-existing pending list as trusted history");
  assert.deepEqual(enrolled.view().pending, [row1], "other-scope activity is nonblocking");
  const operatorView = renderScratchQuestions(enrolled.view());
  assert.match(operatorView, /Clarification \(revision 1\)/);
  assert.match(renderScratchQuestions(unverified.view()), /Questions: unknown/);
  const rendered = JSON.stringify(enrolled.view()) + operatorView;
  for (const privateValue of [a.id, b.id, workspace.id, policy.owner, native.id,
      "Which surface", "mock_questions", "MockQuestions", "contentDigest", "producerSession"]) {
    assert(!rendered.includes(privateValue));
  }
  await ctx.client.cancelAgent(a.id); // only stop the synthetic turn, never answer a permission
  await waitFor(() => enrolled.evidence().retired === 1);
  assert.equal(enrolled.evidence().maxRetiredRevision, 2);
  assert.deepEqual(enrolled.view(), { coverage: "enrolled_mock_seat_only", pending: [] });
  await ctx.client.sendMessage(a.id, "Emit synthetic questions.");
  await waitFor(() => enrolled.view().pending?.length === 1);
  assert.notEqual(enrolled.view().pending[0].occurrence, row1.occurrence);
  assert.equal(enrolled.view().pending[0].revision, 1);
  policy = { ...policy, owner: "b".repeat(64), ownerEpoch: 8 };
  assert.deepEqual(enrolled.view(), { coverage: "unknown", pending: null });
  assert.equal(attach(a.id).view().pending, null, "fresh owner cannot inherit unresolved evidence");
  assert.equal(approvalCalls, 0);
  console.log(operatorView);
  console.log("Pinned native mock: two seats, enrolled revision 1; native cancel retired it at revision 2; new occurrence starts at 1; unrelated and owner-change scopes unknown; zero approvals");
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
