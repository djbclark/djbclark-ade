### Added

- Added `bin/ade-repo-preflight`, a read-only repository maintenance and security-posture check (permissions, private vulnerability reporting and `SECURITY.md`, branch rules, environments, releases and tags, GitHub Actions hardening, optional `zizmor`), with exit codes 0, 1, 2 and 3 (#1152)
- Added `ade-repo-preflight --adb-target`, which resolves one Android device serial or refuses, and a scan for bare `adb` device commands (#1152)

### Changed

- Changed `review-bot-findings` and `ade-merge-ready` to report a quota-skipped, skipped or neutral reviewer bot as `quota_skipped` or `no_review` (never a completed review), without blocking a merge (#1152)
