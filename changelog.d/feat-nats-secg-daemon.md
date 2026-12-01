### Added
- Replace per-role 30s subprocess polling with single `flock`-locked `lib/ade-coord/daemon.js` NATS daemon supervised by `plugins/ade-coord`, `coord.sock` local IPC, pinned `sudo-secretspec get --machine` in-memory auth, `O(K)` JetStream `subjectMap` inbox/operation queries, and Section G architecture/packaging notes (#1128).
