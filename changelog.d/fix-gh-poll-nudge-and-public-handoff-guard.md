### Added

- **Sub-60 s `gh` CI polling-loop nudge (`claude/hooks/bash_habits_gate.py`)**: Warn via `additionalContext` when a shell loop (`while`/`until`/`for`) polls `gh run list`/`gh run view`/`gh pr checks`/`gh pr view` with `sleep < 60` s, pointing leads to `gh-pr-wait` (Event Streams SSE), draft PRs for branch pushes without a PR yet, or `>= 60 s` intervals. (#1027)
- **Public-repo Tier 2 handoff guard (`bin/ade-self-session`, `bin/ade_self_session.py`, `skills/self-handoff/SKILL.md`)**: Refuse `--checkpoint` files inside `docs/handoffs/` of `PUBLIC` GitHub repos unless `--allow-public-checkpoint` is explicitly passed, and update `skills/self-handoff/SKILL.md` to check repository visibility and route public/unverified-visibility repos to `~/ops/site-private/memory/handoffs/<repo>/`. (#1027)

### Changed

- **GitHub Event Streams & no-PR branch-run guidance (`skills/fan-out/SKILL.md`, `skills/gh-event-streams/SKILL.md`)**: Added explicit lead CI-wait pointers in `fan-out` Section 4 (`Collect`) and documented the no-PR branch-push workflow-run options (open a draft PR + `gh-pr-wait`, or `>= 60 s` background polling) in `gh-event-streams`. (#1027)
