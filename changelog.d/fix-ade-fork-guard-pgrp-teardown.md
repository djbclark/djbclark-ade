### Fixed

- Fixed `bin/ade_fork_guard.py` and `bin/ade-tool-updates` process-group timeout teardown to wait for all process-group members to exit and escalate to group `SIGKILL` when descendants survive after the leader exits, resolving the intermittent `test_run_safe_timeout_kills_descendant_process_group` Linux CI flake (#1049)
