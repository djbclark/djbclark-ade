# `bin/claude-codemode-worker`: Claude Code Mode as a background worker

Added 2026-11-28 (operator ruling the same day). Facts about Claude Code below were verified on 2.1.332 on that date;
Code Mode is experimental, so re-check them on newer versions.

## Purpose

Claude Code's Code Mode (`CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1`, the `REPL` tool) is not available to Paseo Claude
agents here: they run with the entrypoint label `Paseo`, which Code Mode refuses, and a headless run that uses an
`sdk-*` label pays the faster 5-hour-window drain reported in anthropics/claude-code#97074. An interactive `claude`
(entrypoint `cli`) gets Code Mode. This tool lets another agent run one such session as a background worker: brief file
in, report file out.

It is not a routing target: `bin/route_agent.py` and the model-routing skill do not know about it.

## Usage

```
bin/claude-codemode-worker run --cwd DIR --brief FILE --report FILE
    [--model claude-sonnet-5-5] [--mode paseo|pty] [--code-mode on|off] [--name NAME] [--timeout 3600] [--json]
    [--accept-trust] [--permission-mode MODE] [--keep-env NAME]... [--claude-bin claude] [--paseo-bin paseo]
```

| Flag | Meaning |
|---|---|
| `--cwd` | git work-tree root the session works in (see Safety for what is refused) |
| `--accept-trust` | allow a directory Claude Code does not yet trust, and answer its trust dialog |
| `--permission-mode` | passed to `claude` in place of `--dangerously-skip-permissions` (a mode that asks can stall until the timeout) |
| `--keep-env NAME` | keep a variable the cleaning removes (repeatable); in paseo mode the terminal's own value, the caller's is not forwarded |
| `--brief` | file the session is told to read; its text is never typed or put in argv |
| `--report` | file the session writes; a `STATUS: working` stub may exist, a finished report may not |
| `--model` | default `claude-sonnet-5-5` |
| `--mode` | `paseo` (default): a visible Paseo terminal (`paseo terminal create/send-keys/capture/kill`); `pty`: a private pseudo-terminal, no Paseo needed |
| `--code-mode` | `on` (default) sets the variable to `1`, `off` to `0` |
| `--name` | Paseo terminal name (default `codemode-worker <session id>`, the full uuid) |
| `--timeout` | seconds for the whole run (default 3600; must be a positive finite number) |
| `--json` | print the result JSON on stdout |
| `--claude-bin`, `--paseo-bin` | the executables: a name looked up on `PATH`, or a path (tests inject fakes this way) |

The session is started as `claude --model M --session-id <uuid4> --dangerously-skip-permissions "<prompt>"` without
the variables `CLAUDE*`, `ANTHROPIC_*`, `CODEX_*`, `HERDR_*`, `ACP_*`, `OMP_*`, `PASEO_*` (`PASEO_HOME` included),
`TERM_SESSION_ID`, `ITERM_SESSION_ID`, `ADE_CLAIM_ID`, `ADE_COORD_ROLE`, `REF_AGENT`, `AGENT_ID` and
`CURSOR_CONVERSATION_ID`, so neither the caller's identity (its workspace claim included) nor an API key or base URL
reaches it. Two variables are then set: `PASEO_AGENT_ID` to the empty string, which stops the ADE tools recovering the
caller's id from an ancestor process, and `ACP_RUN_AGENT=1`, so the worker still counts as an agent for the ADE git
guard. `CLAUDE_CODE_ENTRYPOINT` is never set.

`--keep-env` refuses, with no override: every `CLAUDE*`, `ANTHROPIC_*`, `CODEX_*`, `HERDR_*`, `ACP_*`, `OMP_*`,
`PASEO_AGENT_*`, `PASEO_TERMINAL_*` and `PASEO_ACTIVITY_*` name (the last two families hold Paseo's terminal-activity
credentials), `PASEO_WORKSPACE_ID`, and every name in the list above from `TERM_SESSION_ID` on. That leaves the other
`PASEO_*` names, such as `PASEO_HOME`. Other variables, other secrets included, are inherited. In paseo mode the
terminal inherits the daemon's environment, so a mode-0700 launcher in a private temp directory does the cleaning; ` exec <launcher>` is typed (the leading space keeps
it out of history where the shell ignores space-prefixed lines), and the launcher execs claude as a process-group
leader. Because of `exec`, claude's exit closes the terminal (a
`TERMINAL_NOT_FOUND` from the final kill is expected).

Run it in the background from an agent (it blocks until the worker ends).

### Done rule

All of these, unchanged for 8 s:

1. the report exists, differs from what was there at launch, and either its first line starts with `BLOCKED:` or its
   last non-empty line is `DONE`;
2. the session transcript (`~/.claude/projects/*/<session id>.jsonl`) ends, among its assistant and user records, with
   an assistant record whose `stop_reason` is `end_turn`.

Then `/exit`, an 8 s grace, and a kill (`paseo terminal kill` or close the pty, then SIGTERM and SIGKILL to claude's
process group; paseo mode first checks the pid still has the recorded start time and command name). `/exit` is typed
only once a transcript exists. No transcript 60 s after launch is an error. Every wait is bounded. A SIGTERM, SIGHUP or SIGINT to the tool ends the worker too and records `error`.

### Result

Written to `<report>.worker.json` (any older one is removed at launch, so its presence means this run finished), and
printed with `--json`.

| Field | Meaning |
|---|---|
| `status` | `done`, `blocked`, `timeout`, `exited` or `error` |
| `session_id`, `transcript` | the Claude session and its transcript path (`null` if none was created) |
| `terminal_id` | Paseo terminal id (`null` in pty mode) |
| `wall_seconds` | wall time of the run |
| `code_mode_active` | true when the transcript has a `repl-mode` record or a `REPL` tool call |
| `mode`, `code_mode`, `model`, `cwd`, `report` | the request |
| `error`, `screen_tail`, `cleanup_error` | only when relevant: why it failed, the end of the screen on a non-`done` run, a terminal or process that may be left |

**Check `code_mode_active`.** Claude Code can refuse Code Mode silently; the run still succeeds, as an ordinary session.

| Exit | Meaning |
|---|---|
| 0 | done |
| 1 | error |
| 2 | usage: nothing launched, nothing written (bad or refused argument, untrusted `--cwd`, or `--report` already finished) |
| 3 | blocked |
| 4 | claude exited before the done rule held |
| 124 | timeout |

## Safety

- The session runs with `--dangerously-skip-permissions`: the brief is code you are executing. Never point it at an
  outside contributor's checkout.
- **Folder trust.** The tool reads (never writes) `~/.claude.json`. Unless `--cwd` or a folder above it is already
  trusted there, it exits 2 without `--accept-trust`, and without that flag it never answers a trust dialog. Accepting
  makes Claude Code record trust **for that directory and every folder below it**, permanently, for your own later
  sessions too; their settings, hooks and MCP servers then apply.
- Always refused, flag or not: `/`, the home directory or an ancestor of it, `/tmp`, `/private/tmp`, `$TMPDIR`, and
  anything that is not a git work-tree root (a linked worktree counts).
- The **bypass-permissions confirmation** is answered without a flag. Accepting it is a global setting
  (`skipDangerousModePermissionPrompt`): it does not appear again in any session.
- In paseo mode only the screen below the typed ` exec` line is matched, not the shell prompt above it.
- A startup screen with any trust-dialog wording is never treated as another dialog; without `--accept-trust` it ends
  the run. The bypass confirmation is matched only on its full warning title and sentence.
- Dialogs are matched on their specific text with "No, exit" highlighted, only before the session has a transcript,
  before the input prompt shows, and within 60 s of launch, so quoted dialog text never causes a keystroke. Any other
  dialog is left alone and the run ends as an error; `screen_tail` shows it.

## Gating facts (Claude Code 2.1.332)

- Interactive sessions need entrypoint `cli` and the variable in the environment.
- Headless sessions (`sdk-cli`, `sdk-ts`, `sdk-py`) need the variable in the `env` block of `--settings` instead.
- Refusals read in the binary include `entrypoint`, `unattended` (teammate, remote control, bridge reattach and the
  harness's own unattended check), `no_bash`, `provider` and `tools`.

## Benchmark verdict (2026-11-28): no measured saving

5 pairs, Sonnet 5.5, interactive TUI, one 6-file edit-and-test task, 5/5 tests passing in both arms. Medians, Code Mode
on against off: input tokens 258k against 316k (-18%), output 6.5k against 4.7k, API-price cost $0.34 against $0.31
(+10%), wall time 67 s against 43 s (about +50%), 6 requests each. The off arm already batched its work into a few
`Bash` calls, so there were few round trips to save.

Data, driver and fixture:
`~/.local/state/agent-reports/1c1c1b6b-827a-4879-9b6a-6ca8bc04bee2/code-mode-benchmark-20261128/`.

## Known limits

- One task benchmarked; nothing here says Code Mode helps or hurts on larger or read-heavy work.
- Because of the `unattended` gate it must stay a real interactive session: do not turn it into `claude -p`, an agent
  teammate or a remote-controlled session.
- It depends on the TUI's dialog text, transcript format and `/exit`; a Claude Code update can break any of them.
- Paseo mode needs a daemon on the same machine (the launcher and its pid file are local).
- `paseo terminal create --cwd DIR` opens a workspace for `DIR`: a directory with none gets a new one, which stays
  after the terminal is killed (`paseo workspace archive <id>` removes it).
- The daemon may create a terminal even if `paseo terminal create` is cut off, exits nonzero, or returns invalid UTF-8
  or no usable id. For a generated name, teardown lists the terminals and kills the single exact match for
  `codemode-worker <session id>`. `cleanup_error` says the terminal may exist when there is no unique match or when
  listing or killing fails. With `--name`, teardown reports the possible leftover without listing or killing terminals.
- Teardown signals claude's process group. A descendant that moved to its own group (a background task, some
  servers) can survive.
- A caller killed with SIGKILL cannot clean up: find the terminal by its name in `paseo terminal ls --all --json`.
- `pty` mode answers only the cursor-position and device-attribute queries.
