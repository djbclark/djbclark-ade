### Fixed
- `ade-install` doctor, plan and apply now honour a component's `platforms`: a component whose list excludes this OS is no longer expected, probed or planned there, so the chosen mac-only `rex`, `rex-server` and `antigravity-cli` rows no longer fail `doctor` on Linux (#1300).

### Added
- Added the `rex` skill (`skills/rex`, the stub `rex skill setup` writes, now linked into every TUI by `bin/skill-everywhere`) and the `rex` (Rex.app client plus `rex` CLI via the `rex-app` cask) and `rex-server` (local server, and `rex server install` for Linux hosts) install catalog components (#1300).
