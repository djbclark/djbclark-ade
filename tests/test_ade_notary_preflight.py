"""Run the credential-free Node contract tests in the normal Linux suite."""

from pathlib import Path
import shutil
import subprocess

import pytest


def test_node_notary_preflight_contract():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the notary preflight")
    fixture = Path(__file__).parent / "fixtures" / "ade-notary-preflight.test.mjs"
    result = subprocess.run([node, "--test", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
