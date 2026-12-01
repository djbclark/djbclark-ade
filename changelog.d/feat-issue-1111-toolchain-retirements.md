### Added

- `config/toolchain-retirements.toml` and `bin/instruction-lint`: canonical toolchain-retirement catalog (`--list-retirements [--json]`, `--retirements-file`), cross-repo retired-toolchain scanning in `--check-refs` (`warn [retired-toolchain-ref]`, respecting `<!-- retired: ... -->` and historical wording), plus `--scan-dir DIR` and `--refs-only` for auditing design/spec markdown trees (Issue #1111). (#1117)
