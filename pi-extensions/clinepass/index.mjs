import { readFileSync } from "node:fs";
import { openAICompletionsApi } from "@earendil-works/pi-ai";
import { BROKER_TIMEOUT_MS, createSecretspecApiKeyAuth } from "../_shared/secretspec.mjs";

// Cline's subscription catalog, not its general pay-as-you-go /models list.
// Snapshot/provenance and the deliberately manual-only policy: docs/pi-services.md.
export default function clinepass(pi) {
  const baseModels = JSON.parse(readFileSync(new URL("./models.json", import.meta.url), "utf8"));
  const transport = openAICompletionsApi();
  const baseUrl = "https://api.cline.bot/api/v1";
  for (const [id, label, secret] of [
    ["clinepass", "primary", "CLINE_API_KEY"],
    ["clinepass-t-e", "t-e", "CLINE_PASS_KEY_2_TE"],
    ["clinepass-dclark-us", "dclark-us", "CLINE_API_KEY_DCLARKUS"],
  ]) {
    const models = baseModels.map((model) => ({
      ...model,
      provider: id,
      baseUrl,
      api: "openai-completions",
      headers: { "X-Response-Format": "openai" },
      compat: {
        maxTokensField: "max_tokens",
        supportsDeveloperRole: false,
      },
    }));
    pi.registerProvider({
      id,
      name: `ClinePass (${label}, manual)`,
      getModels: () => models,
      getAllModels: () => models,
      stream: transport.stream,
      streamSimple: transport.streamSimple,
      auth: {
        // Resolves via async sudo-secretspec without SIGTERMing the broker (avoids
        // Pi's 10s execSync timeout in resolve-config-value for !command entries).
        apiKey: createSecretspecApiKeyAuth({
          name: `ClinePass key (${label})`,
          label,
          secret,
          reason: "pi-clinepass-request",
          errorPrefix: "ClinePass credential unavailable",
          timeoutMs: BROKER_TIMEOUT_MS,
        }),
      },
    });
  }
}
