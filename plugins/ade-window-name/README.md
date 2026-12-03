# ade-window-name (Paseo plugin)

Names default Paseo workspaces `LEAD <repo>`, `WORKERS <repo>`, or
`OTHER <repo>` from structured labels and cwd. Dedicated home watcher
workspaces use `WATCH all` and are pinned. See the
[workspace layout](../../docs/workspace-layout.md).

| Hook | Behavior |
|---|---|
| `agent.open.before` | On watcher creation, checks that the chosen workspace is empty and its cwd is home. Use `paseo run --new-workspace local --cwd "$HOME" --label ade.role=watch-all --title "WATCH all (topic)" …`. |
| `agent.create.after` | Asks `bin/ade_ws_autoname.py` for the first agent's workspace title and applies the result. Repository windows can be named before a tab title exists. |
| `agent.turn.after` | Retries transient failures. Settled workspaces are remembered. |

The plugin leaves custom and user-locked titles alone and rechecks the
title just before writing. A watcher with a custom title is still pinned.
The daemon's `title_locked` response protects a concurrent user rename on
hosts that support it. Older hosts can still accept a rename between the
last read and the write. The plugin skips ordinary home-directory
workspaces and launches that `ade-worker-run` names itself.

Placement is part of the launch request. Paseo resolves the workspace
before it opens the agent, and its lifecycle hooks cannot reassign a
running agent to another workspace. Use a new local workspace for each
watcher launch. The hook validates the request and pins after creation.

One naming notification runs at a time per workspace. The 25-second
budget aborts the Python child and prevents further daemon calls from the
abandoned handler.

## Install and configuration

`paseo plugin install /absolute/path/to/djbclark-ade/plugins/ade-window-name` (a plugin reload is enough; no daemon restart).
Dry run: `ADE_WINDOW_NAME_DRY_RUN=1` in the daemon's environment logs `would-rename` and renames nothing. `ADE_WS_AUTONAME_PY`
and `ADE_PYTHON` override the decision script and the interpreter (default: `<plugin dir>/../../bin/ade_ws_autoname.py`, `python3`).
Logs: `paseo plugin logs ade-window-name`, one line per event with `outcome` `renamed`, `would-rename`, `skip` (with `reason`) or `error`.

## Tests

`node --test server/name-lib.test.mjs` (also run by `tests/test_ade_ws_autoname.py`, with the decision script's own tests).


## Immutable snapshot source binding

Native `PluginServerContext.sourceDirectory` binds helpers to that exact source
before hooks register, including ordinary writable checkout installations. Only
literal `context.managedSource === true` enables sealed snapshot checks; the
native manager derives this informational field from its protected enrollment
and activation state. It grants no execution permission. The managed snapshot
root, directories and helper files must be canonical, symlink-free and read-only. No managed
ancestor search, config lookup, mutable checkout fallback or caller helper/tool
overrides are accepted. External Python/Git/Node/shell identities still require
protected evaluator evidence; this path check alone is not qualification.

Legacy hosts without sourceDirectory retain lazy registration/ESM/home resolution
for unmanaged compatibility. Hosts without managedSource also remain unmanaged;
that compatibility path never qualifies a managed snapshot. Malformed classification
or a managed classification without its source directory is refused.
