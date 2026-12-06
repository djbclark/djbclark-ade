### Added
- `bin/ade-queue` (`build`, `build --check`, `validate`, `new`, `split`): `docs/queue.md` is now generated from one fragment per item in `docs/queue.d/`, so two PRs that queue different items no longer edit the same lines; item numbers are unchanged (the second Carried 65 is `65a`), the file renders byte for byte as before apart from the generated-file note and one header sentence, and `docs/queue.d/README.md` says how an open PR migrates (#1377)

### Changed
- CI job `context-policy` runs `bin/ade-queue build --check`; AGENTS.md row for `docs/queue.md` and `skills/retro` say to add items with `bin/ade-queue new` (#1377)
