### Changed

- `claude/hooks/ref_integrity_gate.py`, `docs/ref-labels.md`, `AGENTS.md`: exempted Paseo Herald plugin summarizer helpers (`herald.role=summarizer`, or exact `"Herald summary"` title with `paseo.parent-agent-id` when `herald.role` is absent, verified without following symlinks under `$PASEO_HOME/agents`) from `SessionStart`/`UserPromptSubmit` Ref reminders and `Stop` Ref enforcement so the hook does not remind or force Herald's helper to emit a `Ref:` line (operator directive 2026-11-28; filtering parent-message Refs before speech lives in the Herald plugin). (#1037)
