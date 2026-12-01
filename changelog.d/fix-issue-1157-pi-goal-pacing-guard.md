### Fixed

- **Pi goal continuation pacing guard & launch defaults:** enrolled `pi-goal` (`Michaelliv/pi-goal#19`, `djbclark/pi-goal` branch `pace-continuations`) in `config/forks.toml` and `config/fork-picks.toml`, added version-aware `npm:pi-goal` fork protection and `continuation-pacing.ts` verification in `libexec/ade-updates.d/20-pi-extensions`, and injected default `PI_GOAL_MIN_INTERVAL_MS=30000`, `PI_GOAL_MAX_INTERVAL_MS=1800000`, and `PI_GOAL_MAX_IDLE_CONTINUATIONS=5` env flags on Pi launches in `bin/ade-worker-run` (#1157).
