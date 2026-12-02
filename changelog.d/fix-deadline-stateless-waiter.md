### Fixed

- Retired `SIGKILL`ed stateless waiters (`gh-pr-wait`, `load-watch admit --wait`) as `abandoned` instead of `lost` when both the waiter group and its `deadline run` registrar are gone before `done`, preventing false checkpoint-recovery alerts after TUI task cancellations (#1199).
