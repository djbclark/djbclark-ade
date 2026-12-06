### Added

- Updated `docs/orchestration-practices.md` §5a.10 route ladder (Rung 3a `ade-cloud-inbox` over `ade-nats-cloud` WSS ahead of Rung 3b `ade-cloud-relay --signed`), mapped S9 cloud waits into `docs/wait-kinds.md` (`peer-ack` and `infra`), and added read-only SQLite detectors (`cloud-inbox-unacked`, `sign-verify-failed-repeat`) plus NKey seed scrubbing to `bin/ade_selfeval.py` (#PR).
