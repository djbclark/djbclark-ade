### Fixed

- `ade-self-session finish` replaces a repo-lead record whose lead is archived with no live successor (`finish-stale-takeover`, with the replaced lead recorded) when the finishing chain is a lead of the same repo; a live lead is still never overwritten, and unreadable Paseo state keeps the guard. (#1315)

### Added

- `ade-lead-of check [--notify]` flags stale repo-lead records (exit 4, remedy printed) and the five-minute `ade-agent-sweep` runs it as a notify-only step. (#1315)
