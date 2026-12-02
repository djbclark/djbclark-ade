// RFab is a manual Pi provider. ADE automatic routes exclude it.
import { readFileSync } from "node:fs";
import { openAICompletionsApi } from "@earendil-works/pi-ai";
import { bufferedCompletionsFetch } from "./transport.mjs";
import { BROKER_TIMEOUT_MS, createSecretspecApiKeyAuth } from "../_shared/secretspec.mjs";

export default function rfab(pi) {
  const baseModels = JSON.parse(readFileSync(new URL("./models.json", import.meta.url), "utf8"));
  const baseUrl = "https://api.rfab.ai/api/v1";
  const models = baseModels.map((model) => ({
    ...model,
    provider: "rfab",
    baseUrl,
    api: "openai-completions",
    compat: {
      maxTokensField: "max_completion_tokens",
      supportsDeveloperRole: true,
      supportsStore: false,
      supportsUsageInStreaming: false,
    },
  }));
  const bufferedOptions = (options) => ({
    ...options,
    // A timed-out POST may already have been billed. Leave retries to the caller.
    maxRetries: 0,
    fetch: bufferedCompletionsFetch(options?.fetch ?? globalThis.fetch),
  });
  pi.registerProvider({
    id: "rfab",
    name: "Reality Fabricator (rfab.ai, manual, operator-gated)",
    getModels: () => models,
    getAllModels: () => models,
    stream(model, context, options) {
      return openAICompletionsApi().stream(model, context, bufferedOptions(options));
    },
    streamSimple(model, context, options) {
      return openAICompletionsApi().streamSimple(model, context, bufferedOptions(options));
    },
    auth: {
      apiKey: createSecretspecApiKeyAuth({
        name: "RFab key",
        label: "rfab",
        secret: "RFAB_API_KEY",
        reason: "pi-rfab-request",
        errorPrefix: "RFab credential unavailable",
        timeoutMs: BROKER_TIMEOUT_MS,
      }),
    },
  });
}
