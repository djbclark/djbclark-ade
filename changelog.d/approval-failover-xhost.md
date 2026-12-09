### Added

- Added `xhost_offline_roles.py`, an offline role adapter for every synthetic scenario action. It exercises the ledger, witness writer, and idempotent sink with in-memory voters and modeled partitions, reply loss, revocation, restore, and cleanup; it starts no services and opens no sockets. Added end-to-end offline scenario coverage. The separately recorded Linux container probe remains process-lifecycle evidence only; the multi-host run stays parked. (#PR)
- `experiments/approval-failover/xhost/xhost_controller.py`: added local Linux fixture role-process startup with executable hash pins, owned process records, partial-start rollback, loopback port cleanup checks, and fail-closed fixture-root removal; recorded a focused Linux procps lifecycle probe (#PR)
