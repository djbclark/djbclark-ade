### Changed

- `claude/hooks/ref_integrity_gate.py`, `docs/ref-labels.md`, `AGENTS.md`: exempted Paseo Herald plugin helper agents (`herald.role` structured label or exact `"Herald summary"` title) from `SessionStart`/`UserPromptSubmit` Ref reminders and `Stop` Ref enforcement so spoken Herald summaries never have a `Ref:` line read out loud (operator directive 2026-11-28). (#1037)
