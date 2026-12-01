### Added

- Added `bin/py-lint` and a root `ruff.toml`: a correctness-only ruff gate (`E9`, `F`, `B`, `PLE`) over every tracked Python file, including extensionless python-shebang scripts, run by the CI `context-policy` job with a zero-findings baseline; `bin/post-edit-check` is unchanged. (#1149)

### Fixed

- Fixed the `ade_claims.py new --bind-role` rollback calling an undefined `pointer_file(...)` inside `contextlib.suppress(Exception)`, which left the workspace `ade-claim` pointer behind after a cleared remote binding; it now removes `ws.pointer`, with a regression test. (#1149)
- Cleared the ruff baseline across `bin/`, `claude/hooks/`, `skills/` and `tests/`: unused imports and locals, placeholder-less f-strings, duplicate set items in `upstream_review_gate.py`, and raw bidi or zero-width characters in source, now `\uXXXX` escapes with the same runtime values. (#1149)
