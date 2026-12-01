### Added

- `skills/ade/` (`/ade`): one entry point for djbclark-ade itself, with `find` (look up an existing tool with `bin/tool-find` and route to the specialist skills), `update` (the full `ade-update` procedure, folded in), `onboard <repo>` (an idempotent checklist in `skills/ade/references/onboard.md`, loaded only for onboarding) and `doctor` (read-only health and drift checks); `tests/test_ade_skill.py` checks every documented `bin/` command and flag against the real scripts. (#1133)

### Changed

- `skills/ade-update/` is now a deprecated thin alias forwarding verbatim to `/ade update`, so `/ade-update` keeps working. (#1133)
