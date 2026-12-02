// Venice.ai is a manual Pi provider. ADE automatic routes exclude it.
// Catalog discovery runs on extension load/reload using Venice's public
// /api/v1/models endpoint with an on-disk cache.
import { readFileSync } from "node:fs";
import { openAICompletionsApi } from "@earendil-works/pi-ai";
import { loadVeniceModels } from "./catalog.mjs";
import { BROKER_TIMEOUT_MS, createSecretspecApiKeyAuth } from "../_shared/secretspec.mjs";

const FALLBACK_MODELS = JSON.parse(readFileSync(new URL("./models.json", import.meta.url), "utf8"));

export default async function venice(pi) {
  const baseModels = await loadVeniceModels({ fallbackModels: FALLBACK_MODELS });
  const transport = openAICompletionsApi();
  const baseUrl = "https://api.venice.ai/api/v1";
  const models = baseModels.map((model) => ({
    ...model,
    provider: "venice",
    baseUrl,
    api: "openai-completions",
  }));
  pi.registerProvider({
    id: "venice",
    name: "Venice.ai (manual, operator-gated)",
    getModels: () => models,
    getAllModels: () => models,
    stream: transport.stream,
    streamSimple: transport.streamSimple,
    auth: {
      apiKey: createSecretspecApiKeyAuth({
        name: "Venice key",
        label: "venice",
        secret: "VENICE_API_KEY",
        reason: "pi-venice-request",
        errorPrefix: "Venice credential unavailable",
        timeoutMs: BROKER_TIMEOUT_MS,
      }),
    },
  });
}
