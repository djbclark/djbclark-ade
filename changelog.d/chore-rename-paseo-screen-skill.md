### Changed

- Renamed `skills/paseo-screen/` to `skills/ade-paseo-gui/` (frontmatter `name: ade-paseo-gui`), added `paseo-screen` to `retired_skills` in `bin/skill-everywhere` so `--all` removes dangling links, and added a frontmatter/directory prefix guard in `tests/test_skill_frontmatter.py` so ADE-owned skills remain strictly disjoint from Paseo's `paseo*` skill link-writer prefix per `tendcf` Ruling D4 (`frdminc/tendcf#156`, closes #1213) (#1218)
