### Added

- Added `bin/jules-cloud` and unit tests (`tests/test_jules_cloud.py`) for Google Jules Cloud Agents (`jules.googleapis.com/v1alpha`): `launch` (with auto-PR creation disabled), `status`, `activities`, `followup` (`:sendMessage`), `approve-plan` (`:approvePlan`), `list`, and `sources`, enforcing `sudo-secretspec` `JULES_API_KEY` re-exec, `_NoRedirect`, unredirected `X-Goog-Api-Key`, and strict repo/session ID validation (#1357)
- Extended `bin/cursor-cloud` and `tests/test_cursor_cloud.py` with v1 lifecycle verbs `stop` (`POST /v1/agents/{id}/runs/{runId}/cancel`), `archive` (`POST /v1/agents/{id}/archive`), and `--yes`-guarded `delete` (`DELETE /v1/agents/{id}`), plus strict path-segment ID validation (#1357)
