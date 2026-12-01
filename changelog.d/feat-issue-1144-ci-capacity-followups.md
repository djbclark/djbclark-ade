### Changed

- `load-watch ci route` never answers `local bypass`: the macOS CI fallback is withheld (`wait load` or `wait pressure`) when load is above 16 or the memory gates refuse or cannot be read, however many CI runs failed (#1144)
- WarpBuild rates come from the public price list (macOS 26 6x at USD 0.08/min, Ubuntu x64 4x at USD 0.008/min) and each hosted OS version maps to its own SKU (#1144)

### Added

- CI capacity fallback: shared runner-pool cooldown (`record --runner-label`), optional host signals (`host-signals`), app-closure savings estimates from gui-hog history (`app-savings`) (#1144)
- Repo opt-in trusted dispatch contract `ade-ci-fallback-dispatch/v1`: `dispatch-plan --job [--source-sha]` and `docs/ci-runners.md` section G; opted in: three `frdminc/sudo-secretspec` workflows, whose `lifecycle` job is `local_allowed = false` (refused by `decide` and `ci route`) (#1144)
- `gh-pr-wait`: a job that never got a runner is `infra_not_acquired` after one automatic rerun; a timeout with only queued checks is `timeout_queued_runner_capacity`; queued runs of superseded PR heads are cancelled, never started work (djbclark and frdminc repositories) (#1144)
