### Added
- `bin/ade-transcript-capture` (`bin/ade_transcript_capture.py`) and `ade_paseo_client.get_agent_activity`: deterministic local capture (`capture`, `batch`, `list`, `show`) of live or already-archived Paseo agent activity feeds into a private `0o700`/`0o600` store with atomic replacement and a no-downgrade guard, wired into `bin/ade-self-session finish` before predecessor archival (#PR)
