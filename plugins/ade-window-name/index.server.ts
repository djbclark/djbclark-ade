import type { PluginServerContext } from "@getpaseo/plugin/server";
import { registerAdeWindowNameHooks } from "./server/name-lib.mjs";

// Register the server-side watcher placement and workspace naming hooks.
type SourceContext = PluginServerContext & {
  readonly sourceDirectory?: string;
  readonly managedSource?: boolean;
};

export default function contribute(server: SourceContext) {
  if (server.managedSource !== undefined && typeof server.managedSource !== "boolean") {
    throw new Error("Invalid native managedSource classification");
  }
  if (server.managedSource === true && server.sourceDirectory === undefined) {
    throw new Error("Managed source directory is required");
  }
  return registerAdeWindowNameHooks(server, server.sourceDirectory === undefined ? {} : { pluginRoot: server.sourceDirectory, managed: server.managedSource === true });
}
