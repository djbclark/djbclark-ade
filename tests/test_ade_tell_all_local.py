"""Offline coverage of the tell-all-local CLI and its Paseo boundaries."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import ade_tell_all_local as tell  # noqa: E402


def ident(number):
    return str(uuid.UUID(int=number))


CALLER, LEAD, SECOND, OLD, WORKER, OTHER, LATE, REMOTE = map(ident, range(1, 9))
WORKSPACE = "wks_0123456789abcdef"


def row(agent, status="running", **fields):
    return {"id": agent, "status": status, "archivedAt": None, "title": f"tab-{int(uuid.UUID(agent))}",
            "workspaceId": WORKSPACE, "pendingPermissions": [], **fields}


class Daemon:
    def __init__(self, *agents):
        self.agents = {a["id"]: a for a in agents}
        self.permissions = []
        self.timeline = {}
        self.activity_reads = []

    def status(self):
        return {"serverId": "local-daemon"}

    def list_agents(self, *, include_background, include_archived):
        assert include_background and not include_archived
        return list(self.agents.values())

    def list_workspaces(self, *, include_background):
        assert include_background
        return [{"workspaceId": WORKSPACE, "serverId": "local-daemon", "name": "Window"},
                {"workspaceId": WORKSPACE, "serverId": "remote-daemon", "name": "Remote window"}]

    def list_pending_permissions(self):
        return self.permissions

    def inspect_agent(self, agent, *, cli_shape=True):
        result = self.agents[agent]
        return tell.snapshot_to_inspect_dict(result) if cli_shape else result

    def iter_agent_timeline_pages(self, agent, *, limit):
        assert limit == 35
        yield self.timeline.get(agent, []), None, False

    def get_agent_activity(self, agent, *, limit):
        assert limit == 5
        self.activity_reads.append(agent)
        return {"content": "\x1b[31mInvestigating\x1b[0m\x07\u202e\n" + "x" * 6000}


class Clock:
    now = 0
    on_tick = staticmethod(lambda now: None)

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.now += delay
        self.on_tick(self.now)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("ADE_COORD_CONFIG", raising=False)
    monkeypatch.setenv("ADE_COORD_ENROLLMENT_MARKER", str(tmp_path / "no-enrollment"))
    monkeypatch.setenv("ADE_SELF_SESSION_STATE", str(tmp_path))
    monkeypatch.setenv("PASEO_HOME", str(tmp_path))
    monkeypatch.setattr(tell, "process_table", lambda: {})
    monkeypatch.setattr(tell, "process_agent", lambda pid: "")
    monkeypatch.setattr(tell, "process_cwds", lambda pids: {})
    monkeypatch.setattr(tell.ade_lead_of, "resolve_repo_lead", lambda *a, **kw: {"verified": False})
    monkeypatch.setattr(tell.ade_send_guard, "guard", lambda target, **kw:
                        tell.ade_send_guard.Decision(tell.ade_send_guard.PASS, target))


def monitor(client, clock=None, command=("quiet",)):
    clock = clock or Clock()
    args = tell.parse_args([*command, "--interval", "3", "--poll-seconds", "1", "--json"])
    return tell.Monitor(args, client, CALLER, clock=clock, sleep=clock.sleep)


def perform(session, tmp_path):
    with tell.state_directory(tmp_path) as fd:
        return session.run(tmp_path, fd)


def nats_config(tmp_path, monkeypatch, assignments):
    marker = tmp_path / "generation.json"
    marker.write_text(json.dumps({"generation": "test", "reconciled": True}))
    cfg = tmp_path / "coord.json"
    identity = {"host": "this-host", "server": "local-daemon"}
    data = {"state_dir": str(tmp_path), "generation_manifest": str(marker), "generation": "test",
            "identity": identity, "roles": {}, "aliases": {}, "assignments": {}, "claims": {}}
    cfg.write_text(json.dumps(data))
    registry = tmp_path / "enrolled_registry.json"
    registry.write_text(json.dumps({
        **data, "version": 1,
        "roles": {"role": {"owner": {**identity, "agent": SECOND}, "state": "active", "ownership_epoch": 1}},
        "assignments": {worker: {"recipient_role": "role", "message_id": "round", "ownership_epoch": 1}
                        for worker in assignments},
    }))
    monkeypatch.setenv("ADE_COORD_CONFIG", str(cfg))
    return registry


def handoff(tmp_path, before, after, status):
    record = {"kind": "handoff", "predecessor": before, "successor": after, "status": status,
              "home": str(tmp_path), "ack": {"agent_id": after},
              "acknowledged_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    (tmp_path / f"handoff-{before}.json").write_text(json.dumps(record))


def test_precedence_and_consolidated_designations(monkeypatch, tmp_path):
    superseded = ident(9)
    handoff(tmp_path, OLD, superseded, "archived")
    handoff(tmp_path, superseded, LEAD, "acknowledged")
    nats_config(tmp_path, monkeypatch, [WORKER, LATE])
    monkeypatch.setattr(tell.ade_lead_of, "resolve_repo_lead", lambda repo, **kw:
                        {"lead": SECOND, "verified": repo == "repo"})
    client = Daemon(
        row(CALLER), row(LEAD, "idle"), row(superseded, "idle"), row(SECOND, "idle"),
        row(WORKER, labels={"ade.lead": OLD, "ade.repo": "repo", "paseo.parent-agent-id": SECOND}),
        row(OTHER, labels={"paseo.parent-agent-id": OLD}),
        row(LATE, labels={"ade.repo": "repo"}),
        row(ident(10), labels={"ade.repo": "repo"}),
        row(ident(11), labels={"ade.repo": "unverified"}),
        row(REMOTE, serverId="remote-daemon"),
    )
    session = monitor(client)
    session.refresh()
    assert session.groups == {LEAD: {WORKER, OTHER}, SECOND: {LATE, ident(10)}, ident(11): {ident(11)}}
    assert [session.routes[a]["via"] for a in (WORKER, LATE, ident(10), ident(11))] == [
        "label/parent", "coordination", "verified repo", "direct",
    ]
    message = session.prompt(session.groups[LEAD], "round")
    assert f"{WORKER[:7]} ({WORKER}), {WORKSPACE}, Window, tab-5" in message
    assert f"{OTHER[:7]} ({OTHER}), {WORKSPACE}, Window, tab-6" in message
    assert f"ack {CALLER} round" in message


def test_cycles_self_parent_and_caller_exclusion():
    client = Daemon(
        row(CALLER), row(WORKER, labels={"ade.lead": OTHER}),
        row(OTHER, labels={"ade.lead": WORKER}),
        row(LATE, labels={"ade.lead": LATE}),
        row(SECOND, labels={"paseo.parent-agent-id": CALLER}),
        row(REMOTE, serverId="elsewhere"), row(ident(12), archivedAt="now"),
    )
    session = monitor(client)
    session.refresh()
    assert session.groups == {WORKER: {WORKER}, OTHER: {OTHER}, LATE: {LATE}}
    assert session.caller_owned == {SECOND}
    assert session.routes[WORKER]["via"] == "direct (ownership cycle)"
    assert session.acknowledged() == set()
    assert session.pending() == {WORKER, OTHER, LATE}


def test_standalone_lead_with_acknowledged_handoff_routes_to_successor(tmp_path):
    handoff(tmp_path, OLD, LEAD, "acknowledged")
    session = monitor(Daemon(row(OLD), row(LEAD, "idle")))
    session.refresh()
    assert session.groups == {LEAD: {OLD}}
    assert session.routes[OLD]["via"] == "succession"


def test_registry_unreadable_fallback_and_remote_owner(monkeypatch, tmp_path):
    path = nats_config(tmp_path, monkeypatch, [WORKER])
    data = json.loads(path.read_text())
    data["roles"]["role"]["owner"]["server"] = "elsewhere"
    path.write_text(json.dumps(data))
    assert tell.assignment_owners(tell.coordination()) == {}
    path.write_text("invalid")
    assert tell.assignment_owners(tell.coordination()) == {}

    def unresolved(*args, **kwargs):
        raise tell.ade_coord.CoordinationError("registry unavailable")

    monkeypatch.setattr(tell.ade_lead_of, "resolve_repo_lead", unresolved)
    session = monitor(Daemon(row(WORKER, labels={"ade.lead": OLD, "ade.repo": "repo"})))
    session.refresh()
    assert session.groups == {WORKER: {WORKER}}


def test_quiet_notifies_idle_leads_at_start_and_covers_new_workers(monkeypatch, tmp_path, capsys):
    nats_config(tmp_path, monkeypatch, [OTHER])
    client = Daemon(row(CALLER), row(LEAD, "idle"), row(SECOND, "idle"),
                    row(WORKER, labels={"ade.lead": LEAD}), row(OTHER, "idle"))
    clock = Clock()
    sends = []

    def send(_client, target, prompt, _env):
        sends.append((clock.now, target, prompt))
        ack = prompt.splitlines()[-1]
        client.timeline.setdefault(target, []).append({"item": {"type": "assistant_message", "text": ack}})
        return "queued"

    def tick(now):
        if now == 1:
            client.agents[LATE] = row(LATE, labels={"ade.lead": LEAD})
        if now == 4:
            client.agents[WORKER]["status"] = client.agents[LATE]["status"] = "idle"

    clock.on_tick = tick
    monkeypatch.setattr(tell, "queue_message", send)
    assert perform(monitor(client, clock), tmp_path) == 0
    assert [(when, target) for when, target, _ in sends] == [(0, LEAD), (0, SECOND), (1, LEAD)]
    assert LATE in sends[-1][2] and WORKER not in sends[-1][2]
    progress, complete = map(json.loads, capsys.readouterr().out.splitlines())
    assert progress["report"] == 1 and progress["running"]
    assert complete["elapsed_seconds"] == 4 and complete["running"] == []


def test_idle_permission_and_guard_checks_then_ack(monkeypatch, tmp_path, capsys):
    client = Daemon(row(CALLER), row(WORKER))
    clock = Clock()
    guard_calls = []
    send_calls = []

    def tick(now):
        if now == 1:
            client.agents[WORKER]["status"] = "idle"
            client.permissions = [{"agentId": WORKER, "request": {"id": "permission"}}]
        if now == 2:
            client.permissions = []
            client.agents[WORKER]["pendingPermissions"] = [{"id": "raced-card"}]
        if now == 3:
            client.agents[WORKER]["pendingPermissions"] = []
        if now == 6:
            ack = send_calls[0][2].splitlines()[-1]
            client.timeline[WORKER] = [{"type": "assistant_message", "text": ack}]

    def guard(target, **kwargs):
        guard_calls.append((clock.now, target))
        action = tell.ade_send_guard.REDIRECT if clock.now == 3 else tell.ade_send_guard.PASS
        return tell.ade_send_guard.Decision(action, target)

    def send(_client, target, prompt, env):
        send_calls.append((clock.now, target, prompt))
        assert env["PASEO_AGENT_ID"] == CALLER
        return "queued"

    clock.on_tick = tick
    monkeypatch.setattr(tell.ade_send_guard, "guard", guard)
    monkeypatch.setattr(tell, "queue_message", send)
    assert perform(monitor(client, clock, ("run", "--message", "A notice")), tmp_path) == 0
    assert guard_calls == [(2, WORKER), (3, WORKER), (4, WORKER)]
    assert [(when, target) for when, target, _ in send_calls] == [(4, WORKER)]
    first, last = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["pending"] == [WORKER]
    assert last["deliveries"][0]["status"] == "acknowledged"


def test_cli_uses_pinned_host_and_default_safe_queue(monkeypatch):
    def command(argv, **kwargs):
        assert argv == ["paseo", "--host", "127.0.0.1:7263", "send", "--no-wait", "--json",
                        "--behavior", "queue", LEAD, "--prompt", "message"]
        assert kwargs["env"] == {}
        return SimpleNamespace(returncode=5, stdout=json.dumps({"status": "queued", "agentId": LEAD}), stderr="")

    monkeypatch.setattr(tell.subprocess, "run", command)
    target = SimpleNamespace(kind="tcp", host_header="127.0.0.1:7263")
    assert tell.queue_message(SimpleNamespace(target=target), LEAD, "message", {}) == "queued"


def test_older_daemon_queue_rejection_never_falls_back_to_interrupt(monkeypatch):
    calls = []

    def command(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=1, stdout="", stderr='activeTurnBehavior "queue" needs an agent sender')

    monkeypatch.setattr(tell.subprocess, "run", command)
    target = SimpleNamespace(kind="tcp", host_header="127.0.0.1:7263")
    assert "requires a local agent sender" in tell.queue_message(
        SimpleNamespace(target=target), LEAD, "message", {},
    )
    assert len(calls) == 1 and calls[0][calls[0].index("--behavior") + 1] == "queue"


def test_queue_receipt_alone_times_out_without_duplicate_send(monkeypatch, tmp_path, capsys):
    client = Daemon(row(CALLER), row(WORKER, labels={"ade.lead": LEAD}), row(LEAD, "idle"))
    sends = []

    def send(_client, target, prompt, _env):
        sends.append(target)
        # A copy of the request in the user timeline is not a peer acknowledgement.
        client.timeline[target] = [{"type": "user_message", "text": prompt}]
        return "queued"

    monkeypatch.setattr(tell, "queue_message", send)
    assert perform(monitor(client), tmp_path) == 2
    final = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert sends == [LEAD]
    assert final["pending"] == [WORKER]
    assert final["deliveries"][0]["status"] == "queued"


def test_timeout_collects_bounded_diagnostics_and_all_reports(monkeypatch, tmp_path, capsys):
    client = Daemon(row(CALLER), row(LEAD), row(WORKER, labels={"ade.lead": LEAD}, cwd="/work"),
                    row(OTHER, "idle", labels={"ade.lead": LEAD}))
    client.permissions = [{"agentId": LEAD, "request": {"name": "\x1b[31mQuestion\x1b[0m"}}]
    monkeypatch.setattr(tell, "process_table", lambda: {
        1: tell.Process(1, 0, "claude"), 2: tell.Process(2, 1, "bgrun"),
        3: tell.Process(3, 2, "gh-pr-wait"), 4: tell.Process(4, 0, "codex"),
    })
    monkeypatch.setattr(tell, "process_agent", lambda pid: WORKER if pid == 1 else "")
    monkeypatch.setattr(tell, "process_cwds", lambda pids: {pid: "/process-cwd" for pid in pids})
    monkeypatch.setattr(tell, "queue_message", lambda *a: pytest.fail("unexpected send"))
    assert perform(monitor(client), tmp_path) == 2
    reports = list(map(json.loads, capsys.readouterr().out.splitlines()))
    assert [report["report"] for report in reports] == [1, 2, 3]
    assert [report["elapsed_seconds"] for report in reports] == [3, 6, 9]
    final = reports[-1]
    assert json.loads((tmp_path / tell.LATEST).read_text()) == final
    diag = {item["agent"]["id"]: item for item in final["diagnostics"]}
    assert diag[WORKER]["lead"]["id"] == LEAD
    assert diag[LEAD]["pending_permissions"][0]["request"]["name"] == "Question"
    assert len(diag[WORKER]["activity"]["content"]) == 4000
    assert "\x1b" not in diag[WORKER]["activity"]["content"]
    assert "\u202e" not in diag[WORKER]["activity"]["content"]
    assert [p["command"] for p in diag[WORKER]["ps"]["processes"]] == ["bgrun", "gh-pr-wait", "claude"]
    assert diag[WORKER]["ps"]["processes"][0]["cwd"] == "/process-cwd"
    assert diag[WORKER]["ps"]["cwd"] == "/work"
    assert set(client.activity_reads) == {LEAD, WORKER}
    assert final["local_tui_processes_without_paseo_id"] == [{"pid": 4, "provider": "codex"}]


def test_ps_visibility_does_not_report_paseo_tagged_or_nested_providers(monkeypatch):
    monkeypatch.undo()
    rows = (
        " 10 1 /bin/zsh zsh\n"
        " 11 10 /opt/bin/node node /opt/codex.mjs\n"
        " 12 11 /opt/bin/claude claude\n"
        " 13 10 /opt/bin/hermes hermes\n"
    )
    monkeypatch.setattr(tell, "ps_rows", lambda *args: rows)
    assert tell.standalone_tuis(
        tell.process_table(), lambda pid: LEAD if pid == 13 else "",
    ) == [{"pid": 11, "provider": "codex"}]


def test_empty_early_exit_and_state_mode_and_status(monkeypatch, tmp_path, capsys):
    assert perform(monitor(Daemon(row(CALLER))), tmp_path) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["elapsed_seconds"] == 0
    assert report["kind"] == "complete"
    assert stat.S_IMODE((tmp_path / tell.LATEST).stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == [tell.LATEST]
    monkeypatch.setenv(tell.STATE_ENV, str(tmp_path))
    assert tell.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == report


def test_symlink_refusal(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    source = outside / "other.json"
    source.write_text("original")
    latest = tmp_path / tell.LATEST
    latest.symlink_to(source)
    with tell.state_directory(tmp_path) as fd, pytest.raises(OSError):
        tell.write_report(tmp_path, fd, {"kind": "complete"})
    assert source.read_text() == "original"
    assert tell.main(["status", "--state-dir", str(tmp_path), "--json"]) == 1
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError), tell.state_directory(link, create=True):
        pytest.fail("followed symlink directory")


@pytest.mark.parametrize("command", [
    ["plan", "--quiet", "--dry-run", "--json"],
    ["run", "--message", "text", "--dry-run", "--json"],
    ["quiet", "maintenance", "--dry-run", "--json"],
])
def test_plan_and_dry_run_have_no_mutating_calls(command, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(tell.STATE_ENV, str(tmp_path / "absent"))
    monkeypatch.setattr(tell, "PaseoClient", lambda **kw: Daemon(row(CALLER), row(WORKER)))
    monkeypatch.setattr(tell, "resolve_paseo_agent_id", lambda: CALLER)
    monkeypatch.setattr(tell.ade_send_guard, "guard", lambda *a, **kw: pytest.fail("send guard called"))
    monkeypatch.setattr(tell, "queue_message", lambda *a: pytest.fail("send called"))
    assert tell.main(command) == 0
    assert json.loads(capsys.readouterr().out)["plan"][0]["target"]["id"] == WORKER
    assert not os.path.exists(tmp_path / "absent")


def test_notified_lead_waking_to_running_is_not_re_notified(monkeypatch, tmp_path):
    client = Daemon(row(CALLER), row(LEAD, "idle"), row(WORKER, labels={"ade.lead": LEAD}))
    clock = Clock()
    sends = []

    def send(_client, target, prompt, _env):
        sends.append((clock.now, target))
        return "queued"

    def tick(now):
        if now == 1:
            # Lead wakes up to process the queued delivery, then goes back idle at tick 2.
            client.agents[LEAD]["status"] = "running"
        elif now == 2:
            client.agents[LEAD]["status"] = "idle"
            client.agents[WORKER]["status"] = "idle"
            ack = f"ack {CALLER} " + "round"
            del ack
        if now == 4:
            pass

    def send_capture(_client, target, prompt, _env):
        sends.append((clock.now, target, prompt.splitlines()[-1]))
        return "queued"

    def tick2(now):
        if now == 1:
            client.agents[LEAD]["status"] = "running"
        elif now == 2:
            client.agents[LEAD]["status"] = "idle"
            client.agents[WORKER]["status"] = "idle"
        elif now == 4 and sends:
            client.timeline[LEAD] = [{"item": {"type": "assistant_message", "text": sends[0][2]}}]

    del sends[:]
    clock.on_tick = tick2
    monkeypatch.setattr(tell, "queue_message", send_capture)
    assert perform(monitor(client, clock), tmp_path) == 0
    assert [(w, t) for w, t, _ in sends] == [(0, LEAD)]


@pytest.mark.parametrize("status", ["starting", "initializing"])
def test_quiet_waits_for_transitional_starting_or_initializing_agents(monkeypatch, tmp_path, status):
    client = Daemon(row(CALLER), row(WORKER, status))
    clock = Clock()
    sends = []

    def send(_client, target, prompt, _env):
        sends.append((clock.now, target))
        ack = prompt.splitlines()[-1]
        client.timeline[target] = [{"item": {"type": "assistant_message", "text": ack}}]
        return "queued"

    def tick(now):
        if now == 2:
            client.agents[WORKER]["status"] = "idle"

    clock.on_tick = tick
    monkeypatch.setattr(tell, "queue_message", send)
    assert perform(monitor(client, clock), tmp_path) == 0
    assert sends == [(2, WORKER)]


def test_broadcast_discovers_initially_idle_agents(monkeypatch, tmp_path, capsys):
    client = Daemon(row(CALLER), row(LEAD, "idle"), row(WORKER, "idle", labels={"ade.lead": LEAD}))
    sends = []

    def send(_client, target, prompt, _env):
        sends.append((target, prompt))
        ack = prompt.splitlines()[-1]
        client.timeline[target] = [{"item": {"type": "assistant_message", "text": ack}}]
        return "queued"

    monkeypatch.setattr(tell, "queue_message", send)
    assert perform(monitor(client, command=("run", "--message", "Heads up")), tmp_path) == 0
    assert [t for t, _ in sends] == [LEAD]
    assert "Heads up" in sends[0][1]
    assert LEAD in sends[0][1] and WORKER in sends[0][1]


def test_operator_send_receipt_waits_for_explicit_ack(monkeypatch, tmp_path, capsys):
    client = Daemon(row(WORKER))
    clock = Clock()
    sends = []

    def send(_client, target, prompt, env):
        assert "PASEO_AGENT_ID" not in env
        sends.append((clock.now, target, prompt.splitlines()[-1]))
        return "sent"

    def tick(now):
        if now == 1:
            client.agents[WORKER]["status"] = "idle"
        elif now == 4 and sends:
            client.timeline[WORKER] = [{"item": {"type": "assistant_message", "text": sends[0][2]}}]

    clock.on_tick = tick
    monkeypatch.setattr(tell, "queue_message", send)
    args = tell.parse_args(["quiet", "--interval", "3", "--poll-seconds", "1", "--json"])
    session = tell.Monitor(args, client, "", clock=clock, sleep=clock.sleep)
    assert perform(session, tmp_path) == 0
    assert sends == [(1, WORKER, sends[0][2])]
    assert "ack operator " in sends[0][2]
    progress, complete = map(json.loads, capsys.readouterr().out.splitlines())
    assert progress["pending"] == [WORKER]
    assert complete["deliveries"][0]["status"] == "acknowledged"
