"""Tests for `ade-lead-of ensure` and the dead-lead refusal text (operator ruling 2026-12-05: open a fresh lead by default).

Paseo is stubbed everywhere: no real `paseo run`, no real `paseo send`, no router run, no hermes-ping.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "claude" / "hooks"))
import ade_lead_of as lead_of  # noqa: E402
import ade_send_guard as guard  # noqa: E402
import archived_send_gate as gate  # noqa: E402
from test_ade_lead_succession import A, B, C  # noqa: E402

FLAGS = ["--provider", "claude/opus-routed", "--thinking", "high", "--label", "ade.kind=judgment", "--no-wait"]


class Paseo:
    """An in-memory Paseo: inspect / ls over `agents` (id -> record), `new_lead` stands for a launch, `calls` log every attempt."""

    def __init__(self, agents: dict[str, dict]):
        self.agents = agents
        self.plans: list[dict] = []
        self.launches: list[dict] = []
        self.sends: list[str] = []
        self.ls_fails = False
        self.launch_delay = 0.0
        self.launch_fails = False
        self.lock = threading.Lock()

    def inspect(self, ident: str) -> dict:
        if ident not in self.agents:
            raise LookupError(ident)
        return {"Id": ident, "ParentAgentId": None, **self.agents[ident]}

    def list_agents(self) -> list[dict]:
        if self.ls_fails:
            raise OSError("paseo daemon down")
        return [{"id": i, "status": r.get("Status", "idle"), "labels": r.get("Labels", {}), "cwd": r.get("Cwd"),
                 "archived": r.get("Archived") is True}
                for i, r in self.agents.items() if r.get("Archived") is not True]

    def plan(self, repo, *, cwd, lead_hint, env=None):
        self.plans.append({"repo": repo, "cwd": cwd, "lead_hint": lead_hint})
        return list(FLAGS)

    def launch(self, repo, *, cwd, flags, brief, predecessor, paseo="paseo", env=None):
        time.sleep(self.launch_delay)
        if self.launch_fails:
            raise lead_of.EnsureError("paseo run failed (rc 1): nope")
        with self.lock:
            new = str(uuid.uuid4())
            self.agents[new] = {"Archived": False, "Status": "idle",
                                "Labels": {"ade.repo": repo, "ade.box": "LEAD"}, "Cwd": cwd}
            self.launches.append({"repo": repo, "cwd": cwd, "flags": flags, "brief": brief, "predecessor": predecessor, "id": new})
        return new

    def ensure(self, world, repo="secretspec-all", **kw):
        return lead_of.ensure_repo_lead(
            repo, inspect=self.inspect, list_agents=self.list_agents, plan=self.plan, launch=self.launch,
            cwd=str(world["checkout"]), state_dir=world["state"], repo_leads_dir=world["rdir"], home=world["home"],
            ws_state_dir=world["ws"], env=world["env"], **kw)


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "paseo-home"
    home.mkdir()
    checkout = tmp_path / "secretspec-all"
    checkout.mkdir()
    w = {"state": tmp_path / "state", "rdir": tmp_path / "state" / "repo-leads", "home": home, "checkout": checkout,
         "ws": tmp_path / "ws", "env": {"HOME": str(tmp_path), "PASEO_HOME": str(home)}}
    return w


def record(world, lead=A, repo="secretspec-all"):
    lead_of.write_repo_lead(repo, lead, source="manual", state_dir=world["state"], repo_leads_dir=world["rdir"], home=world["home"])


def recorded(world, repo="secretspec-all"):
    rec = lead_of.read_repo_lead(repo, repo_leads_dir=world["rdir"], state_dir=world["state"], home=world["home"])
    return rec["lead"] if rec else None


def test_archived_lead_is_replaced_by_a_fresh_recorded_lead(world):
    px = Paseo({A: {"Archived": True, "Status": "closed"}})
    record(world)
    out = px.ensure(world)
    assert out["status"] == "opened" and len(px.launches) == 1
    new = out["lead"]
    assert new == px.launches[0]["id"] != A
    assert recorded(world) == new  # recorded by the existing set path's record (kind repo-lead)
    rec = lead_of.read_repo_lead("secretspec-all", repo_leads_dir=world["rdir"], state_dir=world["state"], home=world["home"])
    assert rec["source"] == "auto-open" and rec["predecessor"] == A and rec["cwd"] == str(world["checkout"].resolve())
    assert px.launches[0]["flags"] == FLAGS and px.launches[0]["predecessor"] == A
    assert A in px.launches[0]["brief"] and "archived" in px.launches[0]["brief"]
    assert px.plans[0]["lead_hint"] == A
    assert px.agents[A]["Archived"] is True  # never un-archived, never messaged
    assert px.sends == []


def test_closed_but_unarchived_lead_counts_as_dead(world):
    px = Paseo({A: {"Archived": False, "Status": "closed"}})
    record(world)
    out = px.ensure(world)
    assert out["status"] == "opened" and out["predecessor_state"] == "closed"
    assert px.agents[A] == {"Archived": False, "Status": "closed"}


def test_errored_lead_counts_as_dead(world):
    px = Paseo({A: {"Archived": False, "Status": "error"}})
    record(world)
    assert px.ensure(world)["predecessor_state"] == "error"


def test_gone_lead_is_replaced(world):
    px = Paseo({})
    record(world)
    out = px.ensure(world)
    assert out["status"] == "opened" and out["predecessor_state"] == "gone"
    assert recorded(world) == out["lead"]


def test_no_record_and_no_candidate_opens_a_lead(world):
    px = Paseo({})
    out = px.ensure(world)
    assert out["status"] == "opened" and out["predecessor"] is None
    assert px.plans[0]["lead_hint"] == lead_of.NIL_UUID
    assert recorded(world) == out["lead"]


def test_live_lead_is_refused_and_nothing_opens(world):
    px = Paseo({A: {"Archived": False, "Status": "idle"}})
    record(world)
    out = px.ensure(world)
    assert out["status"] == "live" and out["lead"] == A and px.launches == [] and px.plans == []
    assert recorded(world) == A


def test_running_lead_is_refused(world):
    px = Paseo({A: {"Archived": False, "Status": "running"}})
    record(world)
    assert px.ensure(world)["status"] == "live"
    assert px.launches == []


def test_live_unrecorded_candidate_blocks_opening_a_second_lead(world):
    px = Paseo({A: {"Archived": True}, B: {"Archived": False, "Status": "idle", "Labels": {"ade.repo": "secretspec-all", "ade.box": "LEAD"}}})
    record(world)
    out = px.ensure(world)
    assert out["status"] == "candidate" and B in out["message"] and "ade-lead-of set secretspec-all" in out["message"]
    assert px.launches == [] and recorded(world) == A


def test_closed_candidate_is_not_a_candidate(world):
    px = Paseo({A: {"Archived": True}, B: {"Archived": False, "Status": "closed", "Labels": {"ade.repo": "secretspec-all", "ade.box": "LEAD"}}})
    record(world)
    assert px.ensure(world)["status"] == "opened"


def test_paseo_down_refuses_to_open_on_a_guess(world):
    px = Paseo({A: {"Archived": True}})
    px.ls_fails = True
    record(world)
    with pytest.raises(lead_of.EnsureError, match="paseo cannot list agents"):
        px.ensure(world)
    assert px.launches == [] and recorded(world) == A


def test_inspect_failure_on_the_recorded_lead_refuses(world):
    px = Paseo({A: {"Archived": True}})
    record(world)

    def broken(_ident):
        raise OSError("timeout")
    with pytest.raises(lead_of.EnsureError, match="cannot confirm"):
        lead_of.ensure_repo_lead("secretspec-all", inspect=broken, list_agents=px.list_agents, plan=px.plan, launch=px.launch,
                                 cwd=str(world["checkout"]), state_dir=world["state"], repo_leads_dir=world["rdir"],
                                 home=world["home"], ws_state_dir=world["ws"], env=world["env"])
    assert px.launches == []


def test_dry_run_launches_and_records_nothing(world):
    px = Paseo({A: {"Archived": True}})
    record(world)
    out = px.ensure(world, dry_run=True)
    assert out["status"] == "dry-run" and out["flags"] == FLAGS and px.launches == []
    assert recorded(world) == A


def test_failed_launch_leaves_the_record_alone(world):
    px = Paseo({A: {"Archived": True}})
    px.launch_fails = True
    record(world)
    with pytest.raises(lead_of.EnsureError, match="paseo run failed"):
        px.ensure(world)
    assert recorded(world) == A


def test_second_ensure_after_an_open_is_refused_as_live(world):
    px = Paseo({A: {"Archived": True}})
    record(world)
    first = px.ensure(world)
    second = px.ensure(world)
    assert first["status"] == "opened" and second["status"] == "live" and second["lead"] == first["lead"]
    assert len(px.launches) == 1


def test_two_concurrent_callers_open_exactly_one_lead(world):
    px = Paseo({A: {"Archived": True}})
    px.launch_delay = 0.4  # the first caller is still launching when the second arrives
    record(world)
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def caller():
        barrier.wait()
        results.append(px.ensure(world))
    threads = [threading.Thread(target=caller) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(r["status"] for r in results) == ["live", "opened"]
    assert len(px.launches) == 1
    opened = next(r for r in results if r["status"] == "opened")
    live = next(r for r in results if r["status"] == "live")
    assert live["lead"] == opened["lead"] == recorded(world)


def test_lock_wait_times_out_instead_of_hanging(world):
    px = Paseo({A: {"Archived": True}})
    record(world)
    with lead_of._repo_lead_lock("secretspec-all", repo_leads_dir=world["rdir"], state_dir=world["state"]):
        with pytest.raises(TimeoutError):
            px.ensure(world, lock_timeout=0.2)
    assert px.launches == []


def test_missing_checkout_is_an_error(world, tmp_path):
    px = Paseo({})
    world = {**world, "checkout": tmp_path / "nope", "env": {"HOME": str(tmp_path / "emptyhome")}}
    with pytest.raises(lead_of.EnsureError, match="no checkout"):
        px.ensure(world)


# --- the routed launch -------------------------------------------------------------------------------------------------------


def _plan_json(dispatch, **extra):
    row = {"kind": "judgment", "agent": "claude", "model": "opus --effort high", "dispatch": dispatch, "dispatch_warnings": []}
    return json.dumps({"stale": False, "slices": [{**row, **extra}]})


def _runner(stdout, rc=0):
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, rc, stdout, "")
    run.seen = seen
    return run


GOOD_DISPATCH = ("/x/ade-worker-run --lead " + A + " --slice lead-r --cwd /c -- --provider claude/opus-5 --thinking high "
                 "--mode bypassPermissions --label ade.kind=judgment --no-wait")


def test_plan_uses_the_router_flags_verbatim():
    run = _runner(_plan_json(GOOD_DISPATCH))
    flags = lead_of.plan_lead_launch("r", cwd="/c", lead_hint=A, runner=run)
    assert flags == ["--provider", "claude/opus-5", "--thinking", "high", "--mode", "bypassPermissions", "--label", "ade.kind=judgment", "--no-wait"]
    argv = run.seen["argv"]
    assert "route_agent.py" in argv[1] and argv[2] == "plan" and "judgment" in argv and "--json" in argv


@pytest.mark.parametrize("payload, rc, msg", [
    ('{"stale": true, "slices": []}', 0, "stale"),
    ("not json", 0, "unavailable"),
    ("", 1, "router plan failed"),
    (_plan_json("cursor-cloud launch --repo <url>"), 0, "no `paseo run` flags"),
    (_plan_json(GOOD_DISPATCH, dispatch_warnings=["model family claude-opus did not resolve"]), 0, "dispatch warnings"),
])
def test_plan_refuses_unusable_router_answers(payload, rc, msg):
    with pytest.raises(lead_of.EnsureError, match=msg):
        lead_of.plan_lead_launch("r", cwd="/c", lead_hint=A, runner=_runner(payload, rc))


def test_plan_ignores_only_the_caller_mismatch_warning():
    warn = f"lead {A} is not the caller's own id ({B}): ade-worker-run refuses it unless --on-behalf-of-lead is passed"
    flags = lead_of.plan_lead_launch("r", cwd="/c", lead_hint=A, runner=_runner(_plan_json(GOOD_DISPATCH, dispatch_warnings=[warn])))
    assert "--no-wait" in flags


def test_launch_is_a_top_level_paseo_run_without_the_callers_agent_variables():
    new = str(uuid.uuid4())
    run = _runner(json.dumps({"agentId": new}))
    env = {"PASEO_AGENT_ID": B, "PASEO_AGENT_CWD": "/x", "PASEO_WORKSPACE_ID": "wks_1", "PATH": "/usr/bin"}
    got = lead_of.launch_top_level_lead("r", cwd="/c", flags=list(FLAGS), brief="BRIEF", predecessor=A, env=env, runner=run)
    assert got == new
    argv = run.seen["argv"]
    assert argv[:2] == ["paseo", "run"] and "send" not in argv
    assert argv[argv.index("--new-workspace") + 1] == "local" and argv[argv.index("--cwd") + 1] == "/c"
    assert "ade.repo=r" in argv and "ade.box=LEAD" in argv and f"ade.predecessor={A}" in argv and "--json" in argv
    assert argv[-2:] == ["--", "BRIEF"]
    assert not {"PASEO_AGENT_ID", "PASEO_AGENT_CWD", "PASEO_WORKSPACE_ID"} & set(run.seen["kw"]["env"])


@pytest.mark.parametrize("out, rc", [("", 1), ("{}", 0), ('{"agentId": "short"}', 0), ("nope", 0)])
def test_launch_refuses_a_failed_or_unusable_launch(out, rc):
    with pytest.raises(lead_of.EnsureError):
        lead_of.launch_top_level_lead("r", cwd="/c", flags=list(FLAGS), brief="B", predecessor=None, runner=_runner(out, rc))


# --- the text a dead end now carries -----------------------------------------------------------------------------------------


def test_dead_lead_text_names_state_repo_and_the_exact_command():
    for state, word in (("archived", "archived"), ("closed", "closed"), ("gone", "gone"), ("error", "error")):
        text = lead_of.dead_lead_text("secretspec-all", A, state)
        assert word in text and "secretspec-all" in text and A in text
        assert "`~/src/djbclark-ade/bin/ade-lead-of ensure secretspec-all`" in text
        assert "never un-archives" in text


def test_refusal_hint_for_an_archived_recorded_lead_carries_the_command(world):
    px = Paseo({A: {"Archived": True}})
    record(world)
    hint = lead_of.candidates_hint_for_refusal(
        px.inspect(A) | {"Cwd": str(world["checkout"])}, inspect=px.inspect, list_agents=px.list_agents,
        state_dir=world["state"], repo_leads_dir=world["rdir"], home=world["home"], ws_state_dir=world["ws"], env=world["env"])
    assert "ade-lead-of ensure secretspec-all" in hint and "archived" in hint


def test_refusal_hint_skips_an_archived_worker_that_is_not_the_lead(world):
    px = Paseo({A: {"Archived": False}, B: {"Archived": True, "Labels": {"ade.lead": A, "ade.repo": "secretspec-all"}}})
    record(world)
    hint = lead_of.candidates_hint_for_refusal(
        px.inspect(B), inspect=px.inspect, list_agents=px.list_agents,
        state_dir=world["state"], repo_leads_dir=world["rdir"], home=world["home"], ws_state_dir=world["ws"], env=world["env"])
    assert "ensure" not in hint


def test_send_guard_refusal_of_an_archived_lead_names_the_command(world, monkeypatch):
    px = Paseo({A: {"Archived": True, "Labels": {"ade.repo": "secretspec-all"}}})
    record(world)
    d = guard.decide(A, px.inspect, state_dir=world["state"], home=world["home"], find_candidates=lambda rec: lead_of.candidates_hint_for_refusal(
        rec, inspect=px.inspect, list_agents=px.list_agents, state_dir=world["state"], repo_leads_dir=world["rdir"],
        home=world["home"], ws_state_dir=world["ws"], env=world["env"]))
    assert d.action == guard.REFUSE and "ade-lead-of ensure secretspec-all" in d.reason


def _enrolled_failure(monkeypatch):
    class Boom:
        @staticmethod
        def message_owner(_target):
            raise RuntimeError("enrollment unreadable")
    monkeypatch.setattr(guard, "_coord", lambda: Boom)


def test_enrolled_authority_refusal_names_the_dead_state_and_the_command(world, monkeypatch):
    """The 2026-12-05 dead end: `enrolled authority unavailable; no local fallback` for a closed repo lead."""
    px = Paseo({A: {"Archived": False, "Status": "closed", "Labels": {"ade.repo": "secretspec-all"}}})
    record(world)
    _enrolled_failure(monkeypatch)
    monkeypatch.setattr(guard, "paseo_inspect", lambda *a, **k: px.inspect)
    d = guard.guard(A, env=dict(world["env"]), state_dir=world["state"], home=world["home"])
    assert d.action == guard.REFUSE and d.reason.startswith("enrolled authority unavailable; no local fallback")
    assert "closed" in d.reason and "secretspec-all" in d.reason
    assert "`~/src/djbclark-ade/bin/ade-lead-of ensure secretspec-all`" in d.reason


@pytest.mark.parametrize("agents, word", [({A: {"Archived": True}}, "archived"), ({}, "gone")])
def test_enrolled_authority_refusal_for_archived_and_gone_leads(world, monkeypatch, agents, word):
    px = Paseo(agents)
    record(world)
    _enrolled_failure(monkeypatch)
    monkeypatch.setattr(guard, "paseo_inspect", lambda *a, **k: px.inspect)
    d = guard.guard(A, env=dict(world["env"]), state_dir=world["state"], home=world["home"])
    assert word in d.reason and "ade-lead-of ensure secretspec-all" in d.reason


def test_enrolled_authority_refusal_for_a_live_target_stays_plain(world, monkeypatch):
    px = Paseo({A: {"Archived": False, "Status": "idle"}})
    record(world)
    _enrolled_failure(monkeypatch)
    monkeypatch.setattr(guard, "paseo_inspect", lambda *a, **k: px.inspect)
    d = guard.guard(A, env=dict(world["env"]), state_dir=world["state"], home=world["home"])
    assert d.reason == "enrolled authority unavailable; no local fallback"


def test_enrolled_authority_hint_never_breaks_the_refusal(world, monkeypatch):
    _enrolled_failure(monkeypatch)

    def explode(*a, **k):
        raise RuntimeError("paseo exploded")
    monkeypatch.setattr(guard, "paseo_inspect", explode)
    d = guard.guard(A, env=dict(world["env"]), state_dir=world["state"], home=world["home"])
    assert d.action == guard.REFUSE and d.reason == "enrolled authority unavailable; no local fallback"


def test_the_pretooluse_gate_message_contains_the_command(world, monkeypatch):
    px = Paseo({A: {"Archived": False, "Status": "closed", "Labels": {"ade.repo": "secretspec-all"}}})
    record(world)
    _enrolled_failure(monkeypatch)
    monkeypatch.setattr(guard, "paseo_inspect", lambda *a, **k: px.inspect)
    real = guard.guard
    monkeypatch.setattr(guard, "guard", lambda target, **k: real(target, state_dir=world["state"], home=world["home"], **k))
    monkeypatch.setenv("PASEO_AGENT_ID", B)
    reason = gate.judge(A, None)
    assert reason and reason.startswith("Blocked by archived_send_gate:")
    assert "ade-lead-of ensure secretspec-all" in reason and "closed" in reason
    # the hook itself never launches anything: judge only reads
    assert px.launches == [] and px.sends == []


# --- CLI ---------------------------------------------------------------------------------------------------------------------


def test_ensure_is_a_command_not_a_repo_name():
    assert lead_of._insert_default_get(["ensure", "r"]) == ["ensure", "r"]
    assert lead_of._insert_default_get(["--state-dir", "/s", "ensure", "r"]) == ["--state-dir", "/s", "ensure", "r"]


def _cli_world(monkeypatch, world, px, **kw):
    monkeypatch.setattr(lead_of, "paseo_inspect_fn", lambda *a, **k: px.inspect)
    monkeypatch.setattr(lead_of, "paseo_list_agents_fn", lambda *a, **k: px.list_agents)
    monkeypatch.setattr(lead_of, "paseo_list_workspaces_fn", lambda *a, **k: (lambda: []))
    monkeypatch.setattr(lead_of, "plan_lead_launch", px.plan)
    monkeypatch.setattr(lead_of, "launch_top_level_lead", px.launch)
    monkeypatch.setenv("ADE_WORKER_RUN_STATE", str(world["ws"]))
    return ["--state-dir", str(world["state"]), "--repo-leads-dir", str(world["rdir"]), "--paseo-home", str(world["home"])]


def test_cli_ensure_opens_and_prints_the_new_full_id(world, monkeypatch, capsys):
    px = Paseo({A: {"Archived": True}})
    record(world)
    base = _cli_world(monkeypatch, world, px)
    rc = lead_of.main([*base, "ensure", "secretspec-all", "--cwd", str(world["checkout"])])
    out = capsys.readouterr().out
    assert rc == lead_of.EXIT_OK and px.launches[0]["id"] in out and len(px.launches) == 1
    # and the second call is the idempotent refusal
    rc2 = lead_of.main([*base, "ensure", "secretspec-all", "--cwd", str(world["checkout"]), "--json"])
    assert rc2 == lead_of.EXIT_LIVE and json.loads(capsys.readouterr().out)["status"] == "live"
    assert len(px.launches) == 1


def test_cli_ensure_failure_exits_one_and_bad_repo_exits_two(world, monkeypatch, capsys):
    px = Paseo({A: {"Archived": True}})
    px.ls_fails = True
    record(world)
    base = _cli_world(monkeypatch, world, px)
    assert lead_of.main([*base, "ensure", "secretspec-all", "--cwd", str(world["checkout"])]) == lead_of.EXIT_NOT_FOUND
    assert "paseo cannot list agents" in capsys.readouterr().err
    assert lead_of.main([*base, "ensure", "../x"]) == lead_of.EXIT_USAGE


def test_cli_get_for_a_dead_lead_prints_the_command(world, monkeypatch, capsys):
    px = Paseo({A: {"Archived": True}})
    record(world)
    base = _cli_world(monkeypatch, world, px)
    assert lead_of.main([*base, "get", "secretspec-all"]) == lead_of.EXIT_NOT_FOUND
    assert "ade-lead-of ensure secretspec-all" in capsys.readouterr().out


def test_cli_get_for_a_closed_lead_prints_the_state_and_the_command(world, monkeypatch, capsys):
    px = Paseo({A: {"Archived": False, "Status": "closed"}})
    record(world)
    base = _cli_world(monkeypatch, world, px)
    lead_of.main([*base, "get", "secretspec-all"])
    out = capsys.readouterr().out
    assert "closed" in out and "ade-lead-of ensure secretspec-all" in out


def test_cli_list_check_names_dead_leads(world, monkeypatch, capsys):
    px = Paseo({A: {"Archived": True}, C: {"Archived": False, "Status": "idle"}})
    record(world)
    record(world, lead=C, repo="other")
    base = _cli_world(monkeypatch, world, px)
    assert lead_of.main([*base, "list", "--check", "--json"]) == lead_of.EXIT_OK
    rows = {r["repo"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["secretspec-all"]["state"] == "archived" and "ensure secretspec-all" in rows["secretspec-all"]["ensure_command"]
    assert rows["other"]["state"] == "live" and "ensure_command" not in rows["other"]


def test_discover_skips_closed_leads(world):
    rows = [{"id": B, "status": "closed", "labels": {"ade.repo": "r", "ade.box": "LEAD"}}]
    assert lead_of.discover_live_candidates("r", list_agents=lambda: rows, ws_state_dir=world["ws"], env=world["env"]) == []
    rows[0]["status"] = "idle"
    assert [c["id"] for c in lead_of.discover_live_candidates("r", list_agents=lambda: rows, ws_state_dir=world["ws"], env=world["env"])] == [B]
