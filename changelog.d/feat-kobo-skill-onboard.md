### Added

- Added the `kobo` skill (`skills/kobo/`) for Rakuten Kobo e-reader development, USB/SSH/Tailscale developer onboarding, e-ink web UIs, and Paseo picklist integration (#1193).

### Changed

- Updated `/ade onboard` (`skills/ade/references/onboard.md`) to handle greenfield remote-less repositories, non-Android hardware `qa/` harnesses, and the `docs/paseo-workspace-setup.md` guardrails (#1193).

### Fixed

- Scoped `ade-git-guard` (`bin/ade_claims.py`) remote-less repository branch lookups (`claims_for_workspace_branch`) by verified common git dir so unrelated active `main` claims no longer block greenfield local commits while keeping config errors and orphan empty-origin claims fail-closed (#1193).
