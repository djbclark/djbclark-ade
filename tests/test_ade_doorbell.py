"""Exercise disk-first admission and acknowledgment without a live daemon."""
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "claude" / "hooks"))
import ade_doorbell as bell
import doorbell_inbox_hook as hook

SENDER = "1c232db7-1200-44ba-8227-f95ce32bc026"
TARGET = "cf5e24ba-1610-45d5-ad94-4dc2b2263722"
SUCCESSOR = "4403cc64-4417-4d78-89e2-d741236b3145"
REQUEST = "591881dc-a3ce-45df-b538-e3a21d715232"
REQUEST_2 = "691881dc-a3ce-45df-b538-e3a21d715232"
REQUEST_3 = "791881dc-a3ce-45df-b538-e3a21d715232"
T0 = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)


class Daemon:
    target = SimpleNamespace(ws_url="ws://127.0.0.1:7263/ws")

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.cards = {}
        self.labels = {}
        self.providers = {}
        self.compacting = {}
        self.can_steer = {}
        self.server_info = {"features": {"agentMessageQueue": True}, "forkBuild": bell.PROTECTED_FORK}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def fetch_agent(self, ident):
        info = {
            "id": ident,
            "archivedAt": None,
            "pendingPermissions": self.cards.get(ident, []),
            "labels": self.labels.get(ident, {}),
            "provider": self.providers.get(ident, "antigravity/gemini-4-neon"),
        }
        if ident in self.compacting:
            info["isCompacting"] = self.compacting[ident]
        if ident in self.can_steer:
            info["canSteer"] = self.can_steer[ident]
        return info

    def rpc(self, message, **kwargs):
        req_id = message["messageId"]
        request = self.root / req_id / "request.json"
        receipt = self.root / req_id / "receipt.json"
        req_data = json.loads(request.read_text())
        assert req_data["prompt"]
        assert json.loads(receipt.read_text())["submission"] == "unknown"
        assert stat.S_IMODE(request.stat().st_mode) == stat.S_IMODE(receipt.stat().st_mode) == 0o600
        assert message["type"] == "send_agent_message_request"
        assert message["activeTurnBehavior"] == "queue"
        assert message["sourceAgentId"] == SENDER
        assert req_data["prompt"] not in message["text"]
        assert kwargs == {"expected_type": "send_agent_message_response", "timeout": 30}
        self.calls.append(message)
        return {"agentId": message["agentId"], "accepted": True, "deliveryStatus": "queued",
                "messageId": req_id}, []


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = (tmp_path / "private state").resolve()
    daemon = Daemon(root)
    monkeypatch.setattr(bell.ade_coord, "role_for", lambda _: None)
    monkeypatch.setattr(bell.ade_send_guard, "guard", lambda target, **_: bell.ade_send_guard.Decision("pass", target))
    return root, daemon


def send(root, daemon):
    return bell.send_request(root, daemon, SENDER, TARGET, "read the code", REQUEST)


def test_persists_before_queuing_and_replays_receipt_without_another_send(world):
    root, daemon = world
    receipt = send(root, daemon)
    assert receipt["submission"] == "accepted" and receipt["paseo_status"] == "queued"
    assert send(root, daemon) == receipt
    assert len(daemon.calls) == 1
    with pytest.raises(bell.DoorbellError, match="different content"):
        bell.send_request(root, daemon, SENDER, TARGET, "other prompt", REQUEST)
    assert len(daemon.calls) == 1


def test_ambiguous_send_is_never_retried(world, monkeypatch):
    root, daemon = world
    execute = daemon.rpc

    def timeout(message, **kwargs):
        execute(message, **kwargs)
        raise bell.paseo_client.DaemonError("outcome unknown")

    monkeypatch.setattr(daemon, "rpc", timeout)
    receipt = send(root, daemon)
    assert receipt["submission"] == "unknown"
    assert send(root, daemon) == receipt
    assert len(daemon.calls) == 1


def test_pending_card_delays_admission_without_using_request_id(world):
    root, daemon = world
    daemon.cards[TARGET] = [{"id": "operator-card"}]
    with pytest.raises(bell.DoorbellError, match="pending card"):
        send(root, daemon)
    assert not daemon.calls and not (root / REQUEST).exists()
    daemon.cards[TARGET] = []
    assert send(root, daemon)["submission"] == "accepted"


def test_only_the_resolved_recipient_can_write_the_ack(world, monkeypatch):
    root, daemon = world
    monkeypatch.setattr(bell.ade_send_guard, "guard",
                        lambda *_, **__: bell.ade_send_guard.Decision("redirect", SUCCESSOR))
    receipt = send(root, daemon)
    assert receipt["requested_target"] == TARGET and receipt["target"] == SUCCESSOR
    with pytest.raises(bell.DoorbellError, match="named recipient"):
        bell.acknowledge(root, daemon, TARGET, REQUEST)
    ack = bell.acknowledge(root, daemon, SUCCESSOR, REQUEST)
    assert ack == json.loads(Path(receipt["ack_path"]).read_text())
    assert ack["status"] == "acknowledged"


def test_refuses_unsupported_daemon_and_self_redirect_before_writing(world, monkeypatch):
    root, daemon = world
    supported = daemon.server_info
    daemon.server_info = {"features": {"agentMessageQueue": True}}
    with pytest.raises(bell.DoorbellError, match="cannot guarantee"):
        send(root, daemon)
    daemon.server_info = supported
    monkeypatch.setattr(bell.ade_send_guard, "guard",
                        lambda *_, **__: bell.ade_send_guard.Decision("redirect", SENDER))
    with pytest.raises(bell.DoorbellError, match="must target another agent"):
        send(root, daemon)
    assert not daemon.calls and not (root / REQUEST).exists()


def test_staging_failure_leaves_the_request_id_reusable(world, monkeypatch):
    root, daemon = world
    write = bell.write_atomic_json

    def fail_receipt(path, payload):
        if path.name == "receipt.json":
            raise bell.ArchiveRequestError("test disk error")
        write(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(bell, "write_atomic_json", fail_receipt)
        with pytest.raises(bell.ArchiveRequestError, match="test disk error"):
            send(root, daemon)
    assert not daemon.calls and not (root / REQUEST).exists()
    assert send(root, daemon)["submission"] == "accepted"


def test_class0_control_enforces_ade_lead_lineage_and_local_transport(world):
    root, daemon = world
    with pytest.raises(bell.DoorbellError, match="ade.lead lineage"):
        bell.send_request(root, daemon, SENDER, TARGET, "stop now", REQUEST,
                          delivery_class=0, authority="control", now=T0)
    with pytest.raises(bell.DoorbellError, match="origin_transport=local"):
        bell.send_request(root, daemon, SENDER, TARGET, "stop now", REQUEST,
                          delivery_class=0, authority="safety", origin_transport="nats", now=T0)
    daemon.labels[TARGET] = {"ade.lead": SENDER}
    receipt = bell.send_request(root, daemon, SENDER, TARGET, "stop now", REQUEST,
                                delivery_class=0, authority="control", now=T0)
    assert receipt["submission"] == "accepted" and receipt["delivery_class"] == 0
    # Class 0 surfaces immediately (0s wait)
    inbox = bell.check_inbox(root, daemon, TARGET, now=T0)
    assert inbox["eligible"] is True
    assert [i["id"] for i in inbox["items"]] == [REQUEST]
    # If ade.lead lineage is revoked later, check_inbox refuses to surface it
    daemon.labels[TARGET] = {}
    revoked = bell.check_inbox(root, daemon, TARGET, now=T0)
    assert revoked["items"] == []


def test_aging_coalescing_and_class3_exclusion(world):
    root, daemon = world
    bell.send_request(root, daemon, SENDER, TARGET, "blocking question", REQUEST,
                      delivery_class=1, now=T0)
    bell.send_request(root, daemon, SENDER, TARGET, "done report", REQUEST_2,
                      delivery_class=2, now=T0)
    bell.send_request(root, daemon, SENDER, TARGET, "fyi ack", REQUEST_3,
                      delivery_class=3, now=T0)
    # At +60s nothing has aged enough
    assert bell.check_inbox(root, daemon, TARGET, now=T0 + timedelta(seconds=60))["items"] == []
    # At +120s Class 1 surfaces; Class 2 waits until 240s; Class 3 never surfaces
    at_120 = bell.check_inbox(root, daemon, TARGET, now=T0 + timedelta(seconds=120))
    assert [i["id"] for i in at_120["items"]] == [REQUEST]
    # At +240s Class 1 and Class 2 coalesce into one ordered batch; Class 3 still excluded
    at_240 = bell.check_inbox(root, daemon, TARGET, now=T0 + timedelta(seconds=240))
    assert [i["id"] for i in at_240["items"]] == [REQUEST, REQUEST_2]


def test_inbox_enforces_pending_cards_nosteer_external_review_and_transports(world):
    root, daemon = world
    bell.send_request(root, daemon, SENDER, TARGET, "local c1", REQUEST,
                      delivery_class=1, origin_transport="local", now=T0)
    bell.send_request(root, daemon, SENDER, TARGET, "cloud c1", REQUEST_2,
                      delivery_class=1, origin_transport="cloud", now=T0)
    due = T0 + timedelta(seconds=180)
    # Cloud transport never surfaces even when aged
    assert [i["id"] for i in bell.check_inbox(root, daemon, TARGET, now=due)["items"]] == [REQUEST]

    # Pending permission blocks recipient fail-closed
    daemon.cards[TARGET] = [{"id": "ask-1"}]
    res = bell.check_inbox(root, daemon, TARGET, now=due)
    assert res["eligible"] is False and res["reason"] == "pending_permission" and res["items"] == []
    daemon.cards[TARGET] = []

    # Future or invalid ade.nosteer_until blocks fail-closed; expired allows
    daemon.labels[TARGET] = {"ade.nosteer_until": "2026-12-10T21:00:00Z"}
    res = bell.check_inbox(root, daemon, TARGET, now=due)
    assert res["eligible"] is False and res["reason"] == "nosteer_until" and res["items"] == []
    daemon.labels[TARGET] = {"ade.nosteer_until": "not-a-timestamp"}
    res = bell.check_inbox(root, daemon, TARGET, now=due)
    assert res["eligible"] is False and res["reason"] == "invalid_nosteer_until" and res["items"] == []
    daemon.labels[TARGET] = {"ade.nosteer_until": "2026-12-10T19:00:00Z"}
    assert [i["id"] for i in bell.check_inbox(root, daemon, TARGET, now=due)["items"]] == [REQUEST]

    # External reviewer recipient or sender never surfaces
    daemon.labels[TARGET] = {"ade.kind": "external-review"}
    res = bell.check_inbox(root, daemon, TARGET, now=due)
    assert res["eligible"] is False and res["reason"] == "external_review" and res["items"] == []
    daemon.labels[TARGET] = {}
    daemon.labels[SENDER] = {"ade.kind": "external-review"}
    assert bell.check_inbox(root, daemon, TARGET, now=due)["items"] == []


def test_only_non_steerable_phase_and_posttooluse_hook_dedupe(world, monkeypatch):
    root, daemon = world
    bell.send_request(root, daemon, SENDER, TARGET, "secret prompt body NEVER INLINE", REQUEST,
                      delivery_class=1, now=T0)
    due = T0 + timedelta(seconds=180)
    # Steerable Claude outside Compact is skipped when only_non_steerable=True
    daemon.providers[TARGET] = "claude/sonnet-5-5"
    res = bell.check_inbox(root, daemon, TARGET, now=due, only_non_steerable=True)
    assert res["eligible"] is False and res["reason"] == "native_steer_supported"
    # Codex during Compact IS eligible
    daemon.providers[TARGET] = "codex/gpt-6.1-sol"
    daemon.compacting[TARGET] = True
    monkeypatch.setenv("PASEO_AGENT_ID", TARGET)
    monkeypatch.setenv("ADE_DOORBELL_STATE_DIR", str(root))
    monkeypatch.delenv("ADE_DOORBELL_HOOK_ALL", raising=False)
    # Pin time inside check_inbox via monkeypatch
    orig_check = bell.check_inbox
    monkeypatch.setattr(bell, "check_inbox", lambda *a, **kw: orig_check(*a, now=due, **kw))
    out = hook.run_hook(json.dumps({"tool_name": "Bash"}), ws_factory=lambda: daemon)
    assert out is not None
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "{inbox}" in ctx and REQUEST in ctx
    assert "secret prompt body NEVER INLINE" not in ctx
    # Second PostToolUse call does NOT re-emit already surfaced item
    assert hook.run_hook(json.dumps({"tool_name": "Bash"}), ws_factory=lambda: daemon) is None


def test_hook_fast_path_subprocess_exits_quietly_without_daemon(tmp_path):
    empty_dir = tmp_path / "empty-doorbell"
    env = dict(os.environ, PASEO_AGENT_ID=TARGET, ADE_DOORBELL_STATE_DIR=str(empty_dir))
    hook_path = Path(__file__).resolve().parents[1] / "claude" / "hooks" / "doorbell_inbox_hook.py"
    proc = subprocess.run([sys.executable, str(hook_path)], input="{}", text=True, capture_output=True, env=env)
    assert proc.returncode == 0 and proc.stdout == "" and proc.stderr == ""
