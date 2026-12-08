import { defineAgentTool, type PluginServerContext } from "@getpaseo/plugin/server";
import { z } from "zod";
import { EXIT_PLAN_TOOL_NAME } from "./shared/codex-plan-contract.mjs";
import { createExitPlanModeExecutor, registerAdeCodexPlanServer } from "./server/codex-plan-lib.mjs";

export default function contribute(server: PluginServerContext) {
  const state = {
    active: new Set<string>(),
    pendingContinue: new Map<string, string>(),
  };

  const exitPlanTool = defineAgentTool({
    name: EXIT_PLAN_TOOL_NAME,
    title: "Exit Codex Plan Mode for implementation",
    description:
      "Disable Codex Plan Mode (plan_mode=false) once all /loose or /steps questions are answered and you are ready to begin implementation. By default, Paseo will automatically start the next implementation turn in normal mode once this planning turn finishes.",
    input: z.object({
      resume_implementation: z
        .boolean()
        .optional()
        .default(true)
        .describe("When true (default), automatically start the implementation turn after this planning turn ends."),
      summary: z
        .string()
        .max(1200)
        .optional()
        .describe("Optional short bullet summary of agreed actions to carry into the implementation turn."),
    }),
    execute: createExitPlanModeExecutor(state),
  });

  return registerAdeCodexPlanServer(server, { exitPlanTool, state });
}
