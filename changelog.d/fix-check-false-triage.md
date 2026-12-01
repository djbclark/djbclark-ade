### Fixed

- A failed command is no longer read as an empty answer: `bin/ade-pr-open` (git status, HEAD), `load-watch` (ps, `launchctl list`; a refused `bootout`/`disable` is reported; `guard reset` exits 1 when the job did not come back), `gui-hog` (ps), the dialogue inventory (git status) and `chains-check` (`launchctl list`). (#1173)
- `bin/py-lint --config KEY=VALUE` keeps the repo's `ruff.toml`, and the `tests` per-file ignores cover nested test directories. (#1173)
- An unused loop variable in `bin/ade_repo_preflight.py` that failed the `context-policy` lint on master. (#1173)
