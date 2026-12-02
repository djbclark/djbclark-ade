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


def test_nested_path_with_removed_git_or_no_pointer_never_adopts_parent_origin(tmp_path):
    """MED-1 regression: a worktree nested inside a foreign parent repo whose `.git` disappears, or a
    `new --no-pointer` claim for a nested path, must NOT adopt the parent repo's origin and fail open."""
    parent_y, _ = _make_repo(tmp_path / "parent-y", branch="main", origin="https://github.com/djbclark/repo-y.git")
    repo_x, sha_x = _make_repo(tmp_path / "repo-x", branch="main", origin="https://github.com/djbclark/repo-x.git")
    nested_wt = parent_y / "sub" / "x-wt"
    nested_wt.parent.mkdir(parents=True, exist_ok=True)
    _git("worktree", "add", "-q", "-b", "feat", str(nested_wt), cwd=repo_x)

    # Case A: empty-origin claim on nested worktree, then its .git pointer is removed.
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="nested-lost-git",
            path=nested_wt,
            branch="feat",
            base_sha=sha_x,
            repo_origin="",
            owner_agent=OWNER_A,
        )
    )
    (nested_wt / ".git").unlink()
    assert [c["id"] for c in ade_claims.claims_for_branch("feat", "https://github.com/djbclark/repo-x.git")] == [
        "nested-lost-git"
    ]
    env_b = {**os.environ, "PASEO_AGENT_ID": OWNER_B, "ADE_STATE_DIR": os.environ["ADE_STATE_DIR"]}
    assert ade_claims.hook_push(
        "origin",
        "https://github.com/djbclark/repo-x.git",
        f"refs/heads/feat {sha_x} refs/heads/feat {sha_x}\n",
        env=env_b,
        cwd=str(repo_x),
    ) == ade_claims.EXIT_REFUSED

    # Case B: `ade_claims.py new --no-pointer` for a non-existent path nested inside parent-y.
    env_cli = {k: v for k, v in os.environ.items() if not k.startswith(("PASEO_", "ADE_CLAIM", "CLAUDE_CODE"))}
    env_cli["ADE_STATE_DIR"] = os.environ["ADE_STATE_DIR"]
    env_cli["PASEO_AGENT_ID"] = ""
    future_nested = parent_y / "later" / "x-wt2"
    r = subprocess.run(
        [
            sys.executable, str(ROOT / "bin" / "ade_claims.py"), "new",
            "--no-pointer", "--id", "nested-no-pointer",
            "--path", str(future_nested), "--branch", "feat2", "--base-sha", sha_x,
            "--owner-agent", OWNER_A,
        ],
        capture_output=True, text=True, env=env_cli, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert ade_claims.read_claim("nested-no-pointer")["repo_origin"] == ""
    assert [c["id"] for c in ade_claims.claims_for_branch("feat2", "https://github.com/djbclark/repo-x.git")] == [
        "nested-no-pointer"
    ]
    assert ade_claims.hook_push(
        "origin",
        "https://github.com/djbclark/repo-x.git",
        f"refs/heads/feat2 {sha_x} refs/heads/feat2 {sha_x}\n",
        env=env_b,
        cwd=str(repo_x),
    ) == ade_claims.EXIT_REFUSED


def test_remote_set_url_after_claim_still_matches_and_deleted_explicit_claim_stays_scoped(tmp_path):
    """LOW-2 regression: after `git remote set-url` (org move), hook_push to the new URL still refuses,
    while a deleted worktree with explicit `repo_origin` still does not block unrelated repos."""
    repo, sha = _make_repo(tmp_path / "org-move", branch="feat/move", origin="https://github.com/djbclark/myrepo.git")
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="moved-claim",
            path=repo,
            branch="feat/move",
            base_sha=sha,
            repo_origin="https://github.com/djbclark/myrepo.git",
            owner_agent=OWNER_A,
        )
    )
    _git("remote", "set-url", "origin", "https://github.com/frdminc/myrepo.git", cwd=repo)
    env_b = {**os.environ, "PASEO_AGENT_ID": OWNER_B, "ADE_STATE_DIR": os.environ["ADE_STATE_DIR"]}
    assert ade_claims.hook_push(
        "origin",
        "https://github.com/frdminc/myrepo.git",
        f"refs/heads/feat/move {sha} refs/heads/feat/move {sha}\n",
        env=env_b,
        cwd=str(repo),
    ) == ade_claims.EXIT_REFUSED
    assert ade_claims.claims_for_branch("feat/move", "https://github.com/djbclark/unrelated.git") == []

    # Deleted worktree with explicit stored repo_origin remains scoped (not wildcard).
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="deleted-explicit",
            path=tmp_path / "gone-explicit",
            branch="master",
            base_sha=sha,
            repo_origin="https://github.com/djbclark/site-dann.git",
            owner_agent=OWNER_A,
        )
    )
    assert ade_claims.claims_for_branch("master", "https://github.com/djbclark/djbclark-ade.git") == []
    assert [c["id"] for c in ade_claims.claims_for_branch("master", "https://github.com/djbclark/site-dann.git")] == [
        "deleted-explicit"
    ]


def test_remoteless_greenfield_repo_not_blocked_by_other_repos_main_claim(tmp_path):
    """Greenfield local repos with no remotes must not be blocked on `main` by an active `main` claim
    in an unrelated repo, while same-repo claims, orphan empty-origin claims, and broken includes stay guarded."""
    repo_other_remote, sha_other_remote = _make_repo(
        tmp_path / "techno-euphora", branch="main", origin="https://github.com/frdminc/techno-euphora.git"
    )
    repo_other_local, sha_other_local = _make_repo(tmp_path / "other-local", branch="main", origin=None)
    repo_greenfield = tmp_path / "kobo"
    repo_greenfield.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", cwd=repo_greenfield)

    ade_claims.write_claim(
        ade_claims.make_claim(
            id="other-remote-main",
            path=repo_other_remote,
            branch="main",
            base_sha=sha_other_remote,
            repo_origin="https://github.com/frdminc/techno-euphora.git",
            owner_agent=OWNER_A,
            owner_record=OWNER_A,
        )
    )
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="other-local-main",
            path=repo_other_local,
            branch="main",
            base_sha=sha_other_local,
            repo_origin="",
            owner_agent=OWNER_A,
            owner_record=OWNER_A,
        )
    )
    # Missing-path claim with explicit remote origin belongs to that remote repo, not greenfield.
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="deleted-remote-main",
            path=tmp_path / "gone-remote",
            branch="main",
            base_sha="c" * 40,
            repo_origin="https://github.com/frdminc/gone.git",
            owner_agent=OWNER_A,
        )
    )

    env_b = {**os.environ, "PASEO_AGENT_ID": OWNER_B, "ADE_STATE_DIR": os.environ["ADE_STATE_DIR"]}
    # Unborn initial commit (0*40 -> sha) to refs/heads/main in remote-less greenfield repo succeeds.
    assert ade_claims.hook_ref(
        "prepared",
        f"{'0' * 40} {'a' * 40} refs/heads/main\n",
        env=env_b,
        cwd=str(repo_greenfield),
    ) == 0

    # `guard_argv` branch rename in remote-less greenfield repo is also allowed.
    _git("commit", "-q", "--allow-empty", "-m", "seed", cwd=repo_greenfield)
    ws_green = ade_claims.find_workspace(repo_greenfield)
    assert ws_green is not None
    assert ade_claims.claims_for_workspace_branch("main", ws_green) == []
    assert ade_claims.guard_argv(["branch", "-m", "main"], env=env_b, cwd=str(repo_greenfield)) == 0

    # Claim on a linked worktree of the SAME remote-less repo MUST still block OWNER_B on `main`.
    wt_green = tmp_path / "kobo-wt"
    _git("worktree", "add", "-q", "-b", "wt-branch", str(wt_green), cwd=repo_greenfield)
    sha_green = _git("rev-parse", "HEAD", cwd=repo_greenfield).stdout.strip()
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="greenfield-own-claim",
            path=wt_green,
            branch="main",
            base_sha=sha_green,
            repo_origin="",
            owner_agent=OWNER_A,
            owner_record=OWNER_A,
        )
    )
    assert ade_claims.hook_ref(
        "prepared",
        f"{sha_green} {'b' * 40} refs/heads/main\n",
        env=env_b,
        cwd=str(repo_greenfield),
    ) == ade_claims.EXIT_REFUSED
    assert ade_claims.guard_argv(["branch", "-m", "main"], env=env_b, cwd=str(repo_greenfield)) == ade_claims.EXIT_REFUSED
    assert ade_claims.set_state("greenfield-own-claim", "released") is not None

    # Orphan missing-path claim with empty `repo_origin` still fails closed against remote-less repo.
    ade_claims.write_claim(
        ade_claims.make_claim(
            id="orphan-empty-origin",
            path=tmp_path / "gone-unknown",
            branch="main",
            base_sha="d" * 40,
            repo_origin="",
            owner_agent=OWNER_A,
        )
    )
    assert ade_claims.hook_ref(
        "prepared",
        f"{sha_green} {'b' * 40} refs/heads/main\n",
        env=env_b,
        cwd=str(repo_greenfield),
    ) == ade_claims.EXIT_REFUSED
    assert ade_claims.set_state("orphan-empty-origin", "released") is not None

    # Broken config include in remote-less repo still fails closed (round 11 invariant).
    bad_cfg = tmp_path / "broken.cfg"
    bad_cfg.write_text("[broken\n")
    with open(repo_greenfield / ".git" / "config", "a") as fh:
        fh.write(f'[include]\n\tpath = {bad_cfg}\n')
    assert ade_claims.hook_ref(
        "prepared",
        f"{sha_green} {'b' * 40} refs/heads/main\n",
        env=env_b,
        cwd=str(repo_greenfield),
    ) == ade_claims.EXIT_REFUSED


def test_broken_gitfile_claim_fails_closed_in_remoteless_repo(tmp_path):
    """Codex P1 regression: an empty-origin claim whose existing directory has a `.git` file
    pointing to a missing gitdir must return None from `_claim_common_dir` and fail closed."""
    repo_greenfield, sha_green = _make_repo(tmp_path / "kobo-greenfield", branch="main", origin=None)
    broken_wt = tmp_path / "broken-wt"
    broken_wt.mkdir(parents=True, exist_ok=True)
    (broken_wt / ".git").write_text("gitdir: /nonexistent/missing-gitdir\n")

    claim = ade_claims.make_claim(
        id="broken-gitfile-claim",
        path=broken_wt,
        branch="main",
        base_sha=sha_green,
        repo_origin="",
        owner_agent=OWNER_A,
    )
    ade_claims.write_claim(claim)
    assert ade_claims._claim_common_dir(claim) is None

    env_b = {**os.environ, "PASEO_AGENT_ID": OWNER_B, "ADE_STATE_DIR": os.environ["ADE_STATE_DIR"]}
    assert ade_claims.hook_ref(
        "prepared",
        f"{sha_green} {'b' * 40} refs/heads/main\n",
        env=env_b,
        cwd=str(repo_greenfield),
    ) == ade_claims.EXIT_REFUSED


def test_non_origin_remote_only_repo_matches_same_repo_claim_via_common_dir(tmp_path):
    """CodeRabbit regression: in a repo with only a non-`origin` remote (no `remote.origin.url`),
    an active claim on another worktree of the SAME repository with stale `repo_origin` must still
    refuse updates to that branch via `_claim_common_dir`, without blocking unrelated repos."""
    repo, sha = _make_repo(tmp_path / "upstream-only", branch="main", origin=None)
    _git("remote", "add", "upstream", "https://github.com/frdminc/upstream-only.git", cwd=repo)
    wt = tmp_path / "upstream-only-wt"
    _git("worktree", "add", "-q", "-b", "wt-work", str(wt), cwd=repo)

    ade_claims.write_claim(
        ade_claims.make_claim(
            id="non-origin-wt-claim",
            path=wt,
            branch="main",
            base_sha=sha,
            repo_origin="https://github.com/djbclark/old-fork.git",
            owner_agent=OWNER_A,
        )
    )

    ws_main = ade_claims.find_workspace(repo)
    assert ws_main is not None
    assert [c["id"] for c in ade_claims.claims_for_workspace_branch("main", ws_main)] == ["non-origin-wt-claim"]

    env_b = {**os.environ, "PASEO_AGENT_ID": OWNER_B, "ADE_STATE_DIR": os.environ["ADE_STATE_DIR"]}
    assert ade_claims.hook_ref(
        "prepared",
        f"{sha} {'b' * 40} refs/heads/main\n",
        env=env_b,
        cwd=str(repo),
    ) == ade_claims.EXIT_REFUSED
    assert ade_claims.guard_argv(["branch", "-m", "main"], env=env_b, cwd=str(repo)) == ade_claims.EXIT_REFUSED

    repo_unrelated, _ = _make_repo(
        tmp_path / "unrelated", branch="main", origin="https://github.com/frdminc/unrelated.git"
    )
    ws_unrelated = ade_claims.find_workspace(repo_unrelated)
    assert ws_unrelated is not None
    assert ade_claims.claims_for_workspace_branch("main", ws_unrelated) == []
