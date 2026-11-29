"""Tests for bin/ade_transcript_capture.py, ade_paseo_client.get_agent_activity,
and ade_self_session pre-archive transcript capture."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"


def _load(name: str):
    path = BIN / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cap = _load("ade_transcript_capture")
pc = _load("ade_paseo_client")
ss = _load("ade_self_session")


class FakeClient:
    def __init__(self, activities=None, inspects=None, agents=None):
        self.activities = dict(activities or {})
        self.inspects = dict(inspects or {})
        self.agents = list(agents or [])
        self.calls = []
        self.mcp = self

    def get_agent_activity(self, agent_id, *, limit=None, server_id=None):
        self.calls.append(("get_agent_activity", agent_id, limit, server_id))
        val = self.activities[agent_id]
        if isinstance(val, Exception):
            raise val
        return dict(val)

    def inspect_agent(self, agent_id, *, cli_shape=True):
        self.calls.append(("inspect_agent", agent_id, cli_shape))
        if agent_id not in self.inspects:
            raise pc.DaemonError("not found")
        val = self.inspects[agent_id]
        if isinstance(val, Exception):
            raise val
        return dict(val)

    def list_agents(self, **kwargs):
        self.calls.append(("list_agents", kwargs))
        return list(self.agents)


def test_mcp_and_paseo_client_get_agent_activity():
    seen = []

    def fake_opener(url, body, headers, timeout):
        req = json.loads(body.decode("utf-8"))
        seen.append(req)
        assert req["method"] == "tools/call"
        assert req["params"]["name"] == "get_agent_activity"
        resp = {
            "jsonrpc": "2.0",
            "id": req["id"],
            "result": {
                "structuredContent": {
                    "agentId": req["params"]["arguments"]["agentId"],
                    "updateCount": 144,
                    "content": "Showing all 144 activities\n\n[User] hello",
                    "currentModeId": "full-access",
                    "serverId": "srv_local",
                }
            },
        }
        return 200, "application/json", json.dumps(resp).encode("utf-8")

    client = pc.PaseoClient(url="http://127.0.0.1:7263", opener=fake_opener)
    out = client.get_agent_activity("agent-archived-1", limit=50, server_id="srv_remote")
    assert out["updateCount"] == 144
    assert "Showing all 144 activities" in out["content"]
    assert seen[0]["params"]["arguments"] == {
        "agentId": "agent-archived-1",
        "limit": 50,
        "serverId": "srv_remote",
    }

    with pytest.raises(ValueError):
        client.get_agent_activity("")
    with pytest.raises(ValueError):
        client.get_agent_activity("a", limit=0)
    with pytest.raises(ValueError):
        client.get_agent_activity("a", limit=True)


def test_capture_live_and_archived_and_private_permissions(tmp_path):
    store = tmp_path / "captures"
    aid = "29102b5b-61ab-430f-8877-e451a7a0cab5"
    client = FakeClient(
        activities={
            aid: {
                "agentId": aid,
                "updateCount": 84,
                "content": "Showing all 84 activities\n\n[User] Quoted ruling text here.",
                "currentModeId": "full-access",
                "serverId": "srv_local",
            }
        },
        inspects={
            aid: {
                "Title": "Dann Chat 5",
                "Provider": "claude",
                "Model": "opus",
                "Cwd": "/tmp/repo",
                "WorkspaceId": "wks_1",
                "Status": "idle",
                "Archived": True,
                "ParentAgentId": None,
                "Labels": {"ade.lead": "lead-1"},
            }
        },
    )

    summary = cap.capture_agent(aid, client=client, store_dir=store, now_fn=lambda: "2026-11-29T02:00:00Z")
    assert summary["status"] == "captured"
    assert summary["update_count"] == 84
    assert summary["archived"] is True
    assert summary["title"] == "Dann Chat 5"

    out_file = store / f"{aid}.json"
    assert stat.S_IMODE(store.stat().st_mode) == 0o700
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600

    loaded = cap.load_capture(aid, store_dir=store)
    assert loaded["schema_version"] == 1
    assert loaded["content"].endswith("Quoted ruling text here.")
    assert loaded["metadata"]["archived"] is True

    # Identical re-capture reports unchanged
    again = cap.capture_agent(aid, client=client, store_dir=store)
    assert again["status"] == "unchanged"

    # Empty or regressed capture does not clobber richer capture without --force
    client.activities[aid] = {"agentId": aid, "updateCount": 0, "content": ""}
    preserved = cap.capture_agent(aid, client=client, store_dir=store)
    assert preserved["status"] == "preserved_existing"
    assert cap.load_capture(aid, store_dir=store)["update_count"] == 84

    # With force=True it overwrites
    forced = cap.capture_agent(aid, client=client, store_dir=store, force=True)
    assert forced["status"] == "captured"
    assert cap.load_capture(aid, store_dir=store)["update_count"] == 0


def test_capture_rejects_traversal_symlinks_and_unsafe_store_mode(tmp_path):
    store = tmp_path / "captures"
    client = FakeClient(activities={"good-1": {"agentId": "good-1", "updateCount": 1, "content": "ok"}})

    for bad_id in ("../escape", "a/b", ".hidden", "foo..bar", ""):
        with pytest.raises(ValueError):
            cap.capture_agent(bad_id, client=client, store_dir=store)

    # Symlink store rejected
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    sym_store = tmp_path / "sym"
    sym_store.symlink_to(real_dir)
    with pytest.raises(cap.CaptureError, match="symlink"):
        cap.capture_agent("good-1", client=client, store_dir=sym_store)

    # Group-writable store rejected without chmodding it
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir()
    os.chmod(unsafe, 0o775)
    with pytest.raises(cap.CaptureError, match="unsafe permissions"):
        cap.capture_agent("good-1", client=client, store_dir=unsafe)
    assert stat.S_IMODE(unsafe.stat().st_mode) == 0o775

    # Symlink target inside valid store rejected
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o700)
    victim = tmp_path / "victim.json"
    victim.write_text("keep")
    (safe / "good-1.json").symlink_to(victim)
    with pytest.raises(cap.CaptureError):
        cap.capture_agent("good-1", client=client, store_dir=safe)
    assert victim.read_text() == "keep"


def test_batch_capture_and_list_captures(tmp_path):
    store = tmp_path / "captures"
    client = FakeClient(
        agents=[{"id": "seat-1"}, {"id": "seat-2"}, {"id": "seat-bad"}],
        activities={
            "seat-1": {"agentId": "seat-1", "updateCount": 10, "content": "one"},
            "seat-2": {"agentId": "seat-2", "updateCount": 20, "content": "two"},
            "seat-bad": pc.DaemonError("boom"),
        },
        inspects={
            "seat-1": {"Title": "Dann Chat 5", "Archived": True},
        },
    )
    res = cap.batch_capture(client=client, store_dir=store, include_archived=True, since_hours=48)
    assert res["total"] == 3
    assert res["captured"] == 2
    assert len(res["errors"]) == 1
    assert res["errors"][0]["agent_id"] == "seat-bad"

    listed = cap.list_captures(store_dir=store)
    assert [r["agent_id"] for r in listed] == ["seat-1", "seat-2"]
    assert listed[0]["title"] == "Dann Chat 5"


def _make_finish_fixture(tmp_path, pred_id, succ_id, events):
    state_dir = tmp_path / "self-session"
    paseo_home = tmp_path / "paseo"
    paseo_home.mkdir()
    ckpt = tmp_path / "HANDOFF_test.md"
    ckpt.write_text("# Handoff\n", encoding="utf-8")

    def fake_runner(cmd, **kwargs):
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, "a" * 40 + "\n", "")
        if cmd[4:6] == ["agent", "inspect"]:
            aid = cmd[6]
            archived = aid == pred_id and ("archive", pred_id) in events
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "Id": aid,
                    "Status": "idle",
                    "Archived": archived,
                    "PendingPermissions": [],
                    "Cwd": str(tmp_path),
                    "Provider": "claude",
                    "Model": "opus",
                    "ParentAgentId": None,
                    "Title": "Predecessor" if aid == pred_id else "Successor",
                    "Labels": {},
                }),
                "",
            )
        if cmd[4:6] == ["agent", "ls"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps([{"id": pred_id, "status": "idle"}, {"id": succ_id, "status": "running"}]), ""
            )
        if cmd[4:6] == ["agent", "archive"]:
            events.append(("archive", cmd[6]))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"agentId": cmd[6], "archived": True}), "")
        if cmd[4:6] == ["agent", "update"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"success": True}), "")
        return subprocess.CompletedProcess(cmd, 0, "{}", "")

    record = {
        "schema_version": 1,
        "token": "tok-1",
        "home": str(paseo_home.resolve()),
        "predecessor": pred_id,
        "successor": succ_id,
        "cwd": str(tmp_path),
        "head": "a" * 40,
        "provider": "claude",
        "model": "opus",
        "mode_plan": {"mode_id": "bypassPermissions"},
        "checkpoint": str(ckpt),
        "checkpoint_sha256": hashlib.sha256(ckpt.read_bytes()).hexdigest(),
        "status": "acknowledged",
        "ack": {"by": succ_id, "at": "2026-11-29T00:00:00Z"},
    }
    return state_dir, paseo_home, fake_runner, record


def test_self_session_finish_captures_predecessor_before_archive(tmp_path):
    events = []
    capture_dir = tmp_path / "captures"
    pred_id = "11111111-1111-4111-8111-111111111111"
    succ_id = "22222222-2222-4222-8222-222222222222"
    state_dir, paseo_home, fake_runner, record = _make_finish_fixture(tmp_path, pred_id, succ_id, events)

    def fake_capturer(agent_id):
        events.append(("capture", agent_id))
        return cap.capture_agent(
            agent_id,
            client=FakeClient(
                activities={agent_id: {"agentId": agent_id, "updateCount": 12, "content": "pre-archive feed"}}
            ),
            store_dir=capture_dir,
        )

    svc = ss.Service(
        state_dir,
        paseo_home,
        env={"PASEO_AGENT_ID": succ_id, "ADE_TRANSCRIPT_CAPTURE_DIR": str(capture_dir)},
        runner=fake_runner,
        verifier=lambda _plan, _row: {"ok": True},
        clock=lambda: 0.0,
        sleep=lambda _: None,
        transcript_capturer=fake_capturer,
    )
    target = state_dir / f"handoff-{pred_id}.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    svc.save(target, record)

    out = svc.finish(target, stable=0, timeout=0)
    assert out["status"] == "archived"
    assert events == [("capture", pred_id), ("archive", pred_id)]
    assert out["transcript_capture"]["status"] == "captured"
    assert out["transcript_capture"]["update_count"] == 12
    assert cap.load_capture(pred_id, store_dir=capture_dir)["content"] == "pre-archive feed"


def test_self_session_finish_capture_error_never_blocks_retirement_and_recovers_on_rerun(tmp_path):
    events = []
    capture_dir = tmp_path / "captures"
    pred_id = "33333333-3333-4333-8333-333333333333"
    succ_id = "44444444-4444-4444-8444-444444444444"
    state_dir, paseo_home, fake_runner, record = _make_finish_fixture(tmp_path, pred_id, succ_id, events)

    attempts = {"n": 0}

    def flaky_capturer(agent_id):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise pc.DaemonError("mcp unavailable")
        return cap.capture_agent(
            agent_id,
            client=FakeClient(
                activities={agent_id: {"agentId": agent_id, "updateCount": 9, "content": "post-archive recovery"}}
            ),
            store_dir=capture_dir,
        )

    svc = ss.Service(
        state_dir,
        paseo_home,
        env={"PASEO_AGENT_ID": succ_id, "ADE_TRANSCRIPT_CAPTURE_DIR": str(capture_dir)},
        runner=fake_runner,
        verifier=lambda _plan, _row: {"ok": True},
        clock=lambda: 0.0,
        sleep=lambda _: None,
        transcript_capturer=flaky_capturer,
    )
    target = state_dir / f"handoff-{pred_id}.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    svc.save(target, record)

    out = svc.finish(target, stable=0, timeout=0)
    assert out["status"] == "archived"
    assert out["transcript_capture"]["status"] == "error"
    assert "DaemonError" in out["transcript_capture"]["error"]

    # Idempotent re-run recovers capture post-archive
    out2 = svc.finish(target, stable=0, timeout=0)
    assert out2["transcript_capture"]["status"] == "captured"
    assert cap.load_capture(pred_id, store_dir=capture_dir)["content"] == "post-archive recovery"
