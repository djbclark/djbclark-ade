#!/usr/bin/env python3
"""bin/pytest installs the same test dependencies as CI's pytest job, so the two cannot drift."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = ROOT / "bin" / "pytest"
WORKFLOW = ROOT / ".github" / "workflows" / "test.yml"


def _load_wrapper():
    loader = importlib.machinery.SourceFileLoader("bin_pytest_mod", str(WRAPPER))
    spec = importlib.util.spec_from_loader("bin_pytest_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class BinPytestTests(unittest.TestCase):
    def test_print_matches_the_ci_command(self) -> None:
        ci = re.search(r"run: (uv run --with .* python -m pytest tests/ -q)", WORKFLOW.read_text())
        self.assertIsNotNone(ci, "CI no longer runs `uv run --with ... python -m pytest tests/ -q`")
        mine = subprocess.run([sys.executable, str(WRAPPER), "--print"], capture_output=True, text=True,
                              check=True).stdout.strip()
        norm = lambda s: s.replace("'", "")
        self.assertEqual(norm(mine), norm(ci.group(1)))

    def test_print_is_safe_to_paste_into_a_shell(self) -> None:
        mine = subprocess.run([sys.executable, str(WRAPPER), "--print"], capture_output=True, text=True,
                              check=True).stdout.strip()
        self.assertNotIn("agent-client-protocol", mine)

    def test_command_keeps_tests_dir_and_quiet_for_filter_args(self) -> None:
        """Issue #168: filter args like `-k foo` must not drop `tests/` or `-q`."""
        mod = _load_wrapper()
        prefix = ["uv", "run", "--with", "pytest", "--with", "pyyaml", "python", "-m", "pytest"]
        self.assertEqual(mod.command([]), [*prefix, "tests/", "-q"])
        self.assertEqual(mod.command(["-k", "foo"]), [*prefix, "tests/", "-k", "foo", "-q"])
        self.assertEqual(mod.command(["-k", "tests/foo", "-x"]), [*prefix, "tests/", "-k", "tests/foo", "-x", "-q"])
        self.assertEqual(mod.command(["-m", "slow", "-v"]), [*prefix, "tests/", "-m", "slow", "-v"])
        self.assertEqual(mod.command(["tests/test_bin_pytest.py"]), [*prefix, "tests/test_bin_pytest.py", "-q"])
        self.assertEqual(mod.command(["tests/test_bin_pytest.py", "-vv"]), [*prefix, "tests/test_bin_pytest.py", "-vv"])
        self.assertEqual(mod.command(["tests/test_bin_pytest.py", "-q"]), [*prefix, "tests/test_bin_pytest.py", "-q"])
        self.assertEqual(mod.command(["tests/test_bin_pytest.py", "-xvs"]), [*prefix, "tests/test_bin_pytest.py", "-xvs"])
        self.assertEqual(mod.command(["--pyargs", "pkg"]), [*prefix, "--pyargs", "pkg", "-q"])
        self.assertEqual(mod.command(["--", "tests/test_bin_pytest.py"]), [*prefix, "-q", "--", "tests/test_bin_pytest.py"])
        self.assertEqual(mod.command(["-k", "foo", "--"]), [*prefix, "tests/", "-k", "foo", "-q", "--"])


if __name__ == "__main__":
    unittest.main()
