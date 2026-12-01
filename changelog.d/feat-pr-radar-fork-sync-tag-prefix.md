### Added

- `config/ade.toml`, `config/forks.toml`, `bin/ade_forks.py`, and `bin/ade_fork_sync.py`: point `paseo-plugin-pr-radar` at canonical fork `git:frdminc/paseo-plugins-omercnet:pr-radar`, and add validated optional `tag_prefix` (`"pr-radar-v"`) so `ade-fork-sync` filters monorepo releases by component prefix instead of blindly tracking `/releases/latest`. (#1122)
