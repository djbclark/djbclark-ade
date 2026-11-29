### Fixed

- `ade-self-session` successor readback now accepts a configured `[model_tiers.model.*] alias` (for example `opus`) when Paseo reads back the concrete id (`claude-opus-5-5`), so `finish` no longer blocks a correctly placed quota-rerouted successor; unknown aliases, other providers, other concrete ids and unreadable tiers config still fail closed, and new handoff records carry `resolved_model`. (#PR)
