### Fixed

- Set `sys.dont_write_bytecode = True` across all `claude/hooks/*.py` entrypoints and add read-only non-git tree verification (`tests/test_readonly_tree.py`) so hooks run cleanly from immutable `tendcf`/`fiefd` generation trees without writing `.pyc` files (`docs/tendcf-module-readiness.md` P3) (#1200)
