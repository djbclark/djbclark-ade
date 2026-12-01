# post-edit-check

Status as of 2026-11-09 (issue #284 item 3; Codex template wired). `bin/post-edit-check` is a PostToolUse check: after an
agent edits a file, it runs one fast, narrow syntax check on that file and says nothing unless something is broken.

## What it checks

| File | Check |
|---|---|
| `.py`, or a python shebang | `ruff check --isolated --no-cache --select E9,F63,F7,F82 --output-format concise` if ruff is on PATH, else an in-memory `compile()` (no `.pyc`). The `compile()` fallback reports only when the python running the hook is 3.10 or newer (macOS `/usr/bin/python3` is 3.9 and could false-flag newer syntax such as `match`); on older ones it is skipped |
| `.sh`, `.bash`, or an sh/bash shebang | `bash -n` |
| `.json` | `jq empty` if jq is on PATH, else `json.load`. JSONC-capable files are skipped (comments and trailing commas are valid there): `*.jsonc`, `tsconfig*.json`, `jsconfig*.json`, anything under a `.vscode/` directory, `devcontainer.json`, `.devcontainer.json` |
| `.toml` | `tomllib` (skipped on Python older than 3.11) |
| `*.tmpl`, other types, missing or deleted files, files over 2 MB | skipped |

The ruff select list is deliberately narrow (syntax errors, undefined names, invalid `%`-format and `is` literals), so problems already
in a file never nag on every edit.

Usage: `post-edit-check [--hook] [--budget SECONDS] [FILE...]`. `--hook` reads the PostToolUse JSON on stdin: `tool_input.file_path`
(Claude Write, Edit, MultiEdit) plus Codex `apply_patch` headers (`*** Add File:`, `*** Update File:`, `*** Move to:`) found in any string of
`tool_input`; relative paths resolve against the payload `cwd`. Exit codes: 0 clean, skipped or out of budget (and unreadable stdin in hook
mode); 2 problems (up to 40 lines on stderr); 64 usage error (CLI mode). Every subprocess gets the time left in the budget (default 1.5 s) as
its timeout; running out of budget is silent and exits 0.

## Why it never runs tests

Tests and type checkers are slow and heavy, and a hook fires after every edit. `bg_test_gate` exists because unslotted test runs drove the
machine load to 180-220. This hook is a syntax gate only; tests go through `bg bin/pytest` and the gate.

## Registration

Claude Code (`PostToolUse`, matcher `Write|Edit|MultiEdit`):

```
"$HOME"/ops/site-private/bin/hook-deadline 2 <path>/bin/post-edit-check --hook
```

with `timeout` 20. Claude reads stderr when a hook exits 2 and shows it to the model.

**`hook-deadline` exit 2 (verified 2026-11-09, re-probed 2026-11-10; queue Carried #1 residual):** the wrapper lives
outside this repo (canonical source: [site-djbclark `bin/hook-deadline`](https://github.com/djbclark/site-djbclark/blob/master/bin/hook-deadline);
the Claude template still points at `$HOME/ops/site-private/bin/hook-deadline`). Its contract (`finished in time: same
stdout, same exit code as the command`; deadline hit → exit 0 with no output) and live runs of that script both confirm
exit 2 is forwarded: `hook-deadline 2 sh -c 'echo problem >&2; exit 2'` → rc=2 with stderr inherited; a deadline hit
(`0.3s` + `sleep 2; exit 2`) → rc=0, empty stdout. The 2026-11-04 open question is closed — a broken `.py` edit behind
this wrapper is not silent. No code change in this repo: behavior was already correct.

Codex (`agents/codex/config.toml.tmpl`, 2026-11-09): `PostToolUse` matcher `Edit|Write|apply_patch` runs
`{{ .home }}/src/djbclark-ade/bin/post-edit-check --hook` with `timeout` 20 (no `hook-deadline` wrapper: Codex's own
timeout bounds the hook, and the exit-2 passthrough question above stays Claude-only until verified). Codex shows
stderr on exit 2. Applying that template into live `~/.codex/config.toml` needs the operator's yes (order 11); after
apply, trust the new handlers in `/hooks`. OpenCode wiring is skipped (archived/retired transport). The Codex
patch-header parsing was already in the script, so this was a config change only.

## CI counterpart: `bin/ade-lint` (2026-12-01)

`bin/post-edit-check` fires at edit time, for Claude and Codex only, and checks one file. It is unchanged. The CI counterpart is
`bin/ade-lint` ([lint-gate.md](lint-gate.md): the repo-agnostic dispatcher), run by the `context-policy` job in
`.github/workflows/test.yml` as `uv run --with ruff python bin/ade-lint` (ruff unpinned). Its python check replaced the
`bin/py-lint` step.
It checks the whole repo and blocks a merge, so a bug that slips past a review and the tests still fails the build: `bin/ade_claims.py`
called an undefined `pointer_file(...)` inside `contextlib.suppress(Exception)`, the `NameError` was swallowed, and a ruff gate would have
caught it.

- **Files:** `git ls-files`, keeping `*.py` and extensionless files whose first line is a python shebang (most of `bin/`); symlinks and
  missing files are skipped. `bin/ade-lint --list` prints them and runs nothing (one discovery, in `lib/ade_lint/lang_python.py`).
- **Rules:** `ruff.toml` at the repo root, lint only, correctness only: `E9`, `F`, `B` (including `B007`, `B904`, `B905`, `B023`), `PLE`, `PLW1510` (every `subprocess.run` says `check=`) and
  `BLE001` (no blind `except Exception` without a stated reason). No formatter, no line length, no type checking, and no global `ignore`.
  Baseline: zero findings; keep it there, and fix a finding rather than widening the config. A suppression is a `# noqa: RULE - reason`
  (a blind catch at a hook, secret, approval, review-gate, git-guard or coordination boundary keeps its catch and names why in the noqa).
- **Per-file ignores (`ruff.toml`):** `F811` and `PLW1510` under every `tests/` directory, nested ones included (pytest fixture imports; tests assert on `returncode`), and `B905`
  in four files that must run on Apple's Python 3.9 (`strict=` needs 3.10). Everything else in the repo requires Python 3.11 or newer.
- **Still deferred:** type checking (evaluated, see queue item 135). The `check=False` sites that never read `returncode` were triaged on
  2026-12-01 (issue 1148): a new one needs a reason why an empty answer from a failed command is safe, or a `returncode` branch.
- **Locally:** `bin/ade-lint` is the gate (it never fixes). `bin/py-lint` is the alias for this repo with ruff's flags (both need
  `ruff` on PATH, else they run `uvx ruff`; exit 3 when neither exists). Extra `bin/py-lint` arguments go to `ruff check`,
  so `bin/py-lint --fix` works. It pins the repo's `ruff.toml` unless `--config` names a config file; an inline
  `--config KEY=VALUE` override is added on top of it. Its exit code is ruff's own.
