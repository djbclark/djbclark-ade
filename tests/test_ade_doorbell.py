"""Exercise disk-first admission and acknowledgment without a live daemon."""
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import ade_doorbell as bell

SENDER = "1c232db7-1200-44ba-8227-f95ce32bc026"
TARGET = "cf5e24ba-1610-45d5-ad94-4dc2b2263722"
SUCCESSOR = "4403cc64-4417-4d78-89e2-d741236b3145"
REQUEST = "591881dc-a3ce-45df-b538-e3a21d715232"


class Daemon:
    target = SimpleNamespace(ws_url="ws://127.0.0.1:7263/ws")

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.cards = {}
        self.server_info = {"features": {"agentMessageQueue": True}, "forkBuild": bell.PROTECTED_FORK}

    def fetch_agent(self, ident):
        return {"id": ident, "archivedAt": None, "pendingPermissions": self.cards.get(ident, [])}

    def rpc(self, message, **kwargs):
        request = self.root / REQUEST / "request.json"
        receipt = self.root / REQUEST / "receipt.json"
        assert json.loads(request.read_text())["prompt"] == "read the code"
        assert json.loads(receipt.read_text())["submission"] == "unknown"
        assert stat.S_IMODE(request.stat().st_mode) == stat.S_IMODE(receipt.stat().st_mode) == 0o600
        assert message["type"] == "send_agent_message_request"
        assert message["activeTurnBehavior"] == "queue"
        assert message["sourceAgentId"] == SENDER
        assert message["messageId"] == REQUEST
        assert "read the code" not in message["text"]
        assert kwargs == {"expected_type": "send_agent_message_response", "timeout": 30}
        self.calls.append(message)
        return {"agentId": message["agentId"], "accepted": True, "deliveryStatus": "queued",
                "messageId": REQUEST}, []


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
