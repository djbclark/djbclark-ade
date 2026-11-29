### Fixed

- `bin/claude-codemode-worker`: a `paseo terminal create` that exits 0 without a usable terminal id now gets the same exact-name cleanup as a cut-off one (and reports what it could not clean), and the generated terminal name carries the full session uuid. (#1036)
