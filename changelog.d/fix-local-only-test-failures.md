### Fixed

- Tests that failed on a local macOS run and passed in Linux CI (issue 1163): `tests/test_ade_coord_wake.py` no longer reads the caller's `PASEO_AGENT_ID` (and now tests the reconcile owner check itself); `tests/test_transcript_capture.py` no longer swaps a second copy of the self-session modules into `sys.modules`, which broke ten later tests in a combined run; the `tests/test_bash_habits_gate.py` linearity guards bound CPU time with retries, with the hook's wall-clock budget raised out of the way, instead of wall-clock time (#1181)
