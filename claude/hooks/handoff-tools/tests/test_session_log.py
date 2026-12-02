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
                   active_work: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp_line = f"updated_at: {updated_at}\n" if updated_at is not None else ""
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
        "---\n\n"
        "## Current State\n"
        f"- Active work: {active_work}\n"
        "- Blockers: None\n"
        "- Next steps:\n"
        "  - verify\n\n"
        "## Recent History\n"
    )


def test_1183_read_prefers_fresher_maintained_repo_mirror(state, tmp_path):
    """When out-of-tree state root is stale and <src-root>/<repo>/agents/state/handoffs/<chain> is newer, prefer the mirror."""
    src_root = tmp_path / "src"
    repo_mirror_dir = src_root / "techno-euphora" / "agents" / "state" / "handoffs" / "standalone-a276"
    now_utc = datetime.now(timezone.utc)
    old_ts = (now_utc - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    fresh_ts = (now_utc - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    state_chain = state / "chains" / "standalone-a276"
    # Workspace dir is a Linux host path that does not exist on Mac; mirror resolves via --src-root/<repo>.
    _write_raw_log(state_chain / "SESSION_LOG.md", updated_at=old_ts, chain="standalone-a276",
                   repo_name="techno-euphora", ws_dir="/home/dann/src/techno-euphora", active_work="MONTH OLD")
    _write_raw_log(repo_mirror_dir / "SESSION_LOG.md", updated_at=fresh_ts, chain="standalone-a276",
                   repo_name="techno-euphora", ws_dir="/home/dann/src/techno-euphora", active_work="FRESH MIRROR")

    p = run(["read", "--state-root", str(state), "--dir", str(state_chain), "--src-root", str(src_root)])
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["exists"] is True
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
    """A fresh Mac client with no state-root copy still reads the repo mirror via --repo-dir."""
    repo_root = tmp_path / "techno-euphora"
    fresh_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    mirror_file = repo_root / "agents" / "state" / "handoffs" / "standalone-a276" / "SESSION_LOG.md"
    _write_raw_log(mirror_file, updated_at=fresh_ts, chain="standalone-a276",
                   repo_name="techno-euphora", ws_dir="/home/dann/src/techno-euphora", active_work="MIRROR ONLY")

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
    # State copy is stale (30d), but repo mirror is fresh (1h) -> should appear as fresh via repo_mirror!
    _write_raw_log(state / "chains" / "mirrored-1" / "SESSION_LOG.md",
                   updated_at=(now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S%z"),
                   chain="mirrored-1", repo_name="mirrored-repo", ws_dir="/remote/mirrored-repo", active_work="old state")
    _write_raw_log(src_root / "mirrored-repo" / "agents" / "state" / "handoffs" / "mirrored-1" / "SESSION_LOG.md",
                   updated_at=(datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                   chain="mirrored-1", repo_name="mirrored-repo", ws_dir="/remote/mirrored-repo", active_work="fresh mirror")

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


def test_1183_rejects_invalid_max_age_days(state):
    for bad in ("-1", "inf", "nan"):
        p = run(["discover", "--state-root", str(state), "--max-age-days", bad])
        assert p.returncode == 1
        assert "--max-age-days" in p.stderr

