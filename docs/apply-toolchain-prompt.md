# Applying the ADE toolchain

The [original toolchain prompt](history/apply-toolchain-prompt.md) is archived.
For the current workflow, see the [ADE operating guide](../AGENTS.md).

Keep Reality Fabricator out of default MCP and Pi configurations. When the
operator requests it for a task, use the
[task-only MCP setup](mcp-servers.md#reality-fabricator-on-demand-added-2026-11-25) or the
[explicit Pi launch](pi-services.md#veniceai-and-reality-fabricator-manual-access-2026-11-25).
Both resolve their credential at runtime through `sudo-secretspec`.

## Goal support across hosts (added 2026-11-29)

Enable native `/goal` support on every ADE host (`bigmac`, `vps-hub`, etc.) so
Pi and Codex sessions preserve goal state consistently alongside Paseo:

- **Pi (`npm:pi-goal`):** install the latest `npm:pi-goal` extension via
  `pi install npm:pi-goal` (MIT, zero dependencies; registers `/goal` and
  `create_goal` / `get_goal` / `update_goal`, stores state as
  `customType: "pi-goal"` in Pi's session `.jsonl`, runs its own native
  `agent_end` continuation loop, and is compatible with Paseo's internal
  `pi-goal-x` timeline mapper). Do not pin a version.
- **Codex (`[features] goals = true`):** ensure `goals = true` is set under
  `[features]` in `~/.codex/config.toml` so standalone and Herdr Codex sessions
  (not only Paseo launches passing `--enable goals`) expose `/goal`.
