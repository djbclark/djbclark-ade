### Changed
- `bin/ade-subagent-stalls` gave each stall a class (`progress-stop`, `infra-kill`, `api-error-quota`, `work-failure`),
  sent the parent's resume notice at most once per sub-agent and never after a quota or login death or a second stall,
  added a check-first warning when the last command had a side effect, `--no-resume-send`, and the `stall-audit.jsonl`
  audit (#1307)

### Added
- `bin/ade-gh-guard` wrote a `started` line before every outward GitHub write and a `done`/`failed` line after it
  (structure only, no body text) to `~/.local/state/djbclark-ade/gh-audit/writes.jsonl` (#1307)
- `docs/wait-kinds.md`, a design for a closed set of wait kinds and an optional `WAITING:` report line, for an operator ruling (#1307)
- An escalation-ladder design section in `docs/dynamic-model-effort.md` and a cause re-check note on queue Carried 67 (#1307)
