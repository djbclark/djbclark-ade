### Added
- Added `bin/instruction_digest.py` and `bin/instruction-lint --digest [--root DIR] [--no-home] [--json]` to compute a deterministic per-file and combined SHA-256 digest over active home and repository instruction files (deduplicated by `realpath`, stable across worktrees), and recorded `instruction_digest` on every `bin/ade-self-session handoff` record (#1109).
