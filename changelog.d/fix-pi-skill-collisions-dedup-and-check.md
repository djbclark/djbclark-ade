### Fixed
- Added safe byte-verified deduplication of the redundant `~/.pi/agent/skills/chrome-use` copy left by `chrome-use upgrade` in `libexec/ade-updates.d/60-other-agent-clis`, and added `pi_collision_step` to `bin/skill-everywhere` (`--all` check/link modes) to flag any skill present with distinct `SKILL.md` realpaths in both `~/.pi/agent/skills` and `~/.agents/skills` (#1091).
