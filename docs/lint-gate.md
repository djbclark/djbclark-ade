# Lint gate: `bin/ade-lint`

Status 2026-12-01: the dispatcher and the python module (slice D0). Other languages are queued in [queue.md](queue.md).

`bin/ade-lint` is one correctness-only lint gate for any git repo. It lints the tracked files of each language it knows,
with the repo's own linter config where there is one and a shipped default where there is none. It is not a style,
formatting or type check. This repo runs it in the `context-policy` job of `.github/workflows/test.yml`.

## Run it

```sh
ade-lint                      # the git repo holding the current directory
ade-lint --repo ~/src/NAME    # another repo (a subdirectory means its whole repo)
ade-lint --list               # "<language><TAB><file>" for each file it would check; runs no linter
ade-lint --lang python        # one language (repeatable)
```

`ade-update` links it as `~/.local/bin/ade-lint` (step 3d, `BIN_LINKS` in `bin/ade-update`). It needs Python 3.11 or newer and git; each language needs its linter, only in repos that have such files.

| Exit | Meaning (the highest one that applies) |
|---|---|
| 0 | clean, or the repo has no file of any language checked |
| 1 | findings |
| 2 | a check could not run: usage, not a git repo, git or linter failure, unreadable input |
| 3 | a tool the repo's files need is not available |

A failed command is never read as "nothing found". A language runs only when the repo has tracked files for it, and one
language failing does not stop the others.

### In another repo's CI

Clone this (public) repo to a directory outside the checkout, then start `uv` **there** and point it at the target.
`uv run` started inside the target reads that repo's project and virtual environment, which can run its code.

```yaml
- name: Lint (djbclark-ade bin/ade-lint)
  run: |
    git clone --depth 1 https://github.com/djbclark/djbclark-ade "$RUNNER_TEMP/ade"
    uv run --directory "$RUNNER_TEMP/ade" --no-project --with ruff python bin/ade-lint --repo "$GITHUB_WORKSPACE"
```

Nothing is version-pinned, here or in the tools: a new linter release can add findings.

## What is checked

**Files:** `git ls-files` in the target. Untracked files, deleted files, symlinks and submodules are not checked.

**Python** (`lib/ade_lint/lang_python.py`): `*.py` and extensionless files whose first line is a python shebang, through
`ruff check` (`ruff` from PATH, else `uvx ruff`).

- A file with a ruff config of the repo's own (`.ruff.toml`, `ruff.toml`, or a `pyproject.toml` with a `[tool.ruff]`
  table, in its directory or any directory above it up to the repo root) is checked with ruff's own discovery and
  `--force-exclude`. The repo's rules and excludes apply, whatever they are.
- Every other file is checked with [config/lint/ruff-default.toml](../config/lint/ruff-default.toml): the rules of this
  repo's `ruff.toml` (`E9`, `F`, `B`, `PLE`, `PLW1510`, `BLE001`; `F811` and `PLW1510` off under `tests/`). The lower
  bound of the nearest `requires-python` is passed as `--target-version`. A config above the repo or in your home
  directory does not apply.

This repo's own `ruff.toml` is found by that discovery. A test (`tests/test_ade_lint.py`) fails if a second ruff config
is tracked here, because it would narrow the CI gate for its subtree.

`bin/py-lint` stays as the alias for **this repo only**, with its config pinned and ruff's own flags and exit codes
(`bin/py-lint --fix`); see [post-edit-check.md](post-edit-check.md).

## Running it on a repo you do not trust

`ade-lint` runs no program from the target repo: tools come only from absolute PATH entries outside it (the linter gets
that same trimmed PATH), git runs with `core.fsmonitor` off (`git ls-files` would otherwise run the command the repo's
git config names), and ruff has no plugins. It writes nothing there: ruff runs with `--no-cache --no-fix --no-fix-only`,
whatever the config says.

The target repo can still influence the result and the output:

- Its ruff config decides what is checked: it can select no rules, ignore every file or exclude them all (ruff then
  warns and exits 0). `# noqa` comments suppress findings. A clean run means "clean by that repo's rules".
- A config can make the run fail (bad TOML, unknown rule, `required-version`).
- `extend` in a config can name any file you can read, and a parse error quotes lines of it, so read the output before
  publishing a log of an untrusted repo.
- `requires-python` changes the Python version the default rules assume.

Not covered, because it happens before `ade-lint` starts or is yours: the `python3` your PATH gives the shebang, `RUFF_*`
and other environment variables, and your own git and uv configuration.

## Add a language

Add **one file**, `lib/ade_lint/lang_<name>.py` (letters, digits, `_`). The dispatcher finds it by name; no list is edited.

```python
from ade_lint import core

def select(root, tracked):
    """The files of this language among the repo's tracked files (paths relative to root)."""

def check(root, files):
    """Lint them. Return core.CLEAN, core.FINDINGS, core.FAILED or core.NO_TOOL."""
```

`check` is called only when `select` returned something. Rules for a module:

- Get programs from `core.find_tool(name, root)`, run them with `core.run_tool(argv, root)`, cut long file lists with
  `core.batches`, and put `--` before file names where the tool takes it. Read scripts' first lines with
  `core.shebang_line`.
- Raise `core.LintError` when something cannot be read or run. A tool exit status that is neither "clean" nor "findings"
  is `core.FAILED`.
- Never run anything from the target repo and never write to it. Check whether the linter's config can load code
  (plugins, config files written in a programming language) or turn on fixing, and switch that off.
- The repo's own config wins; ship a correctness-only default under `config/lint/`, under a file name the tool does not
  pick up by itself.
- Add the tests as `tests/test_ade_lint_<name>.py` (a file of your own, so parallel changes do not collide), a paragraph
  under "What is checked" and "Running it on a repo you do not trust", and make sure the CI step in `test.yml` has the tool.
- This repo's baseline is zero findings: fix them in the same PR.
