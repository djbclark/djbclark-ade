### Fixed

- Added exact-name cleanup in `bin/claude-codemode-worker` when `paseo terminal create` returned invalid UTF-8
  or exited nonzero, and reported a possible leftover terminal when cleanup could not confirm removal. (#1043)
