"""Phase 2D CLI wiring tests for `bin/ade_lead_of.py` (`ensure`) and `bin/ade_self_session.py` (`handoff`/`accept`/`rollback-fleet`)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import uuid
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))

import ade_fleet_leads as afl  # noqa: E402
import ade_lead_of as lead_of  # noqa: E402
import ade_self_session as ss  # noqa: E402
from test_ade_lead_succession import A, B  # noqa: E402


class _MockLeadStore:
    """In-memory atomic NATS CAS store for Phase 2D CLI wiring tests."""

    def __init__(self) -> None:
        self.seq = 0
        self.records: dict[str, tuple[int, dict[str, Any]]] = {}

    def get_lead(self, repo: str) -> tuple[int, dict[str, Any] | None, str | None]:
        cur = self.records.get(repo)
        if cur is None:
            return 0, None, None
        return cur[0], copy.deepcopy(cur[1]), None

    def cas_lead(self, repo: str, expected_seq: int, record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        cur = self.records.get(repo)
        cur_seq = cur[0] if cur is not None else 0
        if expected_seq != cur_seq:
            raise afl.FleetLeadConflictError(f"CAS mismatch: expected {expected_seq}, got {cur_seq}")
        self.seq += 1
        self.records[repo] = (self.seq, copy.deepcopy(record))
        return self.seq, copy.deepcopy(record)

    def list_leads(self) -> tuple[list[dict[str, Any]], str | None]:
        return [copy.deepcopy(v[1]) for v in self.records.values()], None


def _init_clean_git_repo(tmp_path: Path, name: str = "demo") -> Path:
    remote = tmp_path / f"{name}-origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)
    return repo


# --- Part 1: `ade-lead-of ensure` fleet CAS wiring -------------------------------------------------------------------


def test_launch_top_level_lead_stamps_headless_remote_host_and_creating_attempt():
    seen: dict[str, Any] = {}
    new_id = str(uuid.uuid4())

    def _runner(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, json.dumps({"agentId": new_id}), "")

    got = lead_of.launch_top_level_lead(
        "demo",
        cwd="/repo/demo",
        flags=["--provider", "codex/gpt-5", "--no-wait"],
        brief="STANDBY",
        predecessor=A,
        remote_host="srv_VPS",
        creating_attempt="ens-123",
        runner=_runner,
    )
    assert got == new_id
    argv = seen["argv"]
    assert argv[:4] == ["paseo", "--host", "srv_VPS", "run"]
    assert "ade.lead_mode=headless" in argv
    assert "ade.creating_attempt=ens-123" in argv
    assert f"ade.predecessor={A}" in argv

    with pytest.raises(lead_of.EnsureError, match="invalid remote_host"):
        lead_of.launch_top_level_lead(
            "demo", cwd="/repo/demo", flags=[], brief="B", predecessor=None, remote_host="--evil", runner=_runner
        )


def test_ensure_repo_lead_fleet_cas_standby_commit_activate_and_pins(tmp_path: Path):
    store = _MockLeadStore()
    repo_dir = tmp_path / "demo"
    repo_dir.mkdir()
    home = tmp_path / "paseo-home"
    home.mkdir()
    state = tmp_path / "state"
    rdir = state / "repo-leads"
    env = {"HOME": str(tmp_path), "PASEO_HOME": str(home), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC", "ADE_LOCAL_HOST": "bigmac"}

    now_box = [1_700_000_000_000]
    events: list[str] = []
    launched_id = str(uuid.uuid4())
    activated: list[tuple[str, str, str | None]] = []
    archived: list[tuple[str, str | None]] = []

    def _plan(repo, *, cwd, lead_hint, env=None):
        events.append("plan")
        return ["--provider", "claude/opus", "--no-wait"]

    def _launch(repo, *, cwd, flags, brief, predecessor, paseo="paseo", env=None):
        events.append("launch_standby")
        assert "STANDBY" in brief
        # During standby launch, store MUST still be in `creating` state!
        _, cur, _ = store.get_lead(repo)
        assert cur is not None and cur["state"] == "creating"
        return launched_id

    def _activate(agent_id, brief, *, paseo="paseo", remote_host=None, env=None):
        events.append("activate")
        # Activation MUST happen ONLY AFTER CAS commits `active`!
        _, cur, _ = store.get_lead("demo")
        assert cur is not None and cur["state"] == "active" and cur["owner"]["agent_id"] == agent_id
        activated.append((agent_id, brief, remote_host))

    def _archive(agent_id, *, paseo="paseo", remote_host=None, env=None):
        archived.append((agent_id, remote_host))
        return True

    # 1. Dry-run is strictly read-only and reports selected remote host.
    dr = lead_of.ensure_repo_lead(
        "demo",
        inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
        list_agents=lambda: [],
        plan=_plan,
        launch=_launch,
        cwd=str(repo_dir),
        dry_run=True,
        state_dir=state,
        repo_leads_dir=rdir,
        home=home,
        env=env,
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_inspect_owner=lambda _o: "absent",
        fleet_now_ms=lambda: now_box[0],
    )
    assert dr["status"] == "dry-run" and dr["target_host"] == "vps-hub" and dr["target_server_id"] == "srv_VPS"
    assert store.get_lead("demo") == (0, None, None)

    # 2. Live ensure executes standby-before-CAS -> commit -> activate in strict order!
    events.clear()
    opened = lead_of.ensure_repo_lead(
        "demo",
        inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
        list_agents=lambda: [],
        plan=_plan,
        launch=_launch,
        cwd=str(repo_dir),
        state_dir=state,
        repo_leads_dir=rdir,
        home=home,
        env=env,
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_inspect_owner=lambda _o: "absent",
        fleet_activate=_activate,
        fleet_archive=_archive,
        fleet_now_ms=lambda: now_box[0],
    )
    assert opened["status"] == "opened" and opened["lead"] == launched_id and opened["host"] == "vps-hub"
    assert events == ["plan", "launch_standby", "activate"]
    assert len(activated) == 1 and activated[0][2] == "srv_VPS" and "STANDBY" not in activated[0][1]
    assert archived == []

    # 3. Second ensure observes active remote lead without running plan or launch!
    events.clear()
    live = lead_of.ensure_repo_lead(
        "demo",
        inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
        list_agents=lambda: [],
        plan=_plan,
        launch=_launch,
        cwd=str(repo_dir),
        state_dir=state,
        repo_leads_dir=rdir,
        home=home,
        env=env,
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_inspect_owner=lambda o: "live" if o["agent_id"] == launched_id else "absent",
        fleet_now_ms=lambda: now_box[0] + 5_000,
    )
    assert live["status"] == "live" and live["lead"] == launched_id and live["source"] == "fleet-leads"
    assert events == []

    # 4. Unreachable active owner fails closed (`EnsureError`).
    with pytest.raises(lead_of.EnsureError, match="owner_unreachable"):
        lead_of.ensure_repo_lead(
            "demo",
            inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
            list_agents=lambda: [],
            plan=_plan,
            launch=_launch,
            cwd=str(repo_dir),
            state_dir=state,
            repo_leads_dir=rdir,
            home=home,
            env=env,
            fleet_lead_client=store,
            fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
            fleet_inspect_owner=lambda _o: "unreachable",
            fleet_now_ms=lambda: now_box[0] + 6_000,
        )


def test_ensure_repo_lead_aborts_and_archives_orphan_standby_on_commit_conflict(tmp_path: Path):
    store = _MockLeadStore()
    repo_dir = tmp_path / "demo"
    repo_dir.mkdir()
    home = tmp_path / "paseo-home"
    home.mkdir()
    state = tmp_path / "state"
    rdir = state / "repo-leads"
    env = {"HOME": str(tmp_path), "PASEO_HOME": str(home), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC", "ADE_LOCAL_HOST": "bigmac"}
    now_box = [1_700_000_000_000]
    orphan_id = str(uuid.uuid4())
    activated: list[str] = []
    archived: list[tuple[str, str | None]] = []

    def _slow_launch(repo, *, cwd, flags, brief, predecessor, paseo="paseo", env=None):
        # Advance clock past the 90 s creation fence before commit_lead_create runs!
        now_box[0] += 95_000
        return orphan_id

    with pytest.raises(lead_of.EnsureError, match="aborted_orphan"):
        lead_of.ensure_repo_lead(
            "demo",
            inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
            list_agents=lambda: [],
            plan=lambda *a, **k: ["--provider", "claude/opus", "--no-wait"],
            launch=_slow_launch,
            cwd=str(repo_dir),
            state_dir=state,
            repo_leads_dir=rdir,
            home=home,
            env=env,
            fleet_lead_client=store,
            fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
            fleet_inspect_owner=lambda _o: "absent",
            fleet_activate=lambda aid, *a, **k: activated.append(aid),
            fleet_archive=lambda aid, *, remote_host=None, **k: (archived.append((aid, remote_host)) or True),
            fleet_now_ms=lambda: now_box[0],
        )
    assert activated == []
    assert archived == [(orphan_id, "srv_VPS")]


def test_ensure_repo_lead_respects_local_pin_and_in_progress(tmp_path: Path):
    store = _MockLeadStore()
    repo_dir = tmp_path / "pinned"
    repo_dir.mkdir()
    (repo_dir / ".ade").mkdir()
    (repo_dir / ".ade" / "fleet.toml").write_text('schema = 1\nlead_host = "local"\n', encoding="utf-8")
    home = tmp_path / "paseo-home"
    home.mkdir()
    state = tmp_path / "state"
    rdir = state / "repo-leads"
    env = {"HOME": str(tmp_path), "PASEO_HOME": str(home), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC", "ADE_LOCAL_HOST": "bigmac"}

    dr = lead_of.ensure_repo_lead(
        "pinned",
        inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
        list_agents=lambda: [],
        plan=lambda *a, **k: ["--provider", "claude/opus", "--no-wait"],
        launch=lambda *a, **k: B,
        cwd=str(repo_dir),
        dry_run=True,
        state_dir=state,
        repo_leads_dir=rdir,
        home=home,
        env=env,
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_inspect_owner=lambda _o: "absent",
    )
    assert dr["status"] == "dry-run" and dr["target_host"] == "bigmac" and dr["target_server_id"] == "srv_BIGMAC"

    # Seed an active in-progress creation -> returns `in_progress` without launching!
    t0 = 1_700_000_000_000
    store.cas_lead("pinned", 0, {
        "repo": "pinned", "epoch": 1, "state": "creating", "owner": None,
        "candidate": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": None, "attempt_id": "att-1", "fence_deadline_ms": t0 + 90_000},
        "predecessor": None,
    })
    res = lead_of.ensure_repo_lead(
        "pinned",
        inspect=lambda _i: (_ for _ in ()).throw(LookupError()),
        list_agents=lambda: [],
        plan=lambda *a, **k: pytest.fail("plan should not run while in_progress"),
        launch=lambda *a, **k: pytest.fail("launch should not run while in_progress"),
        cwd=str(repo_dir),
        state_dir=state,
        repo_leads_dir=rdir,
        home=home,
        env=env,
        fleet_lead_client=store,
        fleet_now_ms=lambda: t0 + 10_000,
    )
    assert res["status"] == "in_progress" and res["state"] == "creating"


# --- Part 2: `ade-self-session` cross-host handoff, accept CAS, rollback, Tier-1 SESSION_LOG.md ---------------------


def _make_self_session_runner(pred_id: str, succ_id: str, cwd: str, pred_labels: dict[str, str], seen_runs: list[list[str]]):
    def _runner(cmd, **kw):
        if cmd and cmd[0] == "git":
            return subprocess.run(cmd, **kw)
        seen_runs.append(list(cmd))
        # Strip leading `paseo (--home H | --host S) --json`
        rest = list(cmd[1:])
        while rest and rest[0] in ("--home", "--host", "--json"):
            if rest[0] in ("--home", "--host"):
                rest = rest[2:]
            else:
                rest = rest[1:]
        if rest[:2] == ["agent", "inspect"]:
            aid = rest[2]
            if aid == pred_id:
                row = {
                    "Id": pred_id, "Provider": "codex", "Model": "gpt-5", "Mode": "full-access",
                    "AvailableModes": [{"id": "full-access"}],
                    "Status": "idle", "Archived": False, "Cwd": cwd, "WorkspaceId": "wks_0123456789abcdef",
                    "Name": "Lead demo", "ParentAgentId": None, "PendingPermissions": [], "Labels": pred_labels,
                }
            else:
                row = {
                    "Id": succ_id, "Provider": "codex", "Model": "gpt-5", "Mode": "full-access",
                    "AvailableModes": [{"id": "full-access"}],
                    "Status": "idle", "Archived": False, "Cwd": cwd, "WorkspaceId": "wks_fedcba9876543210",
                    "Name": "Lead demo", "ParentAgentId": None, "PendingPermissions": [],
                    "Labels": {"ade.lead_mode": "headless", "ade.predecessor": pred_id},
                }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(row), "")
        if rest[:2] == ["agent", "ls"]:
            if "--label" in rest:
                lbl = rest[rest.index("--label") + 1]
                if lbl.startswith("ade.handoff="):
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps([{"id": succ_id, "status": "idle", "workspaceId": "wks_fedcba9876543210"}]), ""
                    )
                return subprocess.CompletedProcess(cmd, 0, json.dumps([]), "")
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps([{"id": pred_id, "status": "idle", "workspaceId": "wks_0123456789abcdef", "labels": pred_labels}]),
                "",
            )
        if rest[:2] == ["workspace", "ls"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps([{"id": "wks_0123456789abcdef", "name": "LEAD demo"}]), ""
            )
        if rest[:2] == ["provider", "ls"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps([{"provider": "codex", "status": "available", "enabled": True, "modes": [{"id": "full-access"}]}]),
                "",
            )
        if rest[:2] == ["agent", "run"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"agentId": succ_id, "status": "created"}), "")
        if rest[:2] == ["agent", "update"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({}), "")

    return _runner


def test_self_session_cross_host_handoff_accept_cas_tier1_and_fenced_rollback(tmp_path: Path):
    repo = _init_clean_git_repo(tmp_path, "demo")
    checkpoint = tmp_path / "checkpoint.md"
    checkpoint.write_text("# Checkpoint\n\nAll work pushed.\n", encoding="utf-8")

    # Create out-of-tree Tier-1 SESSION_LOG.md with redirect pointer.
    handoffs = tmp_path / "handoffs"
    (handoffs / "demo" / "main").mkdir(parents=True)
    (handoffs / "chains" / "demo-chain").mkdir(parents=True)
    (handoffs / "demo" / "main" / "SESSION_LOG.md").write_text("---\nredirect: chains/demo-chain/SESSION_LOG.md\n---\n", encoding="utf-8")
    (handoffs / "chains" / "demo-chain" / "SESSION_LOG.md").write_text("# Tier-1 State\nClean.\n", encoding="utf-8")

    claims_dir = tmp_path / "claims"
    reports_dir = tmp_path / "reports"
    claims_dir.mkdir()
    reports_dir.mkdir()
    state = tmp_path / "ss-state"
    home_bigmac = tmp_path / "paseo-bigmac"
    home_vps = tmp_path / "paseo-vps"
    home_bigmac.mkdir()
    home_vps.mkdir()

    store = _MockLeadStore()
    t0 = 1_700_000_000_000
    now_box = [t0]
    store.cas_lead("demo", 0, {
        "repo": "demo", "epoch": 1, "state": "active",
        "owner": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
        "candidate": None, "predecessor": None,
    })

    # 1. Unlabeled human chat (no --headless, no ade.lead_mode=headless) falls back cleanly to local!
    seen_unlab: list[list[str]] = []
    env_unlab = {
        "HOME": str(tmp_path), "PASEO_AGENT_ID": A, "PASEO_WORKSPACE_ID": "wks_0123456789abcdef",
        "ADE_LOCAL_SERVER_ID": "srv_BIGMAC", "ADE_LOCAL_HOST": "bigmac", "ADE_SELF_SESSION_SKIP_QUOTA": "1",
    }
    svc_unlab = ss.Service(
        tmp_path / "ss-unlab", home_bigmac, env=env_unlab,
        runner=_make_self_session_runner(A, B, str(repo), {}, seen_unlab),
        quota_checker=lambda *_a, **_k: {"ok": True},
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_now_ms=lambda: now_box[0],
        fleet_claims_dir=claims_dir,
        fleet_reports_dir=reports_dir,
        fleet_handoffs_dir=handoffs,
    )
    rec_unlab = svc_unlab.handoff(checkpoint, quiesced=True, headless=False, migrate_host="auto")
    assert rec_unlab["fleet_migration"]["outcome"] == "local_fallback"
    assert "lead_not_headless_opt_in" in rec_unlab["fleet_migration"]["blockers"]
    assert "fleet_transfer" not in rec_unlab
    assert "ade.lead_mode" not in rec_unlab["identity"]["labels"]
    run_cmd_unlab = [c for c in seen_unlab if "run" in c][0]
    assert "--host" not in run_cmd_unlab

    # 2. Clean headless lead with `--headless --migrate-host auto` fences P -> transferring, bundles Tier-1, launches on srv_VPS!
    seen_remote: list[list[str]] = []
    svc_pred = ss.Service(
        state, home_bigmac, env=env_unlab,
        runner=_make_self_session_runner(A, B, str(repo), {"ade.lead_mode": "headless"}, seen_remote),
        quota_checker=lambda *_a, **_k: {"ok": True},
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_now_ms=lambda: now_box[0],
        fleet_claims_dir=claims_dir,
        fleet_reports_dir=reports_dir,
        fleet_handoffs_dir=handoffs,
    )
    rec_remote = svc_pred.handoff(checkpoint, quiesced=True, headless=True, migrate_host="auto")
    assert rec_remote["status"] == "awaiting-ack"
    assert rec_remote["fleet_migration"]["outcome"] == "remote_transfer"
    ft = rec_remote["fleet_transfer"]
    assert ft["repo"] == "demo" and ft["epoch"] == 1 and ft["target_host"] == "vps-hub" and ft["target_server_id"] == "srv_VPS"
    assert ft["tier1_session_log"]["rel_canonical"] == "chains/demo-chain/SESSION_LOG.md"
    assert rec_remote["identity"]["labels"]["ade.lead_mode"] == "headless"
    assert rec_remote["identity"]["labels"]["ade.predecessor_server"] == "srv_BIGMAC"
    run_cmd = [c for c in seen_remote if "run" in c][0]
    assert run_cmd[:3] == ["paseo", "--host", "srv_VPS"]
    _, cur_store, _ = store.get_lead("demo")
    assert cur_store is not None and cur_store["state"] == "transferring"

    # 3. Successor B on `vps-hub` (different PASEO_HOME!) runs `accept` -> atomic CAS commits epoch 2!
    ack_file = state / "ack.json"
    ack_file.write_text(json.dumps({
        "token": rec_remote["token"],
        "checkpoint_sha256": rec_remote["checkpoint_sha256"],
        "head": rec_remote["head"],
        "next_action": "Resume demo on vps-hub",
    }), encoding="utf-8")
    env_succ = {
        "HOME": str(tmp_path), "PASEO_AGENT_ID": B, "ADE_LOCAL_SERVER_ID": "srv_VPS",
        "ADE_LOCAL_HOST": "vps-hub",
    }
    svc_succ = ss.Service(
        state, home_vps, env=env_succ,
        runner=_make_self_session_runner(A, B, str(repo), {"ade.lead_mode": "headless"}, []),
        fleet_lead_client=store,
        fleet_now_ms=lambda: now_box[0] + 5_000,
    )
    rec_acc = svc_succ.accept(Path(rec_remote["record"]), ack_file)
    assert rec_acc["status"] == "acknowledged"
    assert rec_acc["fleet_transfer"]["accepted_epoch"] == 2
    _, after_acc, _ = store.get_lead("demo")
    assert after_acc is not None and after_acc["state"] == "active" and after_acc["epoch"] == 2
    assert after_acc["owner"]["agent_id"] == B and after_acc["predecessor"]["agent_id"] == A


def test_self_session_fleet_rollback_after_deadline_fences_late_accept(tmp_path: Path):
    repo = _init_clean_git_repo(tmp_path, "demo")
    checkpoint = tmp_path / "checkpoint.md"
    checkpoint.write_text("# Checkpoint\n", encoding="utf-8")
    claims_dir = tmp_path / "claims"
    reports_dir = tmp_path / "reports"
    claims_dir.mkdir()
    reports_dir.mkdir()
    state = tmp_path / "ss-rb"
    home_bigmac = tmp_path / "paseo-bigmac"
    home_vps = tmp_path / "paseo-vps"
    home_bigmac.mkdir()
    home_vps.mkdir()

    store = _MockLeadStore()
    t0 = 1_700_000_000_000
    now_box = [t0]
    store.cas_lead("demo", 0, {
        "repo": "demo", "epoch": 1, "state": "active",
        "owner": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
        "candidate": None, "predecessor": None,
    })

    env_pred = {
        "HOME": str(tmp_path), "PASEO_AGENT_ID": A, "PASEO_WORKSPACE_ID": "wks_0123456789abcdef",
        "ADE_LOCAL_SERVER_ID": "srv_BIGMAC", "ADE_LOCAL_HOST": "bigmac",
    }
    svc_pred = ss.Service(
        state, home_bigmac, env=env_pred,
        runner=_make_self_session_runner(A, B, str(repo), {"ade.lead_mode": "headless"}, []),
        quota_checker=lambda *_a, **_k: {"ok": True},
        fleet_lead_client=store,
        fleet_host_selector=lambda _r, _c: ("vps-hub", "srv_VPS"),
        fleet_now_ms=lambda: now_box[0],
        fleet_claims_dir=claims_dir,
        fleet_reports_dir=reports_dir,
    )
    rec = svc_pred.handoff(checkpoint, quiesced=True, headless=True, migrate_host="auto")
    rec_path = Path(rec["record"])

    # Materialize a separate copy of the awaiting-ack record on `vps-hub` before `bigmac` rolls back
    # (simulating real two-host filesystems where vps-hub has not seen bigmac's local record update).
    vps_state = tmp_path / "ss-vps-copy"
    vps_state.mkdir()
    vps_rec_path = vps_state / rec_path.name
    vps_rec_path.write_text(rec_path.read_text(encoding="utf-8"), encoding="utf-8")

    # Rollback before fence_deadline_ms (120 s) is refused!
    with pytest.raises(ss.SessionError, match="fence_not_expired"):
        svc_pred.rollback_fleet_transfer(rec_path, now_ms=t0 + 60_000)

    # After 120 s deadline elapses, predecessor rolls back bumping epoch 1 -> 2!
    rb = svc_pred.rollback_fleet_transfer(rec_path, now_ms=t0 + 125_000)
    assert rb["status"] == "predecessor-restored" and rb["fleet_transfer"]["rolled_back_epoch"] == 2

    # Late successor B on `vps-hub` attempting `accept` against its awaiting-ack copy is permanently fenced by NATS CAS!
    ack_file = vps_state / "late-ack.json"
    ack_file.write_text(json.dumps({
        "token": rec["token"],
        "checkpoint_sha256": rec["checkpoint_sha256"],
        "head": rec["head"],
        "next_action": "Late takeover attempt",
    }), encoding="utf-8")
    svc_succ = ss.Service(
        vps_state, home_vps, env={"HOME": str(tmp_path), "PASEO_AGENT_ID": B, "ADE_LOCAL_SERVER_ID": "srv_VPS"},
        runner=_make_self_session_runner(A, B, str(repo), {"ade.lead_mode": "headless"}, []),
        fleet_lead_client=store,
        fleet_now_ms=lambda: t0 + 126_000,
    )
    with pytest.raises(ss.SessionError, match="cross-host transfer fenced"):
        svc_succ.accept(vps_rec_path, ack_file)
