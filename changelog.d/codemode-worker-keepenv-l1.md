### Fixed

- `bin/claude-codemode-worker`: `--keep-env` now refuses Paseo's terminal-activity credentials (every `PASEO_TERMINAL_*` and `PASEO_ACTIVITY_*` name), and a cut-off `paseo terminal create` now kills the terminal whose name is exactly the generated one instead of leaving an idle shell behind. (#1032)
