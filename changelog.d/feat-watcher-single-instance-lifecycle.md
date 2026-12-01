### Changed

- `bin/load-watch`, `skills/watch/SKILL.md`, and `AGENTS.md`: codify the single-instance standing watcher retirement lifecycle (`watcher set` inspects replaced watchers to avoid un-archiving archived ones, best-effort renames live replaced watcher tabs to `RETIRING <name>`, and guides plate check -> `RETIRED ` + auto-archive or rename to remaining functions) and the Dann (`techno-euphora`) self-sufficiency boundary. (#1121)
