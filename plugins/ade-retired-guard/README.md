# `ade-retired-guard` — Paseo server plugin

Server-side defense-in-depth for [Issue #1160](https://github.com/djbclark/djbclark-ade/issues/1160)
(`docs/archived-send-guard.md`).

## Why this plugin exists

Shell callers (`paseo send`) pass through `libexec/agent-bin/paseo` (`bin/ade_send_guard.py`), which
redirects or refuses sends to retired predecessors. However, in-process MCP callers such as
`mcp__paseo__send_agent_prompt` inside Pi `codemode` talk directly to the Paseo daemon and bypass
shell shims (`73b8930b` resurrection incident, 2026-12-01; upstream discussion
[getpaseo/paseo#11631](https://github.com/getpaseo/paseo/discussions/11631)).

In Paseo's server lifecycle (`packages/plugin/src/server/lifecycle.ts`), `agent.open.before` runs
inside `ensureAgentLoaded` with `request.purpose` and `request.labels`. Throwing inside
`agent.open.before` when `request.purpose === "interactive"` and `ade.retired` is positive
(`1`/`true`/`yes`) causes `sendPreparedPromptToAgent` (`agent-prompt.ts`) to catch the error and
**automatically roll back `archivedAt`** via `archiveSnapshot(agentId, archivedAtToRestore)` before
rethrowing — blocking MCP, WebSocket, and CLI resurrections at the daemon boundary.

## Behaviour

1. **Blocked:** `agent.open.before` with `purpose === "interactive"`, `reason !== "create"`, and
   explicit positive `ade.retired` (`"1"`, `"true"`, `"yes"`, `true`, or `1`). Bare `ade.retired_to`
   or display titles (`RETIRED ...`) are never treated as retirement proof.
2. **Allowed:**
   - `purpose !== "interactive"` (including `purpose === "history"` read-only transcript viewing)
   - `reason === "create"`
   - agents without positive `ade.retired`
3. **Operator escape hatch:**
   - Clear the label (`paseo agent update <id> --label ade.retired=0`), or
   - Set `ADE_ALLOW_RETIRED_OPEN=<exact-full-lowercase-uuid>` in the daemon environment.

## Installation (operator-approved only)

This PR adds the plugin source and offline tests only; it does **not** install into `~/.paseo` or
restart the live Paseo daemon (`AGENTS.md` orders 11 & 12). When ready to activate:

```bash
paseo plugin install ~/src/djbclark-ade/plugins/ade-retired-guard
```
