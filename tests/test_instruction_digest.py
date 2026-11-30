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

from instruction_digest import READ_CAP, compute_instruction_digest  # noqa: E402
from test_self_session import (  # noqa: F401,E402
    isolated_claims,
    isolated_net_resume_plist,
    isolated_quota,
    isolated_supervisor,
    setup as self_session_setup,
)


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


def test_digest_skips_broken_symlinks_non_regular_oversize_and_outside_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("top-secret\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("ok\n", encoding="utf-8")
    (repo / "GEMINI.md").symlink_to(repo / "does-not-exist.md")
    (repo / "CLAUDE.md").mkdir()  # directory named CLAUDE.md
    rules = repo / ".cursor" / "rules"
    rules.mkdir(parents=True)
    os.mkfifo(rules / "pipe.mdc")
    (rules / "devzero.mdc").symlink_to("/dev/zero")
    (rules / "evil.mdc").symlink_to(secret)

    # Oversized sparse file (> READ_CAP) must be skipped without reading, while exact READ_CAP hashes.
    over = rules / "oversize.mdc"
    with open(over, "wb") as fh:
        fh.truncate(READ_CAP + 1)
    exact = rules / "exact.mdc"
    with open(exact, "wb") as fh:
        fh.truncate(READ_CAP)

    d = compute_instruction_digest(repo, include_home=False)
    labels = [e["label"] for e in d["files"]]
    assert labels == [".cursor/rules/exact.mdc", "AGENTS.md"]
    assert any("GEMINI.md: broken link" in s for s in d["skipped"])
    assert any("CLAUDE.md: not a regular file" in s for s in d["skipped"])
    assert any("pipe.mdc: not a regular file" in s for s in d["skipped"])
    assert any("devzero.mdc: target outside repo root" in s for s in d["skipped"])
    assert any("evil.mdc: target outside repo root" in s for s in d["skipped"])
    assert any("oversize.mdc: exceeds" in s for s in d["skipped"])


def test_digest_per_scope_dedup_keeps_primary_checkout_equal_to_worktree(tmp_path):
    """LOW-2: a home symlink into the primary repo checkout must not change combined_sha256 vs a worktree."""
    home = tmp_path / "home"
    primary = home / "ops" / "repo"
    primary.mkdir(parents=True)
    (primary / "AGENTS.md").write_text("# Shared rules\n", encoding="utf-8")
    (home / "AGENTS.md").symlink_to(primary / "AGENTS.md")

    wt = tmp_path / "repo-wt"
    wt.mkdir()
    (wt / "AGENTS.md").write_text("# Shared rules\n", encoding="utf-8")

    d_primary = compute_instruction_digest(primary, home=home)
    d_wt = compute_instruction_digest(wt, home=home)
    assert d_primary["file_count"] == 2
    assert d_wt["file_count"] == 2
    assert d_primary["combined_sha256"] == d_wt["combined_sha256"]


def test_instruction_lint_digest_scrubs_control_chars_and_rejects_incompatible_flags(tmp_path):
    repo = tmp_path / "repo"
    rules = repo / ".cursor" / "rules"
    rules.mkdir(parents=True)
    (rules / "bad\nfake.mdc").write_text("hi\n", encoding="utf-8")

    p_text = _run_lint("--digest", "--no-home", "--root", str(repo))
    assert p_text.returncode == 0, p_text.stderr
    assert "bad fake.mdc" in p_text.stdout
    assert "\nfake.mdc" not in p_text.stdout

    assert _run_lint("--no-home", "--root", str(repo)).returncode == 2
    assert _run_lint("--digest", "--strict", "--root", str(repo)).returncode == 2
    assert _run_lint("--digest", "--since", "HEAD", "--root", str(repo)).returncode == 2


def test_digest_allows_shared_sibling_instruction_symlink_but_blocks_non_instruction_secret(tmp_path):
    """NEW-1 regression (cfengine layout): repo/AGENTS.md -> ../shared/AGENTS.md is hashed while outside/secret.txt stays skipped."""
    shared = tmp_path / "cfengine-all"
    shared.mkdir()
    (shared / "AGENTS.md").write_text("# Shared CFEngine rules\n", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do-not-hash\n", encoding="utf-8")

    repo1 = tmp_path / "cfengine-core"
    repo2 = tmp_path / "cfengine-core-wt"
    for repo in (repo1, repo2):
        repo.mkdir()
        (repo / "AGENTS.md").symlink_to(shared / "AGENTS.md")
        (repo / "CLAUDE.md").symlink_to(shared / "AGENTS.md")
        rules = repo / ".cursor" / "rules"
        rules.mkdir(parents=True)
        (rules / "evil.mdc").symlink_to(outside / "secret.txt")

    d1 = compute_instruction_digest(repo1, include_home=False)
    d2 = compute_instruction_digest(repo2, include_home=False)
    assert d1["file_count"] == 1
    assert d1["files"][0]["label"] == "AGENTS.md"
    assert d1["combined_sha256"] == d2["combined_sha256"]
    assert any("CLAUDE.md: same file as AGENTS.md" in s for s in d1["skipped"])
    assert any("evil.mdc: target outside repo root" in s for s in d1["skipped"])


def test_digest_nonblock_survives_stat_to_open_fifo_race(tmp_path, monkeypatch):
    """NEW-3: pins O_NONBLOCK open so a regular->FIFO swap after os.stat never hangs."""
    import instruction_digest as mod

    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "AGENTS.md"
    target.write_text("regular\n", encoding="utf-8")

    real_stat = os.stat
    swapped = False

    def racing_stat(path, *args, **kwargs):
        nonlocal swapped
        st = real_stat(path, *args, **kwargs)
        if not swapped and os.path.realpath(str(path)) == os.path.realpath(str(target)):
            swapped = True
            os.unlink(target)
            os.mkfifo(target)
        return st

    monkeypatch.setattr(mod.os, "stat", racing_stat)
    d = compute_instruction_digest(repo, include_home=False)
    assert swapped is True
    assert d["file_count"] == 0
    assert any("AGENTS.md: not a regular file" in s for s in d["skipped"])


def test_self_session_handoff_records_instruction_digest(self_session_setup):
    service, native, checkpoint = self_session_setup
    repo_dir = Path(native.rows["11111111-1111-4111-8111-111111111111"]["Cwd"])
    (repo_dir / "AGENTS.md").write_text("# Handoff rules v1\n", encoding="utf-8")
    (repo_dir / "CLAUDE.md").symlink_to(repo_dir / "AGENTS.md")
    home_dir = checkpoint.parent / "fake-home"
    home_dir.mkdir(exist_ok=True)
    (home_dir / "AGENTS.md").write_text("# Global rules v1\n", encoding="utf-8")
    service.env["HOME"] = str(home_dir)

    expected = compute_instruction_digest(repo_dir, home=home_dir)
    rec = service.handoff(checkpoint, quiesced=True)
    assert "instruction_digest" in rec
    assert rec["instruction_digest"]["combined_sha256"] == expected["combined_sha256"]
    assert rec["instruction_digest"]["file_count"] == 2
    assert any("CLAUDE.md: same file as AGENTS.md" in s for s in rec["instruction_digest"]["skipped"])
    saved = json.loads(Path(rec["record"]).read_text(encoding="utf-8"))
    assert saved["instruction_digest"]["combined_sha256"] == expected["combined_sha256"]
    assert saved["instruction_digest"]["skipped"] == expected["skipped"]


def test_self_session_handoff_survives_instruction_digest_exception(self_session_setup, monkeypatch):
    """LOW-4: kills M5 — digest failure is best-effort and never blocks handoff."""
    import instruction_digest as mod

    service, _native, checkpoint = self_session_setup
    monkeypatch.setattr(mod, "compute_instruction_digest", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    rec = service.handoff(checkpoint, quiesced=True)
    assert rec["status"] == "awaiting-ack"
    assert "instruction_digest" not in rec
