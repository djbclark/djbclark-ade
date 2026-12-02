"""Chain repair at role enrollment, with the real completion-notice entry point."""
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
from uuid import UUID

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))

import ade_coord as coord  # noqa: E402


def _id(n):
    return str(UUID(int=n))


LEAD, PRED, FOREIGN, WORKER, OTHER, ARCHIVED, RETIRED, EXISTING, STATIC, PENDING, CLOSED, CHILD_LEAD = (
    _id(n) for n in range(1, 13)
)
ROLE = "chain_role"


def _row(agent, lead=None, **labels):
    return {"id": agent, "status": "running", "labels": {"ade.lead": lead, **labels}}


@pytest.fixture
def chain(tmp_path, monkeypatch):
    home = tmp_path / "paseo"
    state = tmp_path / "self-session"
    state.mkdir()
    (state / f"handoff-{PRED}.json").write_text(json.dumps({
        "home": str(home), "kind": "handoff", "status": "archived",
        "predecessor": PRED, "successor": LEAD, "ack": {"agent_id": LEAD},
    }))
    monkeypatch.setenv("PASEO_HOME", str(home))
    monkeypatch.setenv("ADE_SELF_SESSION_STATE", str(state))
    monkeypatch.setenv("PASEO_AGENT_ID", LEAD)
    cfg = {
        "generation": "g1", "identity": {"host": "h1", "server": "s1"},
        "state_dir": str(tmp_path / "coord"), "roles": {ROLE: {}}, "aliases": {},
        "assignments": {STATIC: {"recipient_role": "static_role", "message_id": "kept"}},
    }
    snap = {"record": {
        "role_id": ROLE, "generation": "g1", "owner": {**cfg["identity"], "agent": LEAD},
        "state": "active", "ownership_epoch": 2,
    }, "revision": 1}
    rows = [
        _row(LEAD, PRED), _row(PRED, LEAD) | {"archived": True}, _row(WORKER, PRED),
        _row(OTHER, FOREIGN), _row(ARCHIVED, LEAD) | {"archived": True},
        _row(RETIRED, LEAD, **{"ade.retired": "1"}), _row(CLOSED, PRED) | {"status": "closed"},
        _row(EXISTING, PRED), _row(STATIC, LEAD), _row(PENDING, PRED),
        _row(CHILD_LEAD, PRED, **{"ade.box": "LEAD"}),
    ]
    assignments = {EXISTING: {"revision": 1, "record": {
        "recipient_role": ROLE, "message_id": "original-footer", "ownership_epoch": 1,
    }}}
    created = []

    def call(command, request, *, cfg):
        if command == "role enroll":
            cfg["aliases"][LEAD] = ROLE
            return {"role": snap}
        if command == "role get":
            return snap
        if command == "assignment get":
            assignment = assignments.get(request["worker_id"])
            if assignment and request.get("message_id", assignment["record"]["message_id"]) == assignment["record"]["message_id"]:
                return assignment
            return None
        if command == "role assign-worker":
            worker = request["worker_id"]
            if worker in assignments:
                assert assignments[worker]["record"]["message_id"] == request["message_id"]
                return assignments[worker]
            created.append(worker)
            assignments[worker] = {"revision": 2, "record": {
                "recipient_role": ROLE, "message_id": request["message_id"],
                "ownership_epoch": snap["record"]["ownership_epoch"],
            }}
            return assignments[worker]
        assert command == "report publish"
        report = request["report"]
        assert report["message_id"] == assignments[report["payload"]["sender"]]["record"]["message_id"]
        return {"revision": 5}

    monkeypatch.setattr(coord, "config", lambda **kw: cfg)
    monkeypatch.setattr(coord, "call", call)
    monkeypatch.setattr(coord, "_list_chain_agents", lambda _home: rows)
    coord.queue_pending_assignment(cfg, ROLE, PENDING, "queued-footer")
    return cfg, snap, assignments, created


def test_enroll_repairs_completed_chain_and_completion_cli_uses_original_requester(chain, monkeypatch, capsys):
    cfg, _, assignments, created = chain
    enrolled = coord.enroll_role({"owner": LEAD, "role_id": ROLE})
    assert enrolled["worker_rebind"] == {
        "bound": [WORKER, PENDING], "skipped": {EXISTING: "already-assigned", STATIC: "static-other-role"},
        "warnings": [],
    }
    assert set(assignments) == {WORKER, PENDING, EXISTING}
    assert PRED not in cfg["aliases"]

    loader = importlib.machinery.SourceFileLoader("chain_completion_notice", str(ROOT / "bin" / "completion-notice"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    monkeypatch.setattr(mod, "_coord", lambda: coord)

    def send(worker, *extra):
        rc = mod.main(["--send", "--requester", PRED, "--title", "work", "--status", "done",
                       "--sender", worker, *extra])
        return rc, json.loads(capsys.readouterr().out)

    for w, extra in [(WORKER, []), (PENDING, ["--msg-id", "queued-footer"]),
                     (EXISTING, ["--msg-id", "original-footer"])]:
        rc, obj = send(w, *extra)
        assert rc == 0 and obj["status"] == "broker-accepted"
        assert obj["msg_id"] == assignments[w]["record"]["message_id"]
    assert send(OTHER) == (4, {"status": "failed", "error": "PRODUCER_ASSIGNMENT_REQUIRED"})
    assert send(WORKER, "--msg-id", "unassigned-round") == (
        4, {"status": "failed", "error": "PRODUCER_ASSIGNMENT_REQUIRED"},
    )

    retried = coord.enroll_role({"owner": LEAD, "role_id": ROLE})["worker_rebind"]
    assert retried["bound"] == []
    assert set(retried["skipped"]) == {WORKER, PENDING, EXISTING, STATIC}
    assert created == [WORKER, PENDING]


def test_rebind_rejects_non_owner_and_owner_fenced_after_discovery(chain, monkeypatch):
    _, snap, _, created = chain
    assert coord.rebind_chain_workers(ROLE, FOREIGN)["warnings"]
    assert coord.rebind_chain_workers(ROLE, None)["warnings"]

    list_agents = coord._list_chain_agents

    def advance_epoch(home):
        snap["record"]["ownership_epoch"] += 1
        return list_agents(home)

    monkeypatch.setattr(coord, "_list_chain_agents", advance_epoch)
    result = coord.rebind_chain_workers(ROLE, LEAD)
    assert result["bound"] == created == []
    assert result["warnings"] == [f"Could not verify or bind producer for {WORKER}"]


def test_rebind_does_not_use_chain_labels_without_a_completed_edge(chain, monkeypatch):
    cfg, _, _, created = chain
    monkeypatch.setattr(coord, "_list_chain_agents", lambda _home: [
        _row(LEAD, **{"ade.chain": FOREIGN}),
        _row(OTHER, FOREIGN, **{"ade.chain": FOREIGN}),
    ])
    assert coord.rebind_chain_workers(ROLE, LEAD, cfg=cfg) == {"bound": [], "skipped": {}, "warnings": []}
    assert created == []


def test_enrollment_reports_broker_binding_failure_without_losing_enrollment(chain, monkeypatch):
    _, _, assignments, created = chain
    broker_call = coord.call

    def unavailable(command, request, *, cfg):
        if command == "role assign-worker":
            raise coord.CoordinationError("private broker diagnostics")
        return broker_call(command, request, cfg=cfg)

    monkeypatch.setattr(coord, "call", unavailable)
    enrolled = coord.enroll_role({"owner": LEAD, "role_id": ROLE})
    assert enrolled["role"]["record"]["owner"]["agent"] == LEAD
    assert enrolled["worker_rebind"]["warnings"] == [f"Could not verify or bind producer for {WORKER}"]
    assert set(assignments) == {EXISTING}
    assert created == []
