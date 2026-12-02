# Lint gate: `bin/ade-lint`

The dispatcher checks Python (slice D0) and shell (slice D1). Other languages are queued in [queue.md](queue.md).

`bin/ade-lint` is one correctness-only lint gate for any git repo. It lints the tracked files of each language it knows,
with the repo's own linter config where there is one and a per-language default where there is none. It is not a style,
formatting or type check. This repo runs it in the `context-policy` job of `.github/workflows/test.yml`.

## Run it

```sh
ade-lint                      # the git repo holding the current directory
ade-lint --repo ~/src/NAME    # another repo (a subdirectory means its whole repo)
ade-lint --list               # "<language><TAB><file>" for each file selected for checking (before ruff's own excludes)
ade-lint --list --null        # the same, each line ended by NUL: a file name may hold a newline
ade-lint --lang python        # one language (repeatable)
```

`ade-update` links it as `~/.local/bin/ade-lint` (step 3d, `BIN_LINKS` in `bin/ade-update`). It needs Python 3.11 or newer and git; each language needs its linter, only in repos that have such files.

| Exit | Meaning (the highest one that applies) |
|---|---|
| 0 | clean, or the repo has no file of any language checked |
| 1 | findings |
| 2 | a check could not run: usage, not a git repo, git or linter failure, unreadable input, a refused linter config, a tracked file reached through a symlinked directory |
| 3 | a tool the repo's files need is not available, or does not answer `--version` (a `uvx` that cannot fetch ruff) |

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

**Files:** `git ls-files` in the target. Untracked files, deleted files, symlinks and submodules are not checked. The
whole run is refused (exit 2) when a tracked file is reached through a symlinked directory (it could be any file on the
machine) or the index lists a path git never checks out (absolute, or with a `..` or `.git` part).

**Python** (`lib/ade_lint/lang_python.py`): `*.py` and extensionless files whose first line is a python shebang, through
`ruff check` (`ruff` from PATH, else `uvx ruff`).

- A file with a ruff config of the repo's own (`.ruff.toml`, `ruff.toml`, or a `pyproject.toml` with a `[tool.ruff]`
  table, in its directory or any directory above it up to the repo root) is checked with ruff's own discovery and
  `--force-exclude`. The repo's rules and excludes apply, whatever they are.
- Every other file is checked with [config/lint/ruff-default.toml](../config/lint/ruff-default.toml): the rules of this
  repo's `ruff.toml` (`E9`, `F`, `B`, `PLE`, `PLW1510`, `BLE001`; `F811` and `PLW1510` off under `tests/`). The lowest
  Python 3 minor that the whole nearest `requires-python` allows (`>=3.9,!=3.9.*` gives py310) is passed as
  `--target-version`. A config above the repo or in your home
  directory does not apply.
- Excludes (the repo's, or ruff's defaults such as `venv`) can skip files under a repo config. A second, silent run
  (`--verbose --exit-zero`) asks ruff how many it read: the summary says `X of N file(s) checked` and a warning gives
  the number skipped. The exit status does not change. If ruff does not say, or the count run cannot start, the summary says the number is not known.

This repo's own `ruff.toml` is found by that discovery. A test (`tests/test_ade_lint.py`) fails if a second ruff config
is tracked here, because it would narrow the CI gate for its subtree.

`bin/py-lint` stays as the alias for **this repo only**, with its config pinned and ruff's own flags and exit codes
(`bin/py-lint --fix`); see [post-edit-check.md](post-edit-check.md).

**Shell** (`lib/ade_lint/lang_shell.py`) checks tracked `*.sh`, `*.bash`, and extensionless files with a first-line
`sh`, `bash`, or `dash` shebang, including common `env` forms. ShellCheck comes from PATH and runs with
`-S warning` for warnings and errors. Ubuntu's hosted `ubuntu-latest` runner already provides it.

The nearest regular `.shellcheckrc` at or below the repo root applies to each script. The gate translates
`disable` (individual numeric check IDs), `enable`, `shell`, and `source-path` (one directory per directive,
including `SCRIPTDIR`) into ShellCheck flags. It accepts `external-sources=false`. Unknown or malformed directives,
`external-sources=true`, blanket disables, ranges, suppression of parsing diagnostics, and non-regular configs fail the check. Without a repo config,
ShellCheck's built-in rules apply at the same severity. No default config file is needed.

## Running it on a repo you do not trust

`ade-lint` runs no program from the target repo: tools come only from absolute PATH entries outside it (the linter gets
that same trimmed PATH), git runs with `core.fsmonitor` off (`git ls-files` would otherwise run the command the repo's
git config names), and ruff has no plugins. It writes nothing there: ruff runs with `--no-cache --no-fix --no-fix-only`,
whatever the config says. A file whose name starts with `@` or `-` is passed as `./name`: ruff up to 0.16 reads `@name` as a
file of arguments (even after `--`), which would lint, and quote, any file it lists, and any version reads `-` as
standard input.

The target repo can still influence the result and the output:

- Its ruff config decides what is checked: it can select no rules, ignore every file or exclude them all (ruff then
  warns and exits 0; `ade-lint` reports `0 of N file(s) checked`). `# noqa` comments suppress findings. A clean run
  means "clean by that repo's rules".
- A config can make the run fail (bad TOML, unknown rule, `required-version`) or slow (a wide `src` glob).
- `requires-python` changes the Python version the default rules assume.

- ShellCheck always runs with `--norc`, and the gate passes only the settings it validated. ShellCheck skips
  ambient rc files and EditorConfig, receives no `SHELLCHECK_OPTS`, and has closed input. Its source allowlist
  is the selected scripts in the same invocation. Untracked files, symlink aliases resolving outside that
  allowlist, and paths outside the checkout cannot become source inputs. A repo can choose dialect and checks
  through the permitted config and native inline directives. Scripts may redirect source lookup and suppress
  individual diagnostics with inline annotations. Blanket, range and parser-error suppressions are refused in scripts as
  well, because ShellCheck can return clean after giving up on a file when its parse errors are hidden.

Not covered, because it happens before `ade-lint` starts or is yours: the `python3` your PATH gives the shebang, `RUFF_*`
and other environment variables, and your own git and uv configuration. Give it a checkout you cloned: in a directory
whose `.git` someone else made (an unpacked archive), the git config there can move the repo root (`core.worktree`),
and a hardlink to a file elsewhere is an ordinary file. Nothing guards against files changing during the run.

### Refused ruff configs

Ruff quotes the line of a config it cannot parse, and a config can `extend` any path, so a config in the target could
print a file of the machine running the check (the CI token in `.git/config`, `/proc/self/environ`) into its log.
Before ruff runs, `ade-lint` reads every `.ruff.toml`, `ruff.toml` and `pyproject.toml` (with or without a
`[tool.ruff]` table, tracked or not) in the directory of each selected file and in every directory above it up to the
repo root, follows its `extend` chain, and refuses the whole run (exit 2) when any of these holds:

- the config is a symlink that does not resolve to a git-tracked regular file of the repo;
- an `extend` contains `~` or `$`, even if it would stay in the repo (ruff expands `~`, `$VAR`, `${VAR}` and
  `${VAR:-default}`);
- an `extend` does not name a git-tracked regular file of the repo, both with `..` collapsed as text (what ruff opens)
  and as the system resolves it. Untracked files and everything under `.git/` fail this;
- an `extend` is not a string, or `tool` or `tool.ruff` in a `pyproject.toml` is not a table (ruff also reads an array
  there, which would hide an `extend`);
- the chain is a cycle or longer than 16 files;
- one of these files does not parse with Python's `tomllib`. This is stricter than ruff, which accepts some TOML 1.1
  syntax (a multi-line inline table) that Python 3.14 does not.

The message names the config and the rule, and quotes nothing read from a file. In practice: extend a tracked file by
a plain path; copy a shared config from outside the repo into it. Your own untracked config in a checkout is allowed,
under the same `extend` rules.

### Configs outside the repo, and other settings

Configs the target cannot write are not vetted. Seen with ruff 0.17.6:

- Files under the shipped default (`--config`): ruff reads no other config, from the repo, above it or your home
  directory. (`ade-lint` itself reads `requires-python` from the repo's `pyproject.toml` files, vetted as above.)
- Files under a repo config: when the repo root has no config of its own (only a subdirectory does), ruff also loads
  the nearest config above the root, else your user config (`$XDG_CONFIG_HOME/ruff/` or `~/.config/ruff/`), and quotes
  it if it cannot parse it. In CI those are the runner's own.
- `cache-dir`, `src` and `namespace-packages` can name paths outside the repo and expand variables. No probe made one
  print a variable's value or another file's content, and `--no-cache` leaves `cache-dir` unused. The same held for a
  symlinked ignore file, and for the `pyproject.toml` beside an extended config (ruff reads its `requires-python`).
  Re-check these when ruff changes how it reads config.

## Add a language

Add **one file**, `lib/ade_lint/lang_<name>.py` (letters, digits, `_`). The dispatcher finds it by name; no list is edited.

```python
from ade_lint import core

def select(root, tracked):
    """The files of this language among the repo's tracked files (paths relative to root)."""

def check(root, files):
    """Lint them. Return core.CLEAN, core.FINDINGS, core.FAILED or core.NO_TOOL, or core.Checked(code, n) when the
    linter may skip some of `files` (n: how many it read, None if unknown)."""
```

`check` is called only when `select` returned something. Rules for a module:

- Get programs from `core.find_tool(name, root)`, run them with `core.run_tool(argv, root)` (`core.read_tool` to keep
  the output), pass file names through `core.batches` (it cuts long lists and defuses `@name`), and put `--` before
  them where the tool takes it. Read scripts' first lines with `core.shebang_line`. A tool that cannot answer
  `--version` is `core.NO_TOOL`.
- Raise `core.LintError` when something cannot be read or run. A tool exit status that is neither "clean" nor "findings"
  is `core.FAILED`.
- Never run anything from the target repo and never write to it. Check whether the linter's config can load code
  (plugins, config files written in a programming language) or turn on fixing, and switch that off. Check whether it
  can make the linter read another file and quote it (an include, a symlinked config), and refuse that before it runs.
- The repo's own config wins; ship a correctness-only default under `config/lint/`, under a file name the tool does not
  pick up by itself.
- Add the tests as `tests/test_ade_lint_<name>.py` (a file of your own, so parallel changes do not collide), a paragraph
  under "What is checked" and "Running it on a repo you do not trust", and make sure the CI step in `test.yml` has the tool.
- This repo's baseline is zero findings: fix them in the same PR.
