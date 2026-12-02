"""Exercise history, identities and the read-only finder entry point."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = "6bb40703-df18-402e-9a4a-bf7ee528eb22"
OTHER = "511dfc61-2be7-450e-ad20-9d40cd9aca2f"
BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

import ade_find_tab as finder


@pytest.fixture
def inventory(monkeypatch, tmp_path):
    mirror = tmp_path / "mirror.jsonl"
    monkeypatch.setenv("ADE_NAME_HISTORY_FILE", str(mirror))
    monkeypatch.delenv("ADE_COORD_CONFIG", raising=False)
    monkeypatch.setenv("ADE_COORD_ENROLLMENT_MARKER", str(tmp_path / "unconfigured"))
    monkeypatch.delenv("PASEO_HOST", raising=False)
    agents = [
        {"id": AGENT, "workspaceId": "wks_a", "title": "Lead\x1b\u202e tab", "cwd": "/repo\r",
         "nameHistory": ["First tab", {"name": "Second tab"}, {"title": "Third tab"}, {}]},
        {"agentId": AGENT, "serverId": "srv_b", "workspaceId": "wks_a", "name": "Second host"},
        {"id": OTHER, "workspaceId": "wks_b", "name": "Archived tab", "archivedAt": "stamp"},
    ]
    windows = [
        {"id": "wks_a", "title": "Current window", "nameHistory": [{"title": "Old window"}]},
        {"workspaceId": "wks_a", "serverId": "srv_b", "name": "Remote window"},
    ]
    monkeypatch.setattr(finder, "snapshots", lambda *args: ("srv_a", agents, windows))
    return mirror


@pytest.mark.parametrize(("query", "server", "name", "source"), [
    ("LEAD TA", "srv_a", "Lead tab", "current"),
    ("current WINDOW", "srv_a", "Current window", "current"),
    ("FIRST tab", "srv_a", "First tab", "nameHistory"),
    ("Second TAB", "srv_a", "Second tab", "nameHistory"),
    ("third tab", "srv_a", "Third tab", "nameHistory"),
    ("OLD WINDOW", "srv_a", "Old window", "nameHistory"),
    ("Remote window", "srv_b", "Remote window", "current"),
])
def test_current_and_previous_names(inventory, capsys, query, server, name, source):
    assert finder.main([query, "--json", "--server", server]) == 0
    [match] = json.loads(capsys.readouterr().out)
    assert match["agentId"] == AGENT
    assert match["workspaceId"] == "wks_a"
    assert match["serverId"] == server
    assert match["matchedName"] == name and match["matchedIn"] == source
    assert match["archived"] is False
    if server == "srv_a":
        assert match["currentTitle"] == "Lead tab"
        assert match["cwd"] == "/repo"


def test_mirror_is_server_scoped_and_aliases_come_from_registry(inventory, monkeypatch, tmp_path, capsys):
    mirror = inventory
    mirror.write_text("\n".join([
        "unparseable",
        json.dumps({"serverId": "srv_c", "agentId": AGENT, "name": "Original tab"}),
        json.dumps({"serverId": "srv_b", "agentId": AGENT, "name": "Original\u2066 tab"}),
    ]))
    config = tmp_path / "config.json"
    generation = tmp_path / "generation.json"
    generation.write_text(json.dumps({"generation": "g1", "reconciled": True}))
    config.write_text(json.dumps({"generation": "g1", "generation_manifest": str(generation),
                                  "state_dir": str(tmp_path), "aliases": {}}))
    (tmp_path / "enrolled_registry.json").write_text(json.dumps({
        "version": 1, "generation": "g1", "aliases": {AGENT: "project_lead"},
    }))
    marker = tmp_path / "enrollment.json"
    marker.write_text(json.dumps({"config": str(config)}))
    monkeypatch.setenv("ADE_COORD_ENROLLMENT_MARKER", str(marker))
    assert finder.main(["original tab", "--exact", "--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["serverId"] == "srv_b" and row["matchedIn"] == "mirror"
    assert row["matchedName"] == "Original tab"
    assert row["roleId"] == "project_lead" and row["alias"] == f"ade.v1.alias.{AGENT}"


def test_archived_exact_and_empty_results(inventory, capsys):
    assert finder.main(["archived", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == []
    assert finder.main(["archived", "--archived", "--exact"]) == 1
    assert finder.main(["Archived TAB", "--archived", "--exact", "--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["archived"] is True
    with pytest.raises(SystemExit) as error:
        finder.main(["\x1b\u202e"])
    assert error.value.code == 2


def test_mirror_rejects_large_files_symlinks_and_fifos(inventory, tmp_path, monkeypatch):
    inventory.write_bytes(b" " * (finder.MIRROR_LIMIT + 1))
    assert finder.read_mirror() == {}
    link = tmp_path / "link"
    link.symlink_to(inventory)
    monkeypatch.setenv("ADE_NAME_HISTORY_FILE", str(link))
    assert finder.read_mirror() == {}
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    monkeypatch.setenv("ADE_NAME_HISTORY_FILE", str(fifo))
    assert finder.read_mirror() == {}


def test_0181_websocket_snapshots_with_no_history(monkeypatch, tmp_path, capsys):
    class Connection:
        server_info = {"serverId": "srv_old"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def fetch_agents(self, **filters):
            assert filters == {"include_background": True, "include_archived": False}
            return [{"id": AGENT, "title": "Old version", "workspaceId": "wks_old"}]

        def fetch_workspaces(self, **filters):
            assert filters == {"include_background": True}
            return [{"id": "wks_old", "title": "Old window"}]

    class Client:
        def __init__(self, *, url):
            assert url == "http://127.0.0.1:7263"

        def _ws(self):
            return Connection()

    monkeypatch.setattr(finder.paseo, "PaseoClient", Client)
    monkeypatch.delenv("ADE_COORD_CONFIG", raising=False)
    monkeypatch.setenv("ADE_COORD_ENROLLMENT_MARKER", str(tmp_path / "absent"))
    monkeypatch.setenv("ADE_NAME_HISTORY_FILE", str(tmp_path / "absent"))
    assert finder.main(["old window", "--server", "srv_old", "--host", "127.0.0.1:7263", "--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["matchedIn"] == "current" and row["currentTitle"] == "Old version"
    assert row["roleId"] is None and row["alias"] is None


def test_cli_launcher_is_executable_and_usage_exit_is_2():
    result = subprocess.run([str(BIN / "ade-find-tab")], capture_output=True, text=True, check=False)
    assert result.returncode == 2, result.stderr
    assert "query" in result.stderr


def test_explicit_remote_host_reads_build9_inspect_history(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ADE_COORD_CONFIG", raising=False)
    monkeypatch.setenv("ADE_COORD_ENROLLMENT_MARKER", str(tmp_path / "absent"))
    monkeypatch.setenv("ADE_NAME_HISTORY_FILE", str(tmp_path / "absent"))
    entries = {
        ("status",): {"serverId": "srv_remote"},
        ("ls", "-g", "--background"): [{"id": OTHER, "name": "Live remote", "workspaceId": "wks_remote"}],
        ("ls", "-g", "--background", "-a"): [{"id": AGENT, "name": "New name", "workspaceId": "wks_remote"}],
        ("workspace", "ls", "--background"): [{"workspaceId": "wks_remote", "name": "New window"}],
        ("agent", "inspect", "--", OTHER): {"Id": OTHER, "NameHistory": [], "Archived": False},
        ("agent", "inspect", "--", AGENT): {"Id": AGENT, "NameHistory": [{"name": "Old remote title"}],
                                           "Archived": True},
    }
    host = "remote.example:7263"
    seen = []

    def run(argv, **kwargs):
        assert argv[:3] == ["paseo", f"--host={host}", "--json"]
        seen.append(tuple(argv[3:]))
        return subprocess.CompletedProcess(argv, 0, json.dumps(entries[tuple(argv[3:])]), "")

    monkeypatch.setattr(finder.subprocess, "run", run)
    # Without --archived: never pass -a, never inspect archived agents.
    assert finder.main(["live remote", "--host", host, "--server", "srv_remote", "--json"]) == 0
    [live_row] = json.loads(capsys.readouterr().out)
    assert live_row["agentId"] == OTHER and live_row["archived"] is False
    assert ("ls", "-g", "--background") in seen
    assert ("ls", "-g", "--background", "-a") not in seen
    assert ("agent", "inspect", "--", AGENT) not in seen

    # With --archived: pass -a and inspect archived agent history.
    assert finder.main(["old remote", "--host", host, "--server", "srv_remote", "--archived", "--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["matchedIn"] == "nameHistory" and row["archived"] is True


def test_fetch_workspaces_follows_next_cursor_and_rejects_loops():
    class FakeConn(finder.paseo.WsClient):
        def __init__(self, responses):
            self._responses = list(responses)
            self.requests = []

        def rpc(self, req, *, expected_type, timeout=None):
            assert expected_type == "fetch_workspaces_response"
            self.requests.append(req)
            return self._responses.pop(0), None

    conn = FakeConn([
        {"entries": [{"id": "wks_1", "title": "First"}], "pageInfo": {"nextCursor": "cur_2"}},
        {"entries": [{"workspace": {"id": "wks_2", "title": "Second"}}], "pageInfo": {"nextCursor": None}},
    ])
    got = conn.fetch_workspaces(include_background=True)
    assert [w["id"] for w in got] == ["wks_1", "wks_2"]
    assert "page" not in conn.requests[0]
    assert conn.requests[1]["page"] == {"cursor": "cur_2"}

    looping = FakeConn([
        {"entries": [{"id": "wks_1"}], "pageInfo": {"nextCursor": "dup"}},
        {"entries": [{"id": "wks_2"}], "pageInfo": {"nextCursor": "dup"}},
    ])
    with pytest.raises(finder.paseo.DaemonError, match="cursor loop"):
        looping.fetch_workspaces()
