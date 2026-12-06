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


def _make_fixture_repo(tmp_path: Path, *, include_signing: bool = True) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    (root / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (root / "docs").mkdir()
    for doc in ("signed-agent-message.md", "s9-cloud-paseo.md", "code-review.md", "dispatch-footer.md"):
        (root / "docs" / doc).write_text(f"# {doc}\n", encoding="utf-8")
    (root / "bin").mkdir()
    for name in (
        "ade-template-check",
        "ade-cloud-relay",
        "ade-gh-guard",
        "adversary_marker.py",
        "ade-sign-approval",  # present in repo, MUST NOT be installed in cloud profile
    ):
        (root / "bin" / name).write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (root / "libexec" / "agent-bin").mkdir(parents=True)
    (root / "libexec" / "agent-bin" / "gh").write_text("#!/bin/sh\n", encoding="utf-8")
    if include_signing:
        (root / "lib" / "ade-sign").mkdir(parents=True)
        (root / "lib" / "ade-sign" / "package.json").write_text('{"name":"ade-sign"}\n', encoding="utf-8")
        (root / "lib" / "ade-sign" / "index.js").write_text("export const v = 1;\n", encoding="utf-8")
        (root / "lib" / "ade-sign" / "cli.js").write_text("#!/usr/bin/env node\n", encoding="utf-8")
        for name in ("ade_sign.py", "ade-sign-message", "ade-verify-message", "ade-sign-keys"):
            (root / "bin" / name).write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    for skill in ("eli5", "graft", "research", "paseo-fleet-transfer", "rollout"):
        sd = root / "skills" / skill
        sd.mkdir(parents=True)
        (sd / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
    return root


def test_plan_dry_run_install_and_verify_roundtrip(tmp_path: Path) -> None:
    root = _make_fixture_repo(tmp_path, include_signing=True)
    target = tmp_path / "cloud-target"

    # Default install is dry-run: writes nothing.
    r_dry = _run("install", "--root", str(root), "--target", str(target), "--require-signing", "--json")
    assert r_dry.returncode == 0, r_dry.stderr
    dry = json.loads(r_dry.stdout)
    assert dry["ok"] is True and dry["mode"] == "dry-run" and dry["written"] == 0
    assert not target.exists()
    assert "bin/ade-sign-approval" not in dry["files"]
    assert "libexec/agent-bin/gh" in dry["files"]
    assert "paseo-fleet-transfer" not in dry["skills"]
    assert {"eli5", "graft", "research"} <= set(dry["skills"])

    # Live --yes install writes cloud-safe subset + atomic relative CLAUDE.md -> AGENTS.md symlink.
    r_yes = _run("install", "--root", str(root), "--target", str(target), "--yes", "--require-signing", "--json")
    assert r_yes.returncode == 0, r_yes.stderr
    yes = json.loads(r_yes.stdout)
    assert yes["ok"] is True and yes["mode"] == "applied" and yes["written"] > 0
    assert (target / "AGENTS.md").is_file()
    assert (target / "libexec" / "agent-bin" / "gh").is_file()
    assert os.path.islink(target / "CLAUDE.md") and os.readlink(target / "CLAUDE.md") == "AGENTS.md"
    assert (target / "bin" / "ade-sign-message").stat().st_mode & 0o111
    assert not (target / "bin" / "ade-sign-approval").exists()
    assert not (target / "skills" / "paseo-fleet-transfer").exists()

    # Idempotent re-install over clean target succeeds cleanly.
    r_re = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_re.returncode == 0, r_re.stderr

    # Verify passes cleanly.
    r_ver = _run("verify", "--target", str(target), "--json")
    assert r_ver.returncode == 0, r_ver.stderr
    assert json.loads(r_ver.stdout)["ok"] is True


def test_unsafe_existing_target_refused_in_plan_dry_run_and_install_without_partial_writes(tmp_path: Path) -> None:
    root = _make_fixture_repo(tmp_path, include_signing=True)

    # Case 1: forbidden operator key / approval CLI / cron dir / .paseo dir in existing target.
    for rel, content in (
        ("op.pem", "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"),
        ("bin/ade-sign-approval", "#!/bin/sh\n"),
        (".paseo/daemon.json", "{}\n"),
        ("cron.d/job", "* * * * * echo hi\n"),
        ("CLAUDE.md", "regular file conflict\n"),
    ):
        t = tmp_path / ("t_" + rel.replace("/", "_").replace(".", "_"))
        p = t / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        for subcmd in (["plan"], ["install"], ["install", "--yes"]):
            r = _run(*subcmd, "--root", str(root), "--target", str(t), "--json")
            assert r.returncode == 2, f"{rel} {subcmd}: {r.stdout}"
            assert not (t / "AGENTS.md").exists(), f"partial write occurred on {rel}"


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
        "--profile=",
    ],
)
def test_refuses_forbidden_flags_before_any_action(tmp_path: Path, flag: str) -> None:
    r = _run("install", "--root", str(tmp_path), "--target", str(tmp_path / "out"), flag, "--json")
    assert r.returncode == 2
    data = json.loads(r.stdout)
    assert data["ok"] is False and not (tmp_path / "out").exists()


def test_refuses_symlinks_ancestors_nested_dirs_secrets_and_binary_bytes(tmp_path: Path) -> None:
    root = _make_fixture_repo(tmp_path, include_signing=True)
    target = tmp_path / "out"

    # 1. Symlinked ancestor for --target or --root rejected.
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    sym_parent = tmp_path / "sym-parent"
    sym_parent.symlink_to(real_parent)
    r_anc = _run("install", "--root", str(root), "--target", str(sym_parent / "cloud"), "--yes", "--json")
    assert r_anc.returncode == 2 and not (real_parent / "cloud").exists()

    # 2. Nested symlinked subdirectory inside source skill rejected.
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "note.md").write_text("hi\n", encoding="utf-8")
    (root / "skills" / "eli5" / "sub").symlink_to(outside_dir)
    r_sub = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_sub.returncode == 2 and not target.exists()
    (root / "skills" / "eli5" / "sub").unlink()

    # 3. Non-UTF-8 binary content rejected fail-closed.
    (root / "skills" / "eli5" / "SKILL.md").write_bytes(b"\xff\xfe\x00binary")
    r_bin = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_bin.returncode == 2 and not target.exists()

    # 4. Real-length 58-char NATS NKey seed rejected before any write.
    (root / "skills" / "eli5" / "SKILL.md").write_text("seed = " + "SU" + "A" * 56 + "\n", encoding="utf-8")
    r_sec = _run("install", "--root", str(root), "--target", str(target), "--yes", "--json")
    assert r_sec.returncode == 2 and not target.exists()

    # 5. Missing optional signing files fail closed when --require-signing is set.
    root_no_sign = _make_fixture_repo(tmp_path / "nosign", include_signing=False)
    r_req = _run("plan", "--root", str(root_no_sign), "--target", str(target), "--require-signing", "--json")
    assert r_req.returncode == 2


def test_real_repo_install_verifies_required_core_and_gh_shim(tmp_path: Path) -> None:
    target = tmp_path / "real-cloud"
    r = _run("install", "--root", str(REPO), "--target", str(target), "--yes", "--json")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert "bin/ade-cloud-relay" in data["files"]
    assert "libexec/agent-bin/gh" in data["files"]
    assert "bin/ade-gh-guard" in data["files"]
    assert "bin/adversary_marker.py" in data["files"]
    assert (target / "libexec" / "agent-bin" / "gh").is_file()
    r_v = _run("verify", "--target", str(target), "--json")
    assert r_v.returncode == 0, r_v.stdout


def test_just_install_profile_cloud_empty_and_duplicate_selectors(tmp_path: Path) -> None:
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

    # Empty, unknown, and duplicate --profile selectors must all fail exit 2 BEFORE Hermes prompt/handling.
    sentinel_env = {**os.environ, "ADE_HERMES_CHOICE": "bogus-should-never-be-checked"}
    for bad_args in (
        ["--profile="],
        ["--profile", ""],
        ["--profile", "operator"],
        ["--profile", "cloud", "--profile", "cloud"],
        ["--profile=cloud", "--profile=cloud"],
    ):
        r_bad = subprocess.run(
            [just_bin, "--justfile", str(REPO / "justfile"), "install", *bad_args],
            capture_output=True,
            text=True,
            env=sentinel_env,
            check=False,
            timeout=60,
        )
        assert r_bad.returncode == 2, f"{bad_args}: rc={r_bad.returncode} err={r_bad.stderr}"
        assert "ADE_HERMES_CHOICE" not in r_bad.stderr
