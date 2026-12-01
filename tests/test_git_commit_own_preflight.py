"""Unit tests for bin/git-commit-own pre-flight health/worktree guards and pre-push GIT_* unset (#1176)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin/git-commit-own"
sys.path.insert(0, str(ROOT / "bin"))
import ade_claims  # noqa: E402


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=False)


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PASEO_AGENT_ID", "ADE_CLAIM_ID", "ACP_RUN_AGENT", "CLAUDECODE", "OMPCODE",
                        "GIT_COMMIT_OWN_ALLOW_SHARED_PRIMARY", "GIT_DIR", "GIT_WORK_TREE",
                        "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
           and not k.startswith("CODEX_")}
    env.update(extra)
    return env


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    assert _git(r, "init", "-q", "-b", "main").returncode == 0
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("v1\n")
    _git(r, "add", "a.txt")
    assert _git(r, "commit", "-q", "--no-verify", "-m", "init").returncode == 0
    return r


def test_doctor_passes_on_healthy_repo_and_linked_worktree(repo: Path, tmp_path: Path) -> None:
    r1 = subprocess.run([str(SCRIPT), "--doctor"], cwd=repo, env=_clean_env(), capture_output=True, text=True)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "OK [bare-repository]" in r1.stdout
    assert "OK [toplevel-mismatch]" in r1.stdout
    assert "OK [worktree-isolation]" in r1.stdout

    wt = tmp_path / "wt1"
    assert _git(repo, "worktree", "add", "-b", "feat/wt1", str(wt)).returncode == 0
    r2 = subprocess.run([str(SCRIPT), "--doctor"], cwd=wt, env=_clean_env(PASEO_AGENT_ID="11111111-2222-3333-4444-555555555555"),
                        capture_output=True, text=True)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "linked worktree" in r2.stdout


def test_preflight_refuses_bare_repository_corruption(repo: Path) -> None:
    assert _git(repo, "config", "core.bare", "true").returncode == 0
    (repo / "a.txt").write_text("v2\n")

    doc = subprocess.run([str(SCRIPT), "--doctor"], cwd=repo, env=_clean_env(), capture_output=True, text=True)
    assert doc.returncode == 1
    assert "FAIL [bare-repository]" in doc.stdout

    res = subprocess.run([str(SCRIPT), "--no-push", "msg", "a.txt"], cwd=repo, env=_clean_env(), capture_output=True, text=True)
    assert res.returncode == 1
    assert "PREFLIGHT FAILED [bare-repository]" in res.stderr


def test_preflight_refuses_core_worktree_toplevel_mismatch(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-wt"
    other.mkdir()
    assert _git(repo, "config", "core.worktree", str(other)).returncode == 0
    (repo / "a.txt").write_text("v2\n")

    doc = subprocess.run([str(SCRIPT), "--doctor"], cwd=repo, env=_clean_env(), capture_output=True, text=True)
    assert doc.returncode == 1
    assert "FAIL [toplevel-mismatch]" in doc.stdout

    res = subprocess.run([str(SCRIPT), "--no-push", "msg", "a.txt"], cwd=repo, env=_clean_env(), capture_output=True, text=True)
    assert res.returncode == 1
    assert "PREFLIGHT FAILED [toplevel-mismatch]" in res.stderr


def test_agent_commit_in_primary_with_linked_worktree_refused_unless_opted_out(repo: Path, tmp_path: Path) -> None:
    wt = tmp_path / "wt-seat"
    assert _git(repo, "worktree", "add", "-b", "feat/seat", str(wt)).returncode == 0
    (repo / "a.txt").write_text("v2\n")
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

    agent_env = _clean_env(PASEO_AGENT_ID="11111111-2222-3333-4444-555555555555")
    # Doctor flags shared primary checkout
    doc = subprocess.run([str(SCRIPT), "--doctor"], cwd=repo, env=agent_env, capture_output=True, text=True)
    assert doc.returncode == 1 and "FAIL [shared-primary-checkout]" in doc.stdout

    # Agent commit in primary checkout is refused before mutating HEAD
    refused = subprocess.run([str(SCRIPT), "--no-push", "should fail", "a.txt"], cwd=repo, env=agent_env,
                             capture_output=True, text=True)
    assert refused.returncode == 1
    assert "PREFLIGHT FAILED [shared-primary-checkout]" in refused.stderr
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before

    # Agent commit inside linked worktree succeeds
    (wt / "a.txt").write_text("wt-v2\n")
    ok_wt = subprocess.run([str(SCRIPT), "--no-push", "wt commit", "a.txt"], cwd=wt, env=agent_env,
                           capture_output=True, text=True)
    assert ok_wt.returncode == 0, ok_wt.stderr

    # Explicit --allow-shared-primary opt-out allows primary commit when warranted
    ok_opt = subprocess.run([str(SCRIPT), "--no-push", "--allow-shared-primary", "explicit primary", "a.txt"],
                            cwd=repo, env=agent_env, capture_output=True, text=True)
    assert ok_opt.returncode == 0, ok_opt.stderr


def test_pre_push_stub_unsets_git_env_for_chained_hook(tmp_path: Path) -> None:
    stub_text = ade_claims._stub_text("pre-push")
    assert "unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY" in stub_text
    ref_stub = ade_claims._stub_text("reference-transaction")
    assert "unset GIT_DIR" not in ref_stub

    # Execute the generated pre-push stub with leaked GIT_* env vars and verify pre-push.pre-ade sees them unset
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    stub = hooks_dir / "pre-push"
    stub.write_text(stub_text)
    stub.chmod(0o755)
    out_file = tmp_path / "seen.txt"
    pre = hooks_dir / "pre-push.pre-ade"
    pre.write_text(
        f"#!/bin/sh\nprintf 'DIR=%s|WT=%s|IDX=%s|OBJ=%s\\n' \"${{GIT_DIR:-}}\" \"${{GIT_WORK_TREE:-}}\" "
        f"\"${{GIT_INDEX_FILE:-}}\" \"${{GIT_OBJECT_DIRECTORY:-}}\" > {out_file}\n"
    )
    pre.chmod(0o755)
    env = _clean_env(
        GIT_DIR="/leaked/gitdir",
        GIT_WORK_TREE="/leaked/wt",
        GIT_INDEX_FILE="/leaked/idx",
        GIT_OBJECT_DIRECTORY="/leaked/obj",
    )
    res = subprocess.run([str(stub), "origin", "https://example.invalid/r.git"], input="", env=env,
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert out_file.read_text().strip() == "DIR=|WT=|IDX=|OBJ="
