### Changed

- `load-watch ci route` never answers `local bypass`, requires at least `2` recorded hosted failures/cancellations before opening `local 16`, and withholds the macOS fallback (`wait denied`, `wait load`, or `wait pressure`) on `local_allowed = false` jobs, hosted-only branches/tags, detached HEADs, fork-tracking remotes, high load, or unreadable/refused memory gates (#1168)
- WarpBuild rates come from the public price list (macOS 26 6x at USD 0.08/min, Ubuntu x64 4x at USD 0.008/min) and each hosted OS version maps to its own SKU (#1168)

### Added

- CI capacity fallback: shared runner-pool cooldown (`record --runner-label`), optional host signals (`host-signals`), app-closure savings estimates from gui-hog history (`app-savings`) (#1168)
- Repo opt-in trusted dispatch contract `ade-ci-fallback-dispatch/v1`: `dispatch-plan --job [--source-sha]` and `docs/ci-runners.md` section G; opted in: three `frdminc/sudo-secretspec` workflows, whose `lifecycle` job is `local_allowed = false` (refused by `decide` and `ci route`) (#1168)
- `gh-pr-wait`: a job that never got a runner is `infra_not_acquired` after one automatic rerun; a timeout with only queued checks is `timeout_queued_runner_capacity`; queued runs of superseded PR heads are cancelled, never started work (djbclark and frdminc repositories) (#1168)
