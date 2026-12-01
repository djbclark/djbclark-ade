"""Regression tests for Issue #1114: empty `repo_origin` claims must not block same-named branches
(e.g. `master`) in unrelated repositories when `claim['path']` resolves to a different on-disk git repo,
and `ade_claims.py new` auto-populates `repo_origin` from `remote.origin.url` when omitted.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import ade_claims  # noqa: E402

OWNER_A = "9f313727-a8a4-478c-a75f-917ad23ca88d"
OWNER_B = "da998a19-1776-433d-8ac2-eaefdfa5d6da"


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    st = tmp_path / "state"
    monkeypatch.setenv("ADE_STATE_DIR", str(st))
    return st


def _git(*args, cwd):
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    )


def _make_repo(path: Path, *, branch: str = "master", origin: str | None = None) -> tuple[Path, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", branch, cwd=path)
    _git("commit", "-q", "--allow-empty", "-m", "init", cwd=path)
    if origin:
        _git("remote", "add", "origin", origin, cwd=path)
    sha = _git("rev-parse", "HEAD", cwd=path).stdout.strip()
    return path, sha


def test_empty_repo_origin_claim_on_other_repo_does_not_block_ref_tx_or_push(tmp_path):
    repo_dann, sha_dann = _make_repo(tmp_path / "site-dann", origin="https://github.com/djbclark/site-dann.git")
    repo_ade, sha_ade = _make_repo(tmp_path / "djbclark-ade", origin="https://github.com/djbclark/djbclark-ade.git")

    # Legacy claim on `site-dann` `master` with stored `repo_origin == ""`.
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="site-dann-master-legacy",
            path=repo_dann,
            branch="master",
            base_sha=sha_dann,
            repo_origin="",
            owner_agent=OWNER_A,
            owner_record=OWNER_A,
        )
    )

    # claims_for_branch scopes it to site-dann, NOT djbclark-ade.
    assert [c["id"] for c in ade_claims.claims_for_branch("master", "https://github.com/djbclark/djbclark-ade.git")] == []
    assert [c["id"] for c in ade_claims.claims_for_branch("master", "https://github.com/djbclark/site-dann.git")] == [
        "site-dann-master-legacy"
    ]

    # reference-transaction hook in djbclark-ade allows OWNER_B to update refs/heads/master.
    env_b = {**os.environ, "PASEO_AGENT_ID": OWNER_B, "ADE_STATE_DIR": os.environ["ADE_STATE_DIR"]}
    rc_ade = ade_claims.hook_ref(
        "prepared",
        f"{sha_ade} {'b' * 40} refs/heads/master\n",
        env=env_b,
        cwd=str(repo_ade),
    )
    assert rc_ade == 0

    # reference-transaction hook in site-dann STILL refuses OWNER_B updating refs/heads/master!
    rc_dann = ade_claims.hook_ref(
        "prepared",
        f"{sha_dann} {'b' * 40} refs/heads/master\n",
        env=env_b,
        cwd=str(repo_dann),
    )
    assert rc_dann == ade_claims.EXIT_REFUSED

    # pre-push hook allows djbclark-ade push and still refuses site-dann push.
    assert ade_claims.hook_push(
        "origin",
        "https://github.com/djbclark/djbclark-ade.git",
        f"refs/heads/master {sha_ade} refs/heads/master {sha_ade}\n",
        env=env_b,
        cwd=str(repo_ade),
    ) == 0
    assert ade_claims.hook_push(
        "origin",
        "https://github.com/djbclark/site-dann.git",
        f"refs/heads/master {sha_dann} refs/heads/master {sha_dann}\n",
        env=env_b,
        cwd=str(repo_dann),
    ) == ade_claims.EXIT_REFUSED


def test_empty_repo_origin_claim_with_missing_path_or_no_origin_stays_fail_closed(tmp_path):
    repo_no_origin, sha_no = _make_repo(tmp_path / "local-only", origin=None)
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="missing-path-claim",
            path=tmp_path / "deleted-wt",
            branch="master",
            base_sha="a" * 40,
            repo_origin="",
            owner_agent=OWNER_A,
        )
    )
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="local-only-claim",
            path=repo_no_origin,
            branch="master",
            base_sha=sha_no,
            repo_origin="",
            owner_agent=OWNER_A,
        )
    )
    matched = sorted(c["id"] for c in ade_claims.claims_for_branch("master", "https://github.com/djbclark/djbclark-ade.git"))
    assert matched == ["local-only-claim", "missing-path-claim"]


def test_empty_repo_origin_claim_on_linked_worktree_resolves_common_dir_origin(tmp_path):
    main_repo, sha_main = _make_repo(tmp_path / "site-dann-main", branch="main", origin="https://github.com/djbclark/site-dann.git")
    wt = tmp_path / "site-dann-master-wt"
    _git("worktree", "add", "-q", "-b", "master", str(wt), cwd=main_repo)

    ade_claims.write_claim(
        ade_claims.make_claim(
            id="linked-wt-legacy",
            path=wt,
            branch="master",
            base_sha=sha_main,
            repo_origin="",
            owner_agent=OWNER_A,
        )
    )
    assert ade_claims.claims_for_branch("master", "https://github.com/djbclark/djbclark-ade.git") == []
    assert [c["id"] for c in ade_claims.claims_for_branch("master", "https://github.com/djbclark/site-dann.git")] == [
        "linked-wt-legacy"
    ]


def test_new_claim_auto_populates_repo_origin_and_honors_explicit_override(tmp_path):
    repo, _sha = _make_repo(tmp_path / "with-origin", branch="feat/auto", origin="https://github.com/djbclark/site-dann.git")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PASEO_", "ADE_CLAIM", "CLAUDE_CODE"))}
    env["ADE_STATE_DIR"] = os.environ["ADE_STATE_DIR"]
    env["PASEO_AGENT_ID"] = ""

    r1 = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "ade_claims.py"), "new", "--id", "auto-orig", "--path", str(repo), "--owner-agent", OWNER_A],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r1.returncode == 0, r1.stderr
    assert ade_claims.read_claim("auto-orig")["repo_origin"] == "https://github.com/djbclark/site-dann.git"

    # Explicit --repo-origin wins over auto-detected origin.
    assert ade_claims.set_state("auto-orig", "released") is not None
    r2 = subprocess.run(
        [
            sys.executable, str(ROOT / "bin" / "ade_claims.py"), "new",
            "--id", "explicit-orig", "--path", str(repo),
            "--repo-origin", "https://github.com/djbclark/custom.git",
            "--owner-agent", OWNER_A,
        ],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r2.returncode == 0, r2.stderr
    assert ade_claims.read_claim("explicit-orig")["repo_origin"] == "https://github.com/djbclark/custom.git"
