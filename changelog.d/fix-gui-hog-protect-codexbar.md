### Changed

- Added `com.steipete.codexbar` and `/Applications/CodexBar.app` to `[protected]` in `config/gui-hog.toml` so `gui-hog` excludes CodexBar from both Freeze and Quit (quitting `CodexBar.app` terminates its child `CodexBarCLI serve` HTTP server on `127.0.0.1:10546` via `HTTPServerController.stopForTermination()`, and freezing stops `aiuse` Antigravity quota readings; operator ruling 2026-12-02) (#1234)
