### Added

- Added modular fork-safe updater `bin/ade-tool-updates` with `libexec/ade-updates.d/` drop-ins (`10-npm-agents`, `20-pi-extensions`, `30-paseo-plugins`, `40-claude-plugins`, `50-codex`, `60-other-agent-clis`), shared `bin/ade_fork_guard.py` reading `config/forks.toml`, `ade-sched` plist `config/launchd/com.djbclark.ade-tool-updates.plist`, `BIN_LINKS` entry in `bin/ade-update`, and docs in `docs/ade-tool-updates.md` (#1033).
