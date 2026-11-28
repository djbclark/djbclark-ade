### Changed

- **Try `bgrun` before recording a `load-watch ci decide local` (`docs/dispatch-footer.md` rule 16)**: Clarified that build slices should try `bgrun` first and only run `load-watch ci decide DIR local WHY` after `bgrun` exits 3 (`CI-first`), avoiding unnecessary `sudo-ask` dialogs on the operator's screen. (#1029)
