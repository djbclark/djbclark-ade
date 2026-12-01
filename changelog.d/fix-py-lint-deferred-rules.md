### Fixed
- Cleared and enabled the deferred ruff rules in `bin/py-lint`: `B007`, `B904` (exception chaining), `B905` (`zip(strict=)`), `B023` (late-binding closures, 35 sites), `PLW1510` (explicit `check=` on every non-test `subprocess.run`) and `BLE001` (blind `except Exception` is narrowed or carries a `# noqa: BLE001` reason); `ruff.toml` no longer has a global `ignore` (#1155)
