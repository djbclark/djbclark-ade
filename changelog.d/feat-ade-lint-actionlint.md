### Added
- `bin/ade-lint` checks tracked `.github/workflows/*.yml` and `*.yaml` with `actionlint` (the repo's own `.github/actionlint.yaml` applies; run in a temporary copy so a workflow cannot make the tool read host files), and `core.run_tool`/`core.read_tool` take an optional `cwd` (#1228).
