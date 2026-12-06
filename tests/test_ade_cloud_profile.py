"""Tests for bin/ade-cloud-profile and `just install --profile cloud` (S9 Phase 1)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "bin" / "ade-cloud-profile"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def _make_fixture_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (root / "docs").mkdir()
    for doc in ("signed-agent-message.md", "s9-cloud-paseo.md", "code-review.md", "dispatch-footer.md"):
        (root / "docs" / doc).write_text(f"# {doc}\n", encoding="utf-8")
    (root / "lib" / "ade-sign").mkdir(parents=True)
    (root / "lib" / "ade-sign" / "package.json").write_text('{"name":"ade-sign"}\n', encoding="utf-8")
    (root / "lib" / "ade-sign" / "index.js").write_text("export const v = 1;\n", encoding="utf-8")
    (root / "lib" / "ade-sign" / "cli.js").write_text("#!/usr/bin/env node\n", encoding="utf-8")
    (root / "bin").mkdir()
    for name in (
        "ade_sign.py",
        "ade-sign-message",
        "ade-verify-message",
        "ade-sign-keys",
        "ade-template-check",
        "ade-cloud-relay",
        "ade-sign-approval",  # present in repo, MUST NOT be installed in cloud profile
    ):
        (root / "bin" / name).write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    for skill in ("eli5", "graft", "research", "paseo-fleet-transfer", "rollout"):
        sd = root / "skills" / skill
        sd.mkdir(parents=True)
        (sd / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
    return root


def test_plan_dry_run_install_and_verify_roundtrip(tmp_path: Path) -> None:
    root = _make_fixture_repo(tmp_path)
    target = tmp_path / "cloud-target"

    # Default install is dry-run: writes nothing.
    r_dry = _run("install", "--root", str(root), "--target", str(target), "--json")
    assert r_dry.returncode == 0, r_dry.stderr
    dry = json.loads(r_dry.stdout)
    assert dry["ok"] is True and dry["mode"] == "dry-run" and dry["written"] == 0
    assert not target.exists()
    assert "bin/ade-sign-approval" not in dry["files"]
    assert "paseo-fleet-transfer" not in dry["skills"]
    assert "rollout" not in dry["skills"]
    assert {"eli5", "graft", "research"} <= set(dry["skills"])

    # Live --yes install writes cloud-safe subset + relative CLAUDE.md -> AGENTS.md symlink.
    r_yes = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_yes.returncode == 0, r_yes.stderr
    yes = json.loads(r_yes.stdout)
    assert yes["ok"] is True and yes["mode"] == "applied" and yes["written"] > 0
    assert (target / "AGENTS.md").is_file()
    assert os.path.islink(target / "CLAUDE.md") and os.readlink(target / "CLAUDE.md") == "AGENTS.md"
    assert (target / "bin" / "ade-sign-message").stat().st_mode & 0o111
    assert not (target / "bin" / "ade-sign-approval").exists()
    assert not (target / "skills" / "paseo-fleet-transfer").exists()

    # Verify passes cleanly.
    r_ver = _run("verify", "--target", str(target), "--json")
    assert r_ver.returncode == 0, r_ver.stderr
    ver = json.loads(r_ver.stdout)
    assert ver["ok"] is True and ver["findings"] == []

    # Planting a forbidden operator key or approval CLI causes verify to fail closed (exit 1).
    (target / "bin" / "ade-sign-approval").write_text("#!/bin/sh\n", encoding="utf-8")
    (target / "op.pem").write_text("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    r_bad = _run("verify", "--target", str(target), "--json")
    assert r_bad.returncode == 1
    bad = json.loads(r_bad.stdout)
    assert bad["ok"] is False and len(bad["findings"]) >= 2


@pytest.mark.parametrize(
    "flag",
    [
        "--secrets",
        "--operator-keys",
        "--jobs",
        "--schedule",
        "--paseo-daemon",
        "--paseo-pair",
        "--system",
        "--apply-system",
        "--profile=operator",
    ],
)
def test_refuses_forbidden_flags_before_any_action(tmp_path: Path, flag: str) -> None:
    r = _run("install", "--root", str(tmp_path), "--target", str(tmp_path / "out"), flag, "--json")
    assert r.returncode == 2
    data = json.loads(r.stdout)
    assert data["ok"] is False and not (tmp_path / "out").exists()


def test_refuses_secret_bearing_source_and_escaping_symlinks(tmp_path: Path) -> None:
    root = _make_fixture_repo(tmp_path)
    target = tmp_path / "out"

    # Real-length 58-char NATS NKey seed in a skill doc blocks install before any write.
    (root / "skills" / "eli5" / "SKILL.md").write_text("seed = " + "SU" + "A" * 56 + "\n", encoding="utf-8")
    r_sec = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_sec.returncode == 2
    assert not target.exists()

    # Restore clean file, plant symlink escaping root.
    (root / "skills" / "eli5" / "SKILL.md").write_text("# eli5\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (root / "skills" / "eli5" / "escape.md").symlink_to(outside)
    r_sym = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_sym.returncode == 2
    assert not target.exists()

    # Restore clean root, plant symlinked subdirectory inside --target -> refused before any write.
    (root / "skills" / "eli5" / "escape.md").unlink()
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    target.mkdir()
    (target / "skills").symlink_to(outside_dir)
    r_tsym = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_tsym.returncode == 2
    assert list(outside_dir.iterdir()) == []


def test_real_repo_dry_run_and_install_verify(tmp_path: Path) -> None:
    target = tmp_path / "real-cloud"
    r = _run("install", "--root", str(REPO), "--target", str(target), "--yes", "--json")
    assert r.returncode == 0, r.stderr
    r_v = _run("verify", "--target", str(target), "--json")
    assert r_v.returncode == 0, r_v.stdout


def test_just_install_profile_cloud_dry_run(tmp_path: Path) -> None:
    just_bin = subprocess.run(["which", "just"], capture_output=True, text=True, check=False).stdout.strip()
    if not just_bin:
        pytest.skip("just not installed")
    target = tmp_path / "just-cloud"
    r = subprocess.run(
        [just_bin, "--justfile", str(REPO / "justfile"), "install", "--profile", "cloud", "--target", str(target), "--json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["ok"] is True and data["mode"] == "dry-run" and not target.exists()

    r_bad = subprocess.run(
        [just_bin, "--justfile", str(REPO / "justfile"), "install", "--profile", "operator"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert r_bad.returncode == 2
