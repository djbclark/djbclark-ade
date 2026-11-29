### Fixed

- `ade_paseo_client.PaseoClient.get_agent_activity` now falls back from `/mcp/agents` HTTP 401 to authenticated `/ws` `fetch_agent_timeline_request` when `<PASEO_HOME>/local-credential` is used with `daemon.auth.password` enabled, and `ade_self_session.finish()` records `recoverable: true` + the exact `ade-transcript-capture` recovery command on capture errors. (#1060)
- `ade-self-session handoff` adds repeatable `--worktree PATH` pre-handoff claim auditing (refusing live owner conflicts before creation and re-checking `intended_worktrees_status` in `finish`) and clarifies non-Git-parent unclaimed worktree recovery vs conflict stop across prompts, `docs/self-session.md`, and `skills/self-handoff/SKILL.md`. (#1060)
