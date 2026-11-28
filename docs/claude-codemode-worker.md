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
    [--claude-bin claude] [--paseo-bin paseo]
```

| Flag | Meaning |
|---|---|
| `--cwd` | directory the session works in |
| `--brief` | file the session is told to read; its text is never typed or put in argv |
| `--report` | file the session writes; a `STATUS: working` stub may exist, a finished report may not |
| `--model` | default `claude-sonnet-5-5` |
| `--mode` | `paseo` (default): a visible Paseo terminal (`paseo terminal create/send-keys/capture/kill`); `pty`: a private pseudo-terminal, no Paseo needed |
| `--code-mode` | `on` (default) sets the variable to `1`, `off` to `0` |
| `--name` | Paseo terminal name (default `codemode-worker <8 hex of the session id>`) |
| `--timeout` | seconds for the whole run (default 3600; must be a positive finite number) |
| `--json` | print the result JSON on stdout |
| `--claude-bin`, `--paseo-bin` | the executables: a name looked up on `PATH`, or a path (tests inject fakes this way) |

The session is started as `claude --model M --session-id <uuid4> --dangerously-skip-permissions "<prompt>"` with every
`CLAUDE*` and `PASEO_AGENT_*` variable and `PASEO_WORKSPACE_ID` removed; `CLAUDE_CODE_ENTRYPOINT` is never set. In
paseo mode the terminal inherits the daemon's environment, so a mode-0700 launcher in a private temp directory does the
cleaning and `exec`s claude; only the launcher's path is typed.

Run it in the background from an agent (it blocks until the worker ends).

### Done rule

All of these, unchanged for 8 s:

1. the report exists, differs from what was there at launch, and either its first line starts with `BLOCKED:` or its
   last non-empty line is `DONE`;
2. the session transcript (`~/.claude/projects/*/<session id>.jsonl`) ends, among its assistant and user records, with
   an assistant record whose `stop_reason` is `end_turn`.

Then `/exit`, an 8 s grace, and a kill (`paseo terminal kill`, or close the pty, SIGTERM, SIGKILL). Every wait is
bounded. A SIGTERM, SIGHUP or SIGINT to the tool ends the worker too and records `error`.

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
| 2 | usage: nothing launched, nothing written (bad path or timeout, or `--report` already finished) |
| 3 | blocked |
| 4 | claude exited before the done rule held |
| 124 | timeout |

## Safety

- The session runs with `--dangerously-skip-permissions`, and the tool **accepts the folder-trust dialog** (and the
  bypass-permissions confirmation) on the caller's behalf. Claude Code remembers that trust for the directory, and the
  directory's own settings, hooks and instructions then apply. Point it only at a repository you trust, and give it only
  a brief you trust: never an outside contributor's checkout.
- Dialogs are matched on their specific text with "No, exit" highlighted, and only before the session has a transcript,
  so model output that quotes a dialog never causes a keystroke. Any other dialog is left alone and the run ends at its
  timeout; `screen_tail` shows it.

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
- A caller killed with SIGKILL cannot clean up: find the terminal by its name in `paseo terminal ls --all --json`.
- `pty` mode answers only the cursor-position and device-attribute queries.
