### Fixed

- `bin/ade-pr-open` warns and skips changelog fragment checks/fills when a repository has no `changelog.d/` directory, while keeping the adversary-marker `gh` shim active (#1174)
- `bin/git-commit-own` refuses to auto-push to `origin` when a branch tracks a different remote or when a multi-remote repository branch has no upstream tracking ref or `commitOwnPushRemote`, and honors `commitOwnPushRemote` without requiring `commitOwnPushRef` (#1174)
- Documented in `docs/adversary-gh-shim.md` and `docs/dispatch-footer.md` that the adversary-marker gate applies uniformly across all GitHub repositories by design (#1174)
- Renamed unused loop variable `column` to `_column` in `bin/ade_repo_preflight.py` to satisfy ruff `B007` (#1174)
