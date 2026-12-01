### Fixed

- `bin/instruction-lint`: eliminate four `--check-refs` false-positive classes on consumer spec trees — migration/pre-retirement historical dates (`retired`), `~/.` XDG/dotfile data paths (`external`), live Paseo `opencode` provider context (`external`), and document-/subproject-relative paths inside `--root` (`resolved`). (#1129)
