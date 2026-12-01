import assert from "node:assert/strict";
import test from "node:test";
import { registerAdeRetiredGuardHooks } from "./hook.mjs";
import {
  ALLOW_OPEN_ENV,
  assertNotRetiredOpen,
  isOperatorOverride,
  isPositiveRetiredLabel,
  validSuccessorUuid,
} from "./retired-lib.mjs";

const OLD_ID = "73b8930b-1111-4111-8111-111111111111";
const NEW_ID = "52a19010-2222-4222-8222-222222222222";

function makeServer() {
  const hooks = new Map();
  let unsubscribed = 0;
  return {
    hooks,
    get unsubscribed() {
      return unsubscribed;
    },
    addHook(name, handler) {
      hooks.set(name, handler);
      return () => {
        unsubscribed += 1;
        hooks.delete(name);
      };
    },
  };
}

test("isPositiveRetiredLabel accepts explicit positive values only", () => {
  for (const val of ["1", "true", "TRUE", " yes ", true, 1]) {
    assert.equal(isPositiveRetiredLabel({ "ade.retired": val }), true, `expected true for ${String(val)}`);
  }
  for (const labels of [
    undefined,
    null,
    [],
    "1",
    {},
    { "ade.retired": "0" },
    { "ade.retired": "false" },
    { "ade.retired": "no" },
    { "ade.retired": "" },
    { "ade.retired": false },
    { "ade.retired": 0 },
    { "ade.retired_to": NEW_ID }, // bare ade.retired_to without ade.retired is never proof
    { Name: "RETIRED Dann 11" }, // display title is never proof
  ]) {
    assert.equal(isPositiveRetiredLabel(labels), false);
  }
});

test("validSuccessorUuid validates distinct lowercase UUIDs only", () => {
  assert.equal(validSuccessorUuid({ "ade.retired_to": NEW_ID }, OLD_ID), NEW_ID);
  assert.equal(validSuccessorUuid({ "ade.retired_to": OLD_ID }, OLD_ID), null);
  assert.equal(validSuccessorUuid({ "ade.retired_to": "not-a-uuid" }, OLD_ID), null);
  assert.equal(validSuccessorUuid({ "ade.retired_to": NEW_ID.toUpperCase() }, OLD_ID), null);
  assert.equal(validSuccessorUuid({}, OLD_ID), null);
});

test("assertNotRetiredOpen blocks interactive non-create opens of retired agents and names valid successor", () => {
  assert.throws(
    () =>
      assertNotRetiredOpen(
        {
          agentId: OLD_ID,
          purpose: "interactive",
          reason: "resume",
          labels: { "ade.retired": "1", "ade.retired_to": NEW_ID },
        },
        { processEnv: {} },
      ),
    (err) => {
      assert.match(err.message, /refusing interactive open of retired agent/);
      assert.match(err.message, new RegExp(OLD_ID));
      assert.match(err.message, new RegExp(`successor: ${NEW_ID}`));
      return true;
    },
  );

  // Without valid successor UUID, still blocks without leaking junk
  assert.throws(
    () =>
      assertNotRetiredOpen(
        {
          agentId: OLD_ID,
          purpose: "interactive",
          labels: { "ade.retired": "true", "ade.retired_to": "bad\nvalue" },
        },
        { processEnv: {} },
      ),
    (err) => {
      assert.match(err.message, /refusing interactive open of retired agent/);
      assert.doesNotMatch(err.message, /bad/);
      return true;
    },
  );
});

test("assertNotRetiredOpen allows history opens, creates, non-retired agents, and exact operator override", () => {
  // Read-only history transcript viewing is never blocked
  assert.doesNotThrow(() =>
    assertNotRetiredOpen(
      { agentId: OLD_ID, purpose: "history", labels: { "ade.retired": "1" } },
      { processEnv: {} },
    ),
  );
  // Fresh create is never blocked
  assert.doesNotThrow(() =>
    assertNotRetiredOpen(
      { agentId: OLD_ID, purpose: "interactive", reason: "create", labels: { "ade.retired": "1" } },
      { processEnv: {} },
    ),
  );
  // Non-retired agent passes
  assert.doesNotThrow(() =>
    assertNotRetiredOpen(
      { agentId: OLD_ID, purpose: "interactive", labels: { "ade.retired": "0", "ade.retired_to": NEW_ID } },
      { processEnv: {} },
    ),
  );

  // Exact daemon-level operator override passes and logs
  const logs = [];
  assert.equal(isOperatorOverride(OLD_ID, { [ALLOW_OPEN_ENV]: OLD_ID }), true);
  assert.equal(isOperatorOverride(OLD_ID, { [ALLOW_OPEN_ENV]: "1" }), false);
  assert.equal(isOperatorOverride(OLD_ID, { [ALLOW_OPEN_ENV]: NEW_ID }), false);
  assert.doesNotThrow(() =>
    assertNotRetiredOpen(
      { agentId: OLD_ID, purpose: "interactive", labels: { "ade.retired": "1" } },
      { processEnv: { [ALLOW_OPEN_ENV]: OLD_ID }, log: (m) => logs.push(m) },
    ),
  );
  assert.equal(logs.length, 1);
  assert.match(logs[0], new RegExp(OLD_ID));
});

test("registerAdeRetiredGuardHooks handles fast-path labels, snapshot fallback, and cleanup", async () => {
  const srv = makeServer();
  let refreshCalls = 0;
  const dispose = registerAdeRetiredGuardHooks(srv, { processEnv: {} });
  const openBefore = srv.hooks.get("agent.open.before");
  assert.equal(typeof openBefore, "function");

  const paseo = {
    agents: {
      ref(id) {
        return {
          async refresh() {
            refreshCalls += 1;
            return { agent: { id, labels: { "ade.retired": "1", "ade.retired_to": NEW_ID } } };
          },
        };
      },
    },
  };

  // Fast path: plain-object labels present -> zero refresh RPCs
  await assert.doesNotReject(
    openBefore({ request: { agentId: NEW_ID, purpose: "interactive", labels: {} } }, { paseo }),
  );
  assert.equal(refreshCalls, 0);

  await assert.rejects(
    openBefore(
      { request: { agentId: OLD_ID, purpose: "interactive", labels: { "ade.retired": "1" } } },
      { paseo },
    ),
    /refusing interactive open of retired agent/,
  );
  assert.equal(refreshCalls, 0);

  // Fallback path: request.labels omitted -> inspects snapshot via paseo.agents.ref(agentId).refresh()
  await assert.rejects(
    openBefore({ request: { agentId: OLD_ID, purpose: "interactive" } }, { paseo }),
    new RegExp(`successor: ${NEW_ID}`),
  );
  assert.equal(refreshCalls, 1);

  // Mismatched snapshot id is ignored (cannot poison another agent)
  const badPaseo = {
    agents: {
      ref() {
        return {
          async refresh() {
            return { agent: { id: OLD_ID, labels: { "ade.retired": "1" } } };
          },
        };
      },
    },
  };
  await assert.doesNotReject(
    openBefore({ request: { agentId: NEW_ID, purpose: "interactive" } }, { paseo: badPaseo }),
  );

  // Refresh failure on missing labels fails open (does not break unrelated opens)
  const failingPaseo = {
    agents: {
      ref() {
        return {
          async refresh() {
            throw new Error("daemon busy");
          },
        };
      },
    },
  };
  await assert.doesNotReject(
    openBefore({ request: { agentId: NEW_ID, purpose: "interactive" } }, { paseo: failingPaseo }),
  );

  // Cleanup unsubscribes cleanly
  dispose();
  assert.equal(srv.unsubscribed, 1);
  assert.equal(srv.hooks.size, 0);
});
