"""Capture regressions for pagination, byte limits, and chunked storage."""

import hashlib
import json
import os
import stat
import struct
import sys
import tracemalloc
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import ade_paseo_client as pc  # noqa: E402
import ade_transcript_capture as capture  # noqa: E402

AGENT_ID = "archived-agent"


class TimelineClient(pc.WsClient):
    """Scripted timeline RPC with a new page generated on demand."""

    def __init__(self, count, text, *, stagnates=False):
        super().__init__("ws://127.0.0.1:7263/ws")
        self.count = count
        self.text = text
        self.stagnates = stagnates
        self.requests = []

    def rpc(self, request, **kwargs):
        seq = self.count - len(self.requests)
        direction = request["direction"]
        cursor = request.get("cursor")
        assert direction == ("tail" if not self.requests else "before")
        assert cursor == (None if not self.requests else {"epoch": "history", "seq": seq + 1})
        assert 1 <= request["limit"] <= pc.TIMELINE_PAGE_LIMIT
        self.requests.append(request)
        return {
            "agentId": AGENT_ID,
            "agent": {"currentModeId": "readonly"},
            "epoch": "history",
            "entries": [{"item": {"type": "assistant_message", "text": self.text(seq)}}],
            "startCursor": {"epoch": "history", "seq": seq + self.stagnates if cursor else seq},
            "hasOlder": seq > 1,
        }, []

    def inspect_agent(self, agent_id, *, cli_shape):
        return {"id": agent_id, "archivedAt": "2026-12-01T00:00:00Z"}


def test_capture_over_32_mb_is_ordered_and_bounds_memory(tmp_path, monkeypatch):
    monkeypatch.delenv(capture.ENV_MAX_BYTES, raising=False)
    chunk_size = 1024 * 1024
    count = 34

    def page_text(seq):
        return f"{seq:02d}" + "a" * (chunk_size - 2)

    with pytest.raises(pc.DaemonError, match="exceeded 32000000 byte cap"):
        TimelineClient(count, page_text).fetch_agent_activity(AGENT_ID)

    client = TimelineClient(count, page_text)
    tracemalloc.start()
    try:
        result = capture.capture_agent(AGENT_ID, client=client, store_dir=tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < pc.MAX_TIMELINE_CAPTURE_BYTES
    assert result["update_count"] == count
    assert result["content_bytes"] > pc.MAX_TIMELINE_CAPTURE_BYTES
    assert len(client.requests) == count
    assert result["archived"] is True

    expected_hash = hashlib.sha256(f"Showing all {count} activities\n\n".encode())
    for seq in range(1, count + 1):
        if seq > 1:
            expected_hash.update(b"\n")
        expected_hash.update(page_text(seq).encode())
    assert result["content_sha256"] == expected_hash.hexdigest()
    path = Path(result["path"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with path.open("rb") as stream:
        assert stream.readline().startswith(b'{"schema_version":2,')
    assert capture.list_captures(store_dir=tmp_path)[0]["content_sha256"] == expected_hash.hexdigest()
    refreshed = capture.capture_agent(
        AGENT_ID, client=TimelineClient(count, page_text), store_dir=tmp_path, max_bytes=40_000_000,
    )
    assert refreshed["status"] == "unchanged"


def test_chunked_capture_unicode_round_trip_and_tamper_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(capture, "MAX_CAPTURE_BYTES", 300)
    text = "a" * (capture._CHUNK_BYTES - 1) + '🦎\n\t"\\tail'
    out = capture.capture_agent(
        AGENT_ID, client=TimelineClient(1, lambda _: text), store_dir=tmp_path,
    )
    path = Path(out["path"])
    record = json.loads(path.read_text())
    expected = "Showing all 1 activity\n\n" + text
    assert "".join(record["content_chunks"]) == expected
    assert capture.load_capture(AGENT_ID, store_dir=tmp_path)["content"] == expected
    assert capture.main(["--store-dir", str(tmp_path), "show", AGENT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["content"] == expected

    with path.open("r+b") as stream:
        stream.seek(-8, os.SEEK_END)
        stream.write(b"x")
    assert capture.list_captures(store_dir=tmp_path) == []
    assert capture.main(["--store-dir", str(tmp_path), "show", AGENT_ID]) == 2
    assert capsys.readouterr().out == ""


def test_cli_cap_fails_atomically_and_override_wins(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(capture.ENV_MAX_BYTES, "110")
    monkeypatch.setattr(pc, "PaseoClient", lambda: TimelineClient(3, lambda seq: "v" * seq * 50))
    args = ["--store-dir", str(tmp_path), "capture", AGENT_ID, "--json"]
    assert capture.main(args) == 2
    assert "exceeded 110 byte cap" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []

    assert capture.main([*args, "--max-bytes", "600"]) == 0
    result = json.loads(capsys.readouterr().out)
    path = Path(result["path"])
    original = path.read_bytes()
    assert json.loads(original)["schema_version"] == 1
    assert capture.main([*args, "--max-bytes", "260", "--force"]) == 2
    assert "exceeded 260 byte cap" in capsys.readouterr().err
    assert path.read_bytes() == original


@pytest.mark.parametrize("invalid", ["0", "-1", "1.5"])
def test_invalid_cli_caps_are_rejected_before_fetch(tmp_path, monkeypatch, capsys, invalid):
    def unexpected_client():
        pytest.fail("invalid cap contacted the daemon")

    monkeypatch.setattr(pc, "PaseoClient", unexpected_client)
    args = ["--store-dir", str(tmp_path), "capture", AGENT_ID, "--max-bytes", invalid]
    if invalid == "1.5":
        with pytest.raises(SystemExit) as exc:
            capture.main(args)
        assert exc.value.code == 2
    else:
        assert capture.main(args) == 2
        assert "positive integer" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_stream_stagnation_aborts_without_publishing(tmp_path):
    with pytest.raises(pc.DaemonError, match="did not advance backward"):
        capture.capture_agent(
            AGENT_ID, client=TimelineClient(2, lambda _: "content", stagnates=True),
            store_dir=tmp_path,
        )
    assert list(tmp_path.iterdir()) == []


def test_stream_limit_across_multiple_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "TIMELINE_PAGE_LIMIT", 1)
    client = TimelineClient(4, str)
    capture.capture_agent(AGENT_ID, client=client, store_dir=tmp_path, limit=2)
    assert len(client.requests) == 2
    assert capture.load_capture(AGENT_ID, store_dir=tmp_path)["content"] == (
        "Showing 2 recent activities (limited to 2)\n\n3\n4"
    )


def test_fetch_one_page_accepts_explicit_cap_and_keeps_wire_limit(monkeypatch):
    with pytest.raises(ValueError, match="positive integer"):
        TimelineClient(1, str).fetch_agent_timeline(AGENT_ID, max_bytes=True)
    with pytest.raises(pc.DaemonError, match="exceeded 1 byte cap"):
        TimelineClient(1, str).fetch_agent_timeline(AGENT_ID, max_bytes=1)
    assert TimelineClient(1, str).fetch_agent_timeline(AGENT_ID, max_bytes=100)["agentId"] == AGENT_ID
    assert TimelineClient(1, str).fetch_agent_timeline(AGENT_ID)["agentId"] == AGENT_ID

    ws = pc._StdlibWebSocket(pc.parse_daemon_url("ws://127.0.0.1:7263/ws"), 1)
    frame_header = iter([b"\x81\x7f", struct.pack("!Q", pc.MAX_WS_BYTES + 1)])
    monkeypatch.setattr(ws, "_recv_exact", lambda *_: next(frame_header))
    with pytest.raises(pc.DaemonError, match="WebSocket message exceeded size limit"):
        ws.recv_json()


def test_oversize_page_retries_same_cursor_with_smaller_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "TIMELINE_PAGE_LIMIT", 4)

    class ResizingClient(TimelineClient):
        def __init__(self):
            super().__init__(3, str)
            self._max_message_bytes = 1024
            self.overflow_requests = []

        def rpc(self, request, **kwargs):
            if request.get("cursor") and request["limit"] > 1:
                self.overflow_requests.append((request["cursor"], request["limit"]))
                raise pc._WebSocketMessageTooLarge("oversized response")
            return super().rpc(request, **kwargs)

    client = ResizingClient()
    result = capture.capture_agent(AGENT_ID, client=client, store_dir=tmp_path)
    assert result["update_count"] == 3
    assert client.overflow_requests == [
        ({"epoch": "history", "seq": 3}, 4),
        ({"epoch": "history", "seq": 3}, 2),
    ]
    assert [request["limit"] for request in client.requests] == [4, 1, 1]
