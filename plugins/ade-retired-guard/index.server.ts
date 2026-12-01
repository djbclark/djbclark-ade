import type { PluginServerContext } from "@getpaseo/plugin/server";
import { registerAdeRetiredGuardHooks } from "./server/hook.mjs";

/**
 * Paseo server entry: refuse interactive opens of retired agents (`ade.retired=1`) on
 * `agent.open.before` so MCP (`send_agent_prompt` / Pi codemode), WS, and CLI sends cannot
 * resurrect retired predecessors and Paseo's `sendPreparedPromptToAgent` rolls back `archivedAt`.
 */
export default function contribute(server: PluginServerContext) {
  return registerAdeRetiredGuardHooks(server);
}
