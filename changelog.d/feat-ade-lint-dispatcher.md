### Added
- `bin/ade-lint`: a correctness-only lint gate for any git repo (`--repo DIR`, `--list` with `--null`, `--lang`), with one file per language under `lib/ade_lint/` (python today: the repo's own ruff config, else `config/lint/ruff-default.toml`). It refuses (exit 2) a ruff config that leads outside the repo's tracked files and a tracked file behind a symlinked directory, and says how many files ruff really checked. `ade-update` links it into `~/.local/bin`; see `docs/lint-gate.md`. Queued the all-languages plan and reported follow-ups in `docs/queue.md` (#1184).

### Changed
- The CI lint step runs `bin/ade-lint` instead of `bin/py-lint`; `bin/py-lint` stays as the alias for this repo with the same flags, sharing the file discovery. A test now keeps `ruff.toml` the only ruff config tracked here (#1184).
