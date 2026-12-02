### Fixed

- Convert `tests/test_ade_coord_install.py` to pure stdlib `unittest.TestCase` so the `resources` and `protocol` GitHub Actions jobs run `unittest discover` without requiring `pytest` (#1167).
