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

    # F4 + A1: _stubs_in_dir accepts legacy pre-#1176 pre-push ONLY when accept_legacy_pre_push=True
    # (for core.hooksPath), while _stubs_present stays strict so _lazy_install automatically upgrades existing stubs.
    ref_stub_path = hooks_dir / "reference-transaction"
    ref_stub_path.write_text(ade_claims._stub_text("reference-transaction"))
    ref_stub_path.chmod(0o755)
    assert ade_claims._stubs_in_dir(hooks_dir) is True
    assert ade_claims._stubs_present(tmp_path) is True
    stub.write_text(ade_claims._stub_text("pre-push", scrub_pre_push_env=False))
    stub.chmod(0o755)
    assert ade_claims._stubs_in_dir(hooks_dir, accept_legacy_pre_push=True) is True
    assert ade_claims._stubs_in_dir(hooks_dir) is False
    assert ade_claims._stubs_present(tmp_path) is False
    rc, notes = ade_claims._install_common(tmp_path)
    assert rc == 0 and any("pre-push: installed" in n for n in notes)
    assert "unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY" in stub.read_text()
    assert ade_claims._stubs_present(tmp_path) is True


def test_inherited_git_dir_cannot_bypass_preflight_or_commit_into_other_repo(tmp_path: Path) -> None:
    """F2 regression: GIT_DIR/GIT_WORK_TREE pointing to repo B must not bypass preflight or write repo B."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    for r in (repo_a, repo_b):
        r.mkdir()
        assert _git(r, "init", "-q", "-b", "main").returncode == 0
        _git(r, "config", "user.email", "t@example.invalid")
        _git(r, "config", "user.name", "t")
        (r / "f.txt").write_text("v1\n")
        _git(r, "add", "f.txt")
        assert _git(r, "commit", "-q", "--no-verify", "-m", "init").returncode == 0

    wt_b = tmp_path / "repo_b_wt"
    assert _git(repo_b, "worktree", "add", "-b", "feat/b", str(wt_b)).returncode == 0
    (repo_a / "f.txt").write_text("a-v2\n")
    (repo_b / "f.txt").write_text("b-v2\n")
    head_b_before = _git(repo_b, "rev-parse", "HEAD").stdout.strip()

    env = _clean_env(
        PASEO_AGENT_ID="11111111-2222-3333-4444-555555555555",
        GIT_DIR=str(repo_b / ".git"),
        GIT_WORK_TREE=str(repo_b),
    )
    res = subprocess.run([str(SCRIPT), "--no-push", "commit in a", "f.txt"], cwd=repo_a, env=env,
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert _git(repo_b, "rev-parse", "HEAD").stdout.strip() == head_b_before
    assert _git(repo_a, "show", "HEAD:f.txt").stdout == "a-v2\n"


def test_transitional_ops_primary_and_prunable_worktrees(tmp_path: Path) -> None:
    """F1 & F3 regressions: ~/ops/* primary checkouts stay exempt from shared-primary; prunable worktrees do not block."""
    import shutil

    # F1: transitional ~/ops/<repo> primary checkout with linked worktree is exempt from shared-primary (still checks bare!)
    ops_root = tmp_path / "ops"
    ops_repo = ops_root / "site-private-djbclark"
    ops_repo.mkdir(parents=True)
    assert _git(ops_repo, "init", "-q", "-b", "master").returncode == 0
    _git(ops_repo, "config", "user.email", "t@example.invalid")
    _git(ops_repo, "config", "user.name", "t")
    (ops_repo / "x.txt").write_text("v1\n")
    _git(ops_repo, "add", "x.txt")
    assert _git(ops_repo, "commit", "-q", "--no-verify", "-m", "init").returncode == 0
    ops_wt = tmp_path / "ops-linked-wt"
    assert _git(ops_repo, "worktree", "add", "-b", "feat/x", str(ops_wt)).returncode == 0
    (ops_repo / "x.txt").write_text("v2\n")

    env = _clean_env(
        PASEO_AGENT_ID="11111111-2222-3333-4444-555555555555",
        ADE_TRANSITIONAL_OPS_ROOT=str(ops_root),
    )
    doc = subprocess.run([str(SCRIPT), "--doctor"], cwd=ops_repo, env=env, capture_output=True, text=True)
    assert doc.returncode == 0 and "transitional ~/ops primary checkout" in doc.stdout
    ok = subprocess.run([str(SCRIPT), "--no-push", "ops master commit", "x.txt"], cwd=ops_repo, env=env,
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    # N3: bare corruption is STILL caught inside transitional ~/ops primary checkouts
    assert _git(ops_repo, "config", "core.bare", "true").returncode == 0
    bare_ops = subprocess.run([str(SCRIPT), "--doctor"], cwd=ops_repo, env=env, capture_output=True, text=True)
    assert bare_ops.returncode == 1 and "FAIL [bare-repository]" in bare_ops.stdout
    assert _git(ops_repo, "config", "--unset", "core.bare").returncode == 0

    # F3: a deleted (prunable) linked worktree in a regular repo does NOT trigger [shared-primary-checkout]
    reg_repo = tmp_path / "regular"
    reg_repo.mkdir()
    assert _git(reg_repo, "init", "-q", "-b", "main").returncode == 0
    _git(reg_repo, "config", "user.email", "t@example.invalid")
    _git(reg_repo, "config", "user.name", "t")
    (reg_repo / "a.txt").write_text("v1\n")
    _git(reg_repo, "add", "a.txt")
    assert _git(reg_repo, "commit", "-q", "--no-verify", "-m", "init").returncode == 0
    stale_wt = tmp_path / "stale-wt"
    assert _git(reg_repo, "worktree", "add", "-b", "feat/stale", str(stale_wt)).returncode == 0
    shutil.rmtree(stale_wt)
    (reg_repo / "a.txt").write_text("v2\n")
    ok_prunable = subprocess.run([str(SCRIPT), "--no-push", "after stale wt deleted", "a.txt"], cwd=reg_repo, env=env,
                                 capture_output=True, text=True)
    assert ok_prunable.returncode == 0, ok_prunable.stderr

