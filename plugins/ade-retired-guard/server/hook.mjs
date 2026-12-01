import { assertNotRetiredOpen, isPlainObject, sanitizeId } from "./retired-lib.mjs";

const logWith = (logger) => (msg) => (logger?.warn ?? logger?.info ?? console.warn).call(logger ?? console, msg);

/**
 * Register the server-side `agent.open.before` retired-agent guard.
 *
 * Fast path (zero RPC): when `request.labels` is present as a plain object (standard Paseo
 * `AgentOpenBeforeRequest`), evaluates synchronously and throws on retired interactive opens.
 * Fallback: if `request.labels` is omitted/non-object on an interactive non-create open and
 * `paseo.agents.ref(agentId).refresh()` is available, reads labels from the refreshed snapshot
 * (verifying matching agent id) before deciding.
 *
 * @param {any} server
 * @param {{ processEnv?: Record<string, string | undefined> }} [options]
 */
export function registerAdeRetiredGuardHooks(server, options = {}) {
  const offOpen = server.addHook("agent.open.before", async ({ request }, ctx = {}) => {
    if (!isPlainObject(request)) return;
    if (request.reason === "create" || request.purpose !== "interactive") return;

    const log = logWith(ctx.logger);
    let fallbackLabels;
    if (!isPlainObject(request.labels)) {
      const agentId = sanitizeId(request.agentId);
      const refFn = ctx.paseo?.agents?.ref;
      if (agentId && typeof refFn === "function") {
        const refreshed = await refFn.call(ctx.paseo.agents, agentId)?.refresh?.().catch(() => undefined);
        const snap = refreshed?.agent;
        if (isPlainObject(snap) && (snap.id === undefined || snap.id === agentId)) {
          fallbackLabels = snap.labels;
        }
      }
    }

    assertNotRetiredOpen(request, {
      fallbackLabels,
      processEnv: options.processEnv ?? process.env,
      log,
    });
  });

  return () => {
    offOpen();
  };
}
