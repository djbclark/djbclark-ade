### Changed

- `ade update` pins every live per-model `autoCompactWindow` of `"auto"` (Claude Code's ~400k window, which beat the 300k top-level setting) to the template's 300000; a numeric per-model value is never replaced. (#1301)

### Added

- `bin/ade-context-window-exception`: an operator-approved, per-session exception path for a larger compaction window (request, grant with the operator's quoted yes and how it was applied, revoke, list) on an append-only ledger; `context_size_nudge.py` and `bin/context-watch` honour an active `launch-flag` grant (`env` for context-watch only; `autocompact` is record-only) through a fail-safe ledger reader, and the first hard-tier nudge prints the request command. (#1301)
