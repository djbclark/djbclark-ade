### Added
- `bin/ref`: accept optional `--turn TURN_ID` / `REF_TURN_ID` 5th `<turn_id>` column in `issued.log` and surface bound turns in `ref lookup`, keeping 2-, 3-, and 4-column rows backward-compatible with Better Paseo's adopted-ref binding rows (#1208)
- `plugins/ade-yolo`: inject `env.ADE_REF_BOT` (`CLAUDE`/`CODEX`/`ANTIGRAVITY`/`PI`/`OPENCODE`/`HERMES`/etc.) on interactive `agent.open.before` while strictly opting out Herald, Better Paseo helpers, child agents, and background sessions (#1208)
- `config/ade.toml`, `config/forks.toml`: register the `frdminc/better-paseo` fork (`6b718d4a`, upstream `RoundRedDot/better-paseo#86`) for Turn Reference IDs (#1208)
