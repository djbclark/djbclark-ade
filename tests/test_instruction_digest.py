"""Tests for Issue #1106: deterministic SHA-256 instruction-file digest (CLI + ade-self-session)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
sys.path.insert(0, str(BIN))
sys.path.insert(0, str(ROOT / "tests"))

from instruction_digest import compute_instruction_digest  # noqa: E402
from test_self_session import setup as self_session_setup  # noqa: F401,E402


def _run_lint(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(BIN / "instruction-lint"), *args],
        capture_output=True, text=True, env=merged, check=False,
    )


def test_digest_is_identical_across_worktrees_and_deduplicates_claude_symlink(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text("# Global rules\nRule 1.\n", encoding="utf-8")
    (home / "CLAUDE.md").symlink_to(home / "AGENTS.md")

    wt1 = tmp_path / "repo-wt1"
    wt2 = tmp_path / "repo-wt2"
    for wt in (wt1, wt2):
        wt.mkdir()
        (wt / "AGENTS.md").write_text("# Repo rules\nFollow order 1.\n", encoding="utf-8")
        (wt / "CLAUDE.md").symlink_to(wt / "AGENTS.md")
        rules = wt / ".cursor" / "rules"
        rules.mkdir(parents=True)
        (rules / "custom.mdc").write_text("Rule A.\n", encoding="utf-8")

    d1 = compute_instruction_digest(wt1, home=home)
    d2 = compute_instruction_digest(wt2, home=home)
    assert d1["combined_sha256"] == d2["combined_sha256"]
    assert d1["file_count"] == 3
    labels = [(e["scope"], e["label"]) for e in d1["files"]]
    assert labels == [("home", "~/AGENTS.md"), ("repo", ".cursor/rules/custom.mdc"), ("repo", "AGENTS.md")]
    assert any("same file as" in s for s in d1["skipped"])

    # Changing one byte of repo AGENTS.md changes combined_sha256.
    (wt2 / "AGENTS.md").write_text("# Repo rules\nFollow order 2.\n", encoding="utf-8")
    d2_mod = compute_instruction_digest(wt2, home=home)
    assert d2_mod["combined_sha256"] != d1["combined_sha256"]


def test_instruction_lint_digest_cli_json_text_no_home_and_errors(tmp_path):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    home.mkdir()
    repo.mkdir()
    (home / "AGENTS.md").write_text("global\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("local\n", encoding="utf-8")

    env = {"HOME": str(home)}
    p_json = _run_lint("--digest", "--root", str(repo), "--json", env=env)
    assert p_json.returncode == 0, p_json.stderr
    data = json.loads(p_json.stdout)
    assert data["tool"] == "instruction-lint"
    assert data["mode"] == "digest"
    assert data["file_count"] == 2
    assert len(data["combined_sha256"]) == 64

    p_no_home = _run_lint("--digest", "--root", str(repo), "--no-home", "--json", env=env)
    assert p_no_home.returncode == 0
    d_nh = json.loads(p_no_home.stdout)
    assert d_nh["file_count"] == 1
    assert d_nh["combined_sha256"] != data["combined_sha256"]

    p_text = _run_lint("--digest", "--root", str(repo), env=env)
    assert p_text.returncode == 0
    assert f"sha256:{data['combined_sha256']}" in p_text.stdout
    assert "[home] ~/AGENTS.md" in p_text.stdout
    assert "[repo] AGENTS.md" in p_text.stdout

    # Explicit missing file exits 2.
    p_missing = _run_lint("--digest", "--root", str(repo), str(repo / "MISSING.md"), env=env)
    assert p_missing.returncode == 2


def test_digest_skips_broken_symlinks_and_non_regular_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("ok\n", encoding="utf-8")
    (repo / "GEMINI.md").symlink_to(repo / "does-not-exist.md")
    d = compute_instruction_digest(repo, include_home=False)
    assert d["file_count"] == 1
    assert any("GEMINI.md: broken link" in s for s in d["skipped"])


def test_self_session_handoff_records_instruction_digest(self_session_setup):
    service, native, checkpoint = self_session_setup
    repo_dir = Path(native.rows["11111111-1111-4111-8111-111111111111"]["Cwd"])
    (repo_dir / "AGENTS.md").write_text("# Handoff rules v1\n", encoding="utf-8")
    home_dir = checkpoint.parent / "fake-home"
    home_dir.mkdir(exist_ok=True)
    (home_dir / "AGENTS.md").write_text("# Global rules v1\n", encoding="utf-8")
    service.env["HOME"] = str(home_dir)

    expected = compute_instruction_digest(repo_dir, home=home_dir)
    rec = service.handoff(checkpoint, quiesced=True)
    assert "instruction_digest" in rec
    assert rec["instruction_digest"]["combined_sha256"] == expected["combined_sha256"]
    assert rec["instruction_digest"]["file_count"] == 2
    saved = json.loads(Path(rec["record"]).read_text(encoding="utf-8"))
    assert saved["instruction_digest"]["combined_sha256"] == expected["combined_sha256"]
