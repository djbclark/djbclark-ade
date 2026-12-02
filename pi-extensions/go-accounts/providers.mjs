import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { BROKER_TIMEOUT_MS, createSecretspecApiKeyAuth } from "../_shared/secretspec.mjs";

const exec = promisify(execFile);
export { BROKER_TIMEOUT_MS };
export const ACCOUNTS = Object.freeze([
  ["djbclark", "OPENCODE_GO_API_KEY_DJBCLARK"],
  ["dclark", "OPENCODE_GO_API_KEY_DCLARKUS"],
  ["t-e", "OPENCODE_GO_API_KEY_TECHNOEUPHORA"],
]);

// Each provider identity owns exactly one credential; no global switch/failover.
export function accountProviders(native, run = exec) {
  return ACCOUNTS.map(([label, secret]) => {
    const id = `opencode-go-${label}`;
    const models = native.getModels().map(model => ({ ...model, provider: id }));
    return {
      ...native,
      id,
      name: `OpenCode Go (${label}, manual)`,
      getModels: () => models,
      getAllModels: () => models,
      auth: {
        apiKey: createSecretspecApiKeyAuth({
          name: `Managed Go key (${label})`,
          label,
          secret,
          reason: "pi-go-account-request",
          errorPrefix: "Managed Go credential unavailable",
          timeoutMs: BROKER_TIMEOUT_MS,
          run,
        }),
      },
    };
  });
}
