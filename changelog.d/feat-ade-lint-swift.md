### Added

- `bin/ade-lint` checks Swift (`lib/ade_lint/lang_swift.py`, slice D4 of queue 140): `swiftc -parse` on each tracked `*.swift` file and `swiftlint lint` under the shipped correctness-only `config/lint/swiftlint-default.yml` (`only_rules`; the repo's own `.swiftlint.yml` is never read), exit 3 when neither tool is on PATH; the `context-policy` job adds `--lang swift` when `swiftc` is on the runner and installs SwiftLint from Homebrew best effort; fixed the one `identical_operands` finding in `macos/gui-hog/SelfTest.swift` (#1226)
