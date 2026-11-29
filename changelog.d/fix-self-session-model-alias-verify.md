### Fixed

- `ade-self-session` successor readback accepted a configured `[model_tiers.model.*] alias` (for example `opus`) when Paseo reads back the concrete id (`claude-opus-5-5`), so `finish` no longer blocked a correctly placed quota-rerouted successor; unknown aliases, other providers, other concrete ids and unreadable tiers config still failed closed, and new handoff records carried `resolved_model`. (#1080)
