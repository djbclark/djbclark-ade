### Fixed
- With two Claude subscriptions behind one aiuse `pool_id` (a $200 Max 20x and a $20 Pro), `route_agent` no longer lets the other account's reading set the `claude` pool: only cswap's active account (`~/.claude-swap-backup/sequence.json`, or `ROUTE_AGENT_CLAUDE_ACTIVE_ACCOUNT`) funds a default launch, the rest are listed as `other_accounts`; an unknown active account keeps the old fail-closed fold (`bin/route_agent.py`, `tests/test_two_claude_accounts.py`) (#PR).

### Changed
- `bin/quota_nudge.py` wrap-up lines are per account: derived from aiuse's price-scaled `floor_percent` (`config/quota-advisory.toml` `critical_floor_multiple` / `conserve_floor_multiple`: Max 5/15, Pro 20/60 percent left), with the global 10/30 as the fallback and an explicit `[pools.ID]` override still winning; the reminder names the account, binding window and lines (`docs/quota-advisory.md`, `docs/model-routing.md`, `skills/model-routing/SKILL.md`) (#PR).
