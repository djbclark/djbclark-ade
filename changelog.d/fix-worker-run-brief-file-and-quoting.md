### Added

- `bin/ade-worker-run`: added `--brief-file PATH` (or `-` for stdin) before `--` to load worker briefs verbatim with regular-file, UTF-8, size, NUL, and leading-`-` validation, avoiding shell double-quote/backtick expansion. (#1040)

### Fixed

- `claude/hooks/bash_habits_gate.py` & `skills/fan-out/SKILL.md`: extended Rule 9 to deny double-quoted backtick or `$(` substitutions in `ade-worker-run` commands (pointing callers to `--brief-file FILE`, Python argv, or single quotes). (#1040)
