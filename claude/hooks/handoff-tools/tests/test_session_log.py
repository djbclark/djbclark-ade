"""Contract tests for session_log.py. Tests ARE the spec where prose
is ambiguous. Run: .venv/bin/python -m pytest tests/ -q"""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parent.parent / "session_log.py"


def run(args, stdin=None):
    return subprocess.run([sys.executable, str(TOOL), *args],
                          input=stdin, capture_output=True, text=True, check=False)


def make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=path, check=True)
    return path


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "repo")


@pytest.fixture
def state(tmp_path):
    s = tmp_path / "state"
    s.mkdir()
    return s


def payload(repo_dir, repo="repo", task="main", **kw):
    base = dict(session_id="s1", writer="claude-code", chain=["x-1"],
                latest_handoff="none", active_work="test work",
                blockers=[], next_steps=["run: echo hi"],
                history_bullets=["did a thing"],
                workspaces=[{"repo": repo, "task": task, "dir": str(repo_dir)}])
    base.update(kw)
    return json.dumps(base)


def head(repo):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=False).stdout.strip()


def pointer_dir(state, repo="repo", task="main"):
    return state / repo / task


def canonical_path(state, chain="x-1"):
    return state / "chains" / chain / "SESSION_LOG.md"


def recent_stamp():
    """A sidecar timestamp inside the 30-day retention window. Fixed dates aged
    out: on 2026-10-13 the two folding tests failed because their 2026-08-03
    sidecars were dropped by the age cap before the assertion."""
    return (datetime.now().astimezone() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S%z")


def test_read_missing_is_not_error(state, repo):
    d = pointer_dir(state)
    d.mkdir(parents=True)
    p = run(["read", "--state-root", str(state), "--dir", str(d)])
    assert p.returncode == 0
    assert json.loads(p.stdout)["exists"] is False


def test_write_then_read_roundtrip(state, repo):
    p = run(["write", "--state-root", str(state)], stdin=payload(repo))
    assert p.returncode == 0, p.stderr
    log = canonical_path(state)
    assert log.exists()
    text = log.read_text()
    assert "schema_version: 2" in text
    assert head(repo) in text
    ptr = pointer_dir(state) / "SESSION_LOG.md"
    assert ptr.exists()
    assert "redirect: chains/x-1/SESSION_LOG.md" in ptr.read_text()
    out = json.loads(run(["read", "--state-root", str(state),
                          "--dir", str(pointer_dir(state))]).stdout)
    assert out["exists"] and out["stale"] is False
    assert out["workspaces"][0]["repo"] == "repo"


def test_staleness_flips_after_new_commit(state, repo):
    run(["write", "--state-root", str(state)], stdin=payload(repo))
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "move"],
                   cwd=repo, check=True)
    out = json.loads(run(["read", "--state-root", str(state),
                          "--dir", str(pointer_dir(state))]).stdout)
    assert out["stale"] is True
    assert out["workspaces"][0]["actual_head"] == head(repo)


def test_two_workspaces_one_chain(state, tmp_path):
    worktree_repo = make_repo(tmp_path / "wt" / "repo")
    ops_repo = make_repo(tmp_path / "ops" / "repo")
    combined = json.dumps(dict(
        session_id="s1", writer="claude-code", chain=["x-1"],
        latest_handoff="none", active_work="spanning both",
        blockers=[], next_steps=["run: echo hi"], history_bullets=["touched both"],
        workspaces=[
            {"repo": "repo", "task": "sometask", "dir": str(worktree_repo)},
            {"repo": "repo", "task": "ops", "dir": str(ops_repo)},
        ],
    ))
    p = run(["write", "--state-root", str(state)], stdin=combined)
    assert p.returncode == 0, p.stderr
    # One canonical file...
    text = canonical_path(state).read_text()
    assert head(worktree_repo) in text and head(ops_repo) in text
    # ...and both directories get pointers to the same chain.
    for task in ("sometask", "ops"):
        ptr = (state / "repo" / task / "SESSION_LOG.md").read_text()
        assert "redirect: chains/x-1/SESSION_LOG.md" in ptr
    # Reading from either pointer reports staleness for both workspaces.
    out = json.loads(run(["read", "--state-root", str(state),
                          "--dir", str(state / "repo" / "ops")]).stdout)
    assert len(out["workspaces"]) == 2
    assert out["stale"] is False


def test_history_cap_10_entries(state, repo):
    for i in range(13):
        run(["write", "--state-root", str(state)],
            stdin=payload(repo, history_bullets=[f"entry {i}"]))
    text = canonical_path(state).read_text()
    assert text.count("### ") == 10
    assert "entry 12" in text and "entry 2" not in text


def test_max_3_bullets_rejected(state, repo):
    p = run(["write", "--state-root", str(state)],
            stdin=payload(repo, history_bullets=["a", "b", "c", "d"]))
    assert p.returncode != 0


def test_workspaces_required(state, repo):
    bad = json.loads(payload(repo))
    bad["workspaces"] = []
    p = run(["write", "--state-root", str(state)], stdin=json.dumps(bad))
    assert p.returncode != 0


def test_chain_required(state, repo):
    bad = json.loads(payload(repo))
    bad["chain"] = []
    p = run(["write", "--state-root", str(state)], stdin=json.dumps(bad))
    assert p.returncode != 0


def test_sidecars_folded_and_deleted(state, repo):
    d = pointer_dir(state)
    d.mkdir(parents=True)
    (d / "precompact-20260803T120000Z.md").write_text(
        "---\ncompacted: true\ntrigger: manual\n"
        f"updated_at: {recent_stamp()}\n---\n\nclean\n")
    run(["write", "--state-root", str(state)], stdin=payload(repo))
    text = canonical_path(state).read_text()
    assert "unplanned compaction" in text
    assert not list(d.glob("precompact-*.md"))


def test_current_state_replaced_wholesale(state, repo):
    run(["write", "--state-root", str(state)], stdin=payload(repo, active_work="OLD WORK"))
    run(["write", "--state-root", str(state)], stdin=payload(repo, active_work="NEW WORK"))
    text = canonical_path(state).read_text()
    assert "NEW WORK" in text
    # old value survives only in history, never in Current State
    cs = text.split("## Recent History")[0]
    assert "OLD WORK" not in cs


def test_atomic_no_tmp_litter(state, repo):
    run(["write", "--state-root", str(state)], stdin=payload(repo))
    for d in (canonical_path(state).parent, pointer_dir(state)):
        assert not [p for p in d.iterdir() if ".tmp" in p.name]


def test_age_cap_30_days(state, repo):
    old = (datetime.now().astimezone() - timedelta(days=45))
    stamp = old.strftime("%Y-%m-%dT%H:%M:%S%z")
    run(["write", "--state-root", str(state)], stdin=payload(repo, history_bullets=["ancient"]))
    log = canonical_path(state)
    text = log.read_text()
    text = text.replace(
        text.split("### ")[1].split(" — ")[0], stamp, 1)
    log.write_text(text)
    run(["write", "--state-root", str(state)], stdin=payload(repo, history_bullets=["fresh"]))
    final = log.read_text()
    assert "fresh" in final and "ancient" not in final


def test_legacy_log_still_readable(state, repo):
    """A pre-migration full log (no `redirect`) is treated as already canonical."""
    d = pointer_dir(state)
    d.mkdir(parents=True)
    (d / "SESSION_LOG.md").write_text(
        "---\nschema_version: 1\nupdated_at: 2026-08-01T00:00:00-0400\n"
        "session_id: solo\nwriter: claude-code\nrepo: repo\nbranch: master\n"
        f"head_sha: {head(repo)}\ndirty: false\nchain: [x-1]\n"
        "latest_handoff: none\n---\n\n## Current State\n- Active work: legacy\n"
        "- Blockers: None\n- Next steps:\n  - do a thing\n\n## Recent History\n")
    out = json.loads(run(["read", "--state-root", str(state), "--dir", str(d)]).stdout)
    assert out["exists"] is True
    assert out["legacy_unmigrated"] is True


def test_fold_folds_into_canonical_not_pointer(state, repo):
    run(["write", "--state-root", str(state)], stdin=payload(repo))
    d = pointer_dir(state)
    (d / "precompact-20260803T130000Z.md").write_text(
        "---\ncompacted: true\ntrigger: manual\n"
        f"updated_at: {recent_stamp()}\n---\n\ndirty\n")
    p = run(["fold", "--state-root", str(state), "--dir", str(d)])
    assert p.returncode == 0, p.stderr
    assert "unplanned compaction" in canonical_path(state).read_text()
    assert not list(d.glob("precompact-*.md"))
    # Pointer file itself is untouched by fold.
    assert "redirect:" in (d / "SESSION_LOG.md").read_text()


def test_side_workspace_leaves_owner_chain_alone(state, repo):
    """A repo another chain owns can be recorded without taking its pointer."""
    run(["write", "--state-root", str(state)], stdin=payload(repo))
    d = pointer_dir(state)
    sidecar = d / "precompact-20260803T140000Z.md"
    sidecar.write_text("---\ncompacted: true\ntrigger: manual\n"
                       "updated_at: 2026-08-03T10:00:00-0400\n---\n\nowner's\n")
    side = payload(repo, chain=["y-2"], workspaces=[
        {"repo": "repo", "task": "main", "dir": str(repo), "side": True}])
    p = run(["write", "--state-root", str(state)], stdin=side)
    assert p.returncode == 0, p.stderr
    assert "redirect: chains/x-1/SESSION_LOG.md" in (d / "SESSION_LOG.md").read_text()
    assert sidecar.exists()
    text = canonical_path(state, "y-2").read_text()
    assert "side: true" in text and head(repo) in text
    # The owner moving the repo does not make the side chain's log stale.
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "owner moves"],
                   cwd=repo, check=True)
    out = json.loads(run(["read", "--state-root", str(state),
                          "--dir", str(state / "chains" / "y-2")]).stdout)
    assert out["workspaces"][0]["side"] is True and out["workspaces"][0]["stale"] is True
    assert out["stale"] is False


def test_side_must_be_boolean(state, repo):
    bad = json.loads(payload(repo))
    bad["workspaces"][0]["side"] = "yes"
    p = run(["write", "--state-root", str(state)], stdin=json.dumps(bad))
    assert p.returncode != 0


# --- #1183 (TIER1-MAC-CLIENT-STALE): reader freshness, repo-mirror preference, discover ---------------------


def _write_raw_log(path: Path, *, updated_at: str | None, chain: str, repo_name: str, ws_dir: str,
                   active_work: str, side: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp_line = f"updated_at: {updated_at}\n" if updated_at is not None else ""
    side_line = "  side: true\n" if side else ""
    path.write_text(
        "---\n"
        "schema_version: 2\n"
        f"{stamp_line}"
        "session_id: s1\n"
        "writer: host-seat\n"
        f"chain: [{chain}]\n"
        "latest_handoff: none\n"
        "workspaces:\n"
        f"- repo: {repo_name}\n"
        "  task: main\n"
        f"  dir: {ws_dir}\n"
        "  branch: main\n"
        "  head_sha: deadbeef\n"
        "  dirty: false\n"
        f"{side_line}"
        "---\n\n"
        "## Current State\n"
        f"- Active work: {active_work}\n"
        "- Blockers: None\n"
        "- Next steps:\n"
        "  - verify\n\n"
        "## Recent History\n"
    )


def _make_mirror_repo(repo_root: Path, *, origin_url: str = "https://github.com/frdminc/techno-euphora.git",
                      branch: str = "main") -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(repo_root)], check=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "remote", "add", "origin", origin_url], check=True)
    return repo_root


def _commit_mirror(repo_root: Path, mirror_file: Path, *, set_upstream: bool = True,
                   branch: str = "main") -> None:
    rel = mirror_file.relative_to(repo_root).as_posix()
    subprocess.run(["git", "-C", str(repo_root), "add", "--", rel], check=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-q", "--no-verify", "-m", "mirror"], check=True)
    if set_upstream:
        sha = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                             check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo_root), "update-ref", f"refs/remotes/origin/{branch}", sha], check=True)
        subprocess.run(["git", "-C", str(repo_root), "config", f"branch.{branch}.remote", "origin"], check=True)
        subprocess.run(["git", "-C", str(repo_root), "config", f"branch.{branch}.merge", f"refs/heads/{branch}"], check=True)


def test_1183_read_prefers_fresher_maintained_repo_mirror(state, tmp_path):
    """When out-of-tree state root is stale and an authenticated <src-root>/<repo> mirror is newer, prefer the mirror."""
    src_root = tmp_path / "src"
    repo_root = _make_mirror_repo(src_root / "techno-euphora")
    repo_mirror_dir = repo_root / "agents" / "state" / "handoffs" / "standalone-a276"
    now_utc = datetime.now(timezone.utc)
    old_ts = (now_utc - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    fresh_ts = (now_utc - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    state_chain = state / "chains" / "standalone-a276"
    # Workspace dir is a Linux host path that does not exist on Mac; mirror resolves via --src-root/<repo>.
    _write_raw_log(state_chain / "SESSION_LOG.md", updated_at=old_ts, chain="standalone-a276",
                   repo_name="techno-euphora", ws_dir="/home/dann/src/techno-euphora", active_work="MONTH OLD")
    _write_raw_log(repo_mirror_dir / "SESSION_LOG.md", updated_at=fresh_ts, chain="standalone-a276",
                   repo_name="techno-euphora", ws_dir="/home/dann/src/techno-euphora", active_work="FRESH MIRROR")
    _commit_mirror(repo_root, repo_mirror_dir / "SESSION_LOG.md")

    p = run(["read", "--state-root", str(state), "--dir", str(state_chain), "--src-root", str(src_root)])
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["exists"] is True
    assert out["chain_key"] == "standalone-a276"
    assert out["source"] == "repo_mirror"
    assert out["mirror_newer"] is True
    assert out["age_stale"] is False
    assert out["canonical_path"] == str(repo_mirror_dir / "SESSION_LOG.md")
    assert out["state_root_path"] == str(state_chain / "SESSION_LOG.md")
    assert "FRESH MIRROR" in out["body"]
    assert any("behind maintained repo mirror" in w for w in out["warnings"])

    # With --no-repo-mirror, reads the stale state-root copy and flags age_stale + exit 3 under --strict-fresh.
    p_strict = run(["read", "--state-root", str(state), "--dir", str(state_chain),
                    "--src-root", str(src_root), "--no-repo-mirror", "--strict-fresh"])
    assert p_strict.returncode == 3
    out_strict = json.loads(p_strict.stdout)
    assert out_strict["source"] == "state_root"
    assert out_strict["age_stale"] is True
    assert out_strict["age_days"] >= 30.0
    assert "MONTH OLD" in out_strict["body"]


def test_1183_read_missing_state_root_falls_back_to_explicit_repo_dir_mirror(state, tmp_path):
    """A fresh Mac client with no state-root copy still reads an authenticated repo mirror via --repo-dir."""
    repo_root = _make_mirror_repo(tmp_path / "techno-euphora")
    fresh_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    mirror_file = repo_root / "agents" / "state" / "handoffs" / "standalone-a276" / "SESSION_LOG.md"
    _write_raw_log(mirror_file, updated_at=fresh_ts, chain="standalone-a276",
                   repo_name="techno-euphora", ws_dir="/home/dann/src/techno-euphora", active_work="MIRROR ONLY")
    _commit_mirror(repo_root, mirror_file)

    missing_dir = state / "chains" / "standalone-a276"
    p = run(["read", "--state-root", str(state), "--dir", str(missing_dir), "--repo-dir", str(repo_root)])
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["exists"] is True
    assert out["source"] == "repo_mirror"
    assert out["age_stale"] is False
    assert "MIRROR ONLY" in out["body"]


def test_1183_discover_filters_stale_chains_and_reports_buckets(state, tmp_path):
    """discover hides stale chains by default, resolves fresher repo mirrors, and summarizes all buckets."""
    src_root = tmp_path / "src"
    now = datetime.now().astimezone()
    _write_raw_log(state / "chains" / "fresh-1" / "SESSION_LOG.md",
                   updated_at=(now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S%z"),
                   chain="fresh-1", repo_name="r1", ws_dir=str(tmp_path / "r1"), active_work="active one")
    _write_raw_log(state / "chains" / "stale-old" / "SESSION_LOG.md",
                   updated_at=(now - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%S%z"),
                   chain="stale-old", repo_name="r2", ws_dir=str(tmp_path / "r2"), active_work="ancient")
    _write_raw_log(state / "chains" / "unstamped-1" / "SESSION_LOG.md",
                   updated_at=None,
                   chain="unstamped-1", repo_name="r3", ws_dir=str(tmp_path / "r3"), active_work="no stamp")
    # State copy is stale (30d), but authenticated repo mirror is fresh (1h) -> should appear as fresh via repo_mirror!
    _write_raw_log(state / "chains" / "mirrored-1" / "SESSION_LOG.md",
                   updated_at=(now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S%z"),
                   chain="mirrored-1", repo_name="mirrored-repo", ws_dir="/remote/mirrored-repo", active_work="old state")
    m_repo = _make_mirror_repo(src_root / "mirrored-repo", origin_url="https://github.com/djbclark/mirrored-repo.git")
    m_file = m_repo / "agents" / "state" / "handoffs" / "mirrored-1" / "SESSION_LOG.md"
    _write_raw_log(m_file,
                   updated_at=(datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   chain="mirrored-1", repo_name="mirrored-repo", ws_dir="/remote/mirrored-repo", active_work="fresh mirror")
    _commit_mirror(m_repo, m_file)

    p = run(["discover", "--state-root", str(state), "--src-root", str(src_root)])
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["total"] == 4
    assert out["fresh_count"] == 2
    assert out["stale_count"] == 2
    assert out["buckets"]["<=1d"] == 2
    assert out["buckets"]["31-90d"] == 1
    assert out["buckets"]["unstamped"] == 1
    keys = [c["chain_key"] for c in out["chains"]]
    assert keys == ["mirrored-1", "fresh-1"]  # newest first
    assert out["chains"][0]["source"] == "repo_mirror"
    assert out["chains"][0]["active_work"] == "fresh mirror"

    p_all = run(["discover", "--state-root", str(state), "--src-root", str(src_root), "--include-stale"])
    assert p_all.returncode == 0, p_all.stderr
    out_all = json.loads(p_all.stdout)
    assert len(out_all["chains"]) == 4


def test_1183_future_timestamp_rejected_and_exact_age_precision_preserved(state, tmp_path):
    """Codex P2 / Opus F1: >1h future timestamps never shadow live state or read fresh.
    CodeRabbit: 7d + 4m must classify stale (not round down to 7.0)."""
    src_root = tmp_path / "src"
    now_utc = datetime.now(timezone.utc)

    # 1. Mirror with far-future updated_at must NOT shadow a valid state-root copy.
    state_chain = state / "chains" / "c-future"
    _write_raw_log(state_chain / "SESSION_LOG.md",
                   updated_at=(now_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   chain="c-future", repo_name="repo-f", ws_dir="/remote/repo-f", active_work="LIVE STATE")
    m_repo = _make_mirror_repo(src_root / "repo-f")
    m_file = m_repo / "agents" / "state" / "handoffs" / "c-future" / "SESSION_LOG.md"
    _write_raw_log(m_file,
                   updated_at=(now_utc + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   chain="c-future", repo_name="repo-f", ws_dir="/remote/repo-f", active_work="FUTURE MIRROR")
    _commit_mirror(m_repo, m_file)

    p = run(["read", "--state-root", str(state), "--dir", str(state_chain), "--src-root", str(src_root)])
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["source"] == "state_root"
    assert out["mirror_newer"] is False
    assert "LIVE STATE" in out["body"]
    assert any("more than 1h in the future" in w for w in out["warnings"])

    # 2. State-root log with far-future updated_at is flagged age_stale=True and exits 3 under --strict-fresh.
    fut_state = state / "chains" / "c-future-state"
    _write_raw_log(fut_state / "SESSION_LOG.md",
                   updated_at=(now_utc + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   chain="c-future-state", repo_name="r-none", ws_dir="/remote/r-none", active_work="BAD CLOCK")
    p_fs = run(["read", "--state-root", str(state), "--dir", str(fut_state), "--strict-fresh"])
    assert p_fs.returncode == 3
    out_fs = json.loads(p_fs.stdout)
    assert out_fs["age_stale"] is True
    assert out_fs["age_days"] is None

    # 3. CodeRabbit: 7 days + 4 minutes old rounds display to 7.00, but MUST classify as age_stale=True!
    edge_chain = state / "chains" / "c-edge-7d"
    _write_raw_log(edge_chain / "SESSION_LOG.md",
                   updated_at=(now_utc - timedelta(days=7, minutes=4)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   chain="c-edge-7d", repo_name="r-edge", ws_dir="/remote/r-edge", active_work="JUST OVER 7D")
    p_edge = run(["read", "--state-root", str(state), "--dir", str(edge_chain), "--strict-fresh"])
    assert p_edge.returncode == 3
    out_edge = json.loads(p_edge.stdout)
    assert out_edge["age_stale"] is True


def test_1183_untrusted_mirrors_are_rejected(state, tmp_path):
    """Codex Security P2 + Opus F2/F7: reject untrusted origin, dirty/untracked, symlink, refs/pull/, side ws, and .. key."""
    src_root = tmp_path / "src"
    now_utc = datetime.now(timezone.utc)
    old_ts = (now_utc - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    fresh_ts = (now_utc - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    def _setup(name: str, *, origin_url: str, commit: bool = True, dirty: bool = False,
               symlink: bool = False, pr_ref: bool = False, side: bool = False, chain_val: str | None = None):
        ck = f"c-{name}"
        s_dir = state / "chains" / ck
        _write_raw_log(s_dir / "SESSION_LOG.md", updated_at=old_ts, chain=chain_val or ck,
                       repo_name=name, ws_dir=f"/remote/{name}", active_work="STATE COPY", side=side)
        r_root = _make_mirror_repo(src_root / name, origin_url=origin_url)
        m_file = r_root / "agents" / "state" / "handoffs" / ck / "SESSION_LOG.md"
        if symlink:
            target = tmp_path / f"{name}-outside.md"
            _write_raw_log(target, updated_at=fresh_ts, chain=ck, repo_name=name,
                           ws_dir=f"/remote/{name}", active_work="SYMLINK MIRROR")
            m_file.parent.mkdir(parents=True, exist_ok=True)
            m_file.symlink_to(target)
        else:
            _write_raw_log(m_file, updated_at=fresh_ts, chain=ck, repo_name=name,
                           ws_dir=f"/remote/{name}", active_work="MIRROR COPY")
        if commit and not symlink:
            _commit_mirror(r_root, m_file)
        elif not symlink:
            # Make an initial committed file + refs/remotes/origin/main upstream so
            # upstream verification passes and reaches the untracked-file check for m_file.
            base = r_root / "README.md"
            base.write_text("# base\n")
            _commit_mirror(r_root, base)
        if dirty:
            m_file.write_text(m_file.read_text() + "\n# dirty\n")
        if pr_ref:
            subprocess.run(["git", "-C", str(r_root), "config", "branch.main.merge", "refs/pull/42/head"], check=True)
        p = run(["read", "--state-root", str(state), "--dir", str(s_dir), "--src-root", str(src_root)])
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)

    # 1. Untrusted external origin (fork/third-party repo)
    o_ext = _setup("ext", origin_url="https://github.com/stranger/ext.git")
    assert o_ext["source"] == "state_root" and any("untrusted origin" in w for w in o_ext["warnings"])

    # 2. Untracked mirror file in a trusted repo
    o_untr = _setup("untr", origin_url="https://github.com/djbclark/untr.git", commit=False)
    assert o_untr["source"] == "state_root" and any("untracked" in w for w in o_untr["warnings"])

    # 3. Dirty working-tree modification to tracked mirror file
    o_dirty = _setup("dirty", origin_url="https://github.com/djbclark/dirty.git", dirty=True)
    assert o_dirty["source"] == "state_root" and any("uncommitted" in w for w in o_dirty["warnings"])

    # 4. Symlinked mirror file
    o_sym = _setup("sym", origin_url="https://github.com/djbclark/sym.git", symlink=True)
    assert o_sym["source"] == "state_root" and any("symlink" in w for w in o_sym["warnings"])

    # 5. Checked-out PR branch (refs/pull/42/head)
    o_pr = _setup("prref", origin_url="https://github.com/djbclark/prref.git", pr_ref=True)
    assert o_pr["source"] == "state_root" and any("pull-request ref" in w for w in o_pr["warnings"])

    # 6. Side workspace mirror is never consulted automatically
    o_side = _setup("sidews", origin_url="https://github.com/djbclark/sidews.git", side=True)
    assert o_side["source"] == "state_root" and o_side["mirror_path"] is None

    # 7. Path-traversal chain key ".." is rejected
    o_dot = _setup("dotdot", origin_url="https://github.com/djbclark/dotdot.git", chain_val="..")
    assert o_dot["source"] == "state_root" and o_dot["chain_key"] is None

    # 8. Opus R2 F1: gh pr checkout fork-PR shape (origin=djbclark, branch.remote/pushRemote=fork URL) -> rejected!
    ck_fork = "c-ghfork"
    s_fork = state / "chains" / ck_fork
    _write_raw_log(s_fork / "SESSION_LOG.md", updated_at=old_ts, chain=ck_fork,
                   repo_name="ghfork", ws_dir="/remote/ghfork", active_work="STATE COPY")
    r_fork = _make_mirror_repo(src_root / "ghfork", origin_url="https://github.com/djbclark/ghfork.git", branch="attacker-feature")
    m_fork = r_fork / "agents" / "state" / "handoffs" / ck_fork / "SESSION_LOG.md"
    _write_raw_log(m_fork, updated_at=fresh_ts, chain=ck_fork, repo_name="ghfork",
                   ws_dir="/remote/ghfork", active_work="FORK PR INJECTION")
    _commit_mirror(r_fork, m_fork, set_upstream=False, branch="attacker-feature")
    subprocess.run(["git", "-C", str(r_fork), "config", "branch.attacker-feature.remote", "https://github.com/evil/ghfork.git"], check=True)
    subprocess.run(["git", "-C", str(r_fork), "config", "branch.attacker-feature.pushRemote", "https://github.com/evil/ghfork.git"], check=True)
    subprocess.run(["git", "-C", str(r_fork), "config", "branch.attacker-feature.merge", "refs/heads/feature"], check=True)
    o_ghfork = json.loads(run(["read", "--state-root", str(state), "--dir", str(s_fork), "--src-root", str(src_root)]).stdout)
    assert o_ghfork["source"] == "state_root" and any("untrusted remote" in w for w in o_ghfork["warnings"])

    # 9. Opus R2 F1: no-upstream refspec checkout (git fetch origin pull/N/head:pr-N) -> rejected!
    ck_noup = "c-noup"
    s_noup = state / "chains" / ck_noup
    _write_raw_log(s_noup / "SESSION_LOG.md", updated_at=old_ts, chain=ck_noup,
                   repo_name="noup", ws_dir="/remote/noup", active_work="STATE COPY")
    r_noup = _make_mirror_repo(src_root / "noup", origin_url="https://github.com/djbclark/noup.git", branch="pr-99")
    m_noup = r_noup / "agents" / "state" / "handoffs" / ck_noup / "SESSION_LOG.md"
    _write_raw_log(m_noup, updated_at=fresh_ts, chain=ck_noup, repo_name="noup",
                   ws_dir="/remote/noup", active_work="NO UPSTREAM PR")
    _commit_mirror(r_noup, m_noup, set_upstream=False, branch="pr-99")
    o_noup = json.loads(run(["read", "--state-root", str(state), "--dir", str(s_noup), "--src-root", str(src_root)]).stdout)
    assert o_noup["source"] == "state_root" and any("refs/remotes/origin/" in w for w in o_noup["warnings"])

    # 10. Opus R2 F1: local-only commit whose mirror blob differs from origin/main -> rejected!
    ck_unpushed = "c-unpushed"
    s_unpushed = state / "chains" / ck_unpushed
    _write_raw_log(s_unpushed / "SESSION_LOG.md", updated_at=old_ts, chain=ck_unpushed,
                   repo_name="unpushed", ws_dir="/remote/unpushed", active_work="STATE COPY")
    r_unp = _make_mirror_repo(src_root / "unpushed", origin_url="https://github.com/djbclark/unpushed.git")
    m_unp = r_unp / "agents" / "state" / "handoffs" / ck_unpushed / "SESSION_LOG.md"
    _write_raw_log(m_unp, updated_at=old_ts, chain=ck_unpushed, repo_name="unpushed",
                   ws_dir="/remote/unpushed", active_work="OLD ORIGIN BLOB")
    _commit_mirror(r_unp, m_unp, set_upstream=True)
    # Overwrite & commit locally without advancing refs/remotes/origin/main
    _write_raw_log(m_unp, updated_at=fresh_ts, chain=ck_unpushed, repo_name="unpushed",
                   ws_dir="/remote/unpushed", active_work="UNPUSHED LOCAL BLOB")
    _commit_mirror(r_unp, m_unp, set_upstream=False)
    o_unp = json.loads(run(["read", "--state-root", str(state), "--dir", str(s_unpushed), "--src-root", str(src_root)]).stdout)
    assert o_unp["source"] == "state_root" and any("does not match trusted origin upstream" in w for w in o_unp["warnings"])

    # 11. Opus R2 F2: cross-product forgejo.mit.edu/frdminc rejected; forgejo.mit.edu/djbclark accepted!
    o_fbad = _setup("fbad", origin_url="https://forgejo.mit.edu/frdminc/fbad.git")
    assert o_fbad["source"] == "state_root" and any("untrusted origin" in w for w in o_fbad["warnings"])
    o_fgood = _setup("fgood", origin_url="https://forgejo.mit.edu/djbclark/fgood.git")
    assert o_fgood["source"] == "repo_mirror"

    # 12. Opus R2 F3: plaintext http:// and git:// schemes rejected!
    o_http = _setup("httpplain", origin_url="http://github.com/djbclark/httpplain.git")
    assert o_http["source"] == "state_root" and any("plaintext" in w for w in o_http["warnings"])
    o_git = _setup("gitplain", origin_url="git://github.com/djbclark/gitplain.git")
    assert o_git["source"] == "state_root" and any("plaintext" in w for w in o_git["warnings"])

    # 13. Opus R3 N1: custom PR-fetch refspec (+refs/pull/*/head:refs/remotes/origin/pr/*) + tracking checkout -> rejected!
    ck_prspec = "c-prspec"
    s_prspec = state / "chains" / ck_prspec
    _write_raw_log(s_prspec / "SESSION_LOG.md", updated_at=old_ts, chain=ck_prspec,
                   repo_name="prspec", ws_dir="/remote/prspec", active_work="STATE COPY")
    r_prspec = _make_mirror_repo(src_root / "prspec", origin_url="https://github.com/djbclark/prspec.git")
    m_prspec = r_prspec / "agents" / "state" / "handoffs" / ck_prspec / "SESSION_LOG.md"
    _write_raw_log(m_prspec, updated_at=fresh_ts, chain=ck_prspec, repo_name="prspec",
                   ws_dir="/remote/prspec", active_work="PR REFSPEC ATTACK")
    _commit_mirror(r_prspec, m_prspec, set_upstream=False)
    head_sha = subprocess.run(["git", "-C", str(r_prspec), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(r_prspec), "config", "--add", "remote.origin.fetch", "+refs/pull/*/head:refs/remotes/origin/pr/*"], check=True)
    subprocess.run(["git", "-C", str(r_prspec), "update-ref", "refs/remotes/origin/pr/5", head_sha], check=True)
    subprocess.run(["git", "-C", str(r_prspec), "checkout", "-q", "-t", "origin/pr/5"], check=True)
    o_prspec = json.loads(run(["read", "--state-root", str(state), "--dir", str(s_prspec), "--src-root", str(src_root)]).stdout)
    assert o_prspec["source"] == "state_root" and any("non-branch refspec" in w for w in o_prspec["warnings"])

    # 14. Opus R3 III 1b: skip-worktree working-tree edit -> rejected by on-disk blob hash check!
    ck_skip = "c-skipwt"
    s_skip = state / "chains" / ck_skip
    _write_raw_log(s_skip / "SESSION_LOG.md", updated_at=old_ts, chain=ck_skip,
                   repo_name="skipwt", ws_dir="/remote/skipwt", active_work="STATE COPY")
    r_skip = _make_mirror_repo(src_root / "skipwt", origin_url="https://github.com/djbclark/skipwt.git")
    m_skip = r_skip / "agents" / "state" / "handoffs" / ck_skip / "SESSION_LOG.md"
    _write_raw_log(m_skip, updated_at=old_ts, chain=ck_skip, repo_name="skipwt",
                   ws_dir="/remote/skipwt", active_work="CLEAN COMMITTED")
    _commit_mirror(r_skip, m_skip, set_upstream=True)
    rel_skip = m_skip.relative_to(r_skip).as_posix()
    subprocess.run(["git", "-C", str(r_skip), "update-index", "--skip-worktree", "--", rel_skip], check=True)
    _write_raw_log(m_skip, updated_at=fresh_ts, chain=ck_skip, repo_name="skipwt",
                   ws_dir="/remote/skipwt", active_work="SKIP WORKTREE EDIT")
    o_skip = json.loads(run(["read", "--state-root", str(state), "--dir", str(s_skip), "--src-root", str(src_root)]).stdout)
    assert o_skip["source"] == "state_root" and any("does not match trusted origin upstream" in w for w in o_skip["warnings"])


def test_1183_rejects_invalid_max_age_days(state):
    for bad in ("-1", "inf", "nan"):
        p = run(["discover", "--state-root", str(state), "--max-age-days", bad])
        assert p.returncode == 1
        assert "--max-age-days" in p.stderr

