### Fixed

- `bin/ade_self_session.py`: best-effort rename dead/superseded unacknowledged successor tabs to `ABANDONED <name> (never accepted)` when `reconcile` marks `successor-archived` or `handoff` supersedes an unacknowledged `successor-archived`/`retry-ready` successor (avoiding double-prefixing, scrubbing control characters, bounding to 200 UTF-16 units, and checking `Archived: true` preservation) (#1118)
