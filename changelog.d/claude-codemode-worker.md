### Added

- `bin/claude-codemode-worker run`: runs one interactive `claude` session with Code Mode as a background worker in a Paseo terminal or a pty (brief file in, report file out), writes `<report>.worker.json` with the status and whether Code Mode was active, and exits 0 only for a finished report (docs/claude-codemode-worker.md). (#1028)
