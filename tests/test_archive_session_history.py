"""Archive search remains available without clients and never prunes history."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills/session-finder/session-history.py"
spec = importlib.util.spec_from_file_location("archive_session_history", SCRIPT)
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "history.v2.sqlite"
    db = sqlite3.connect(path)
    db.executescript(history.SCHEMA)
    for agent in ("omp", "opencode", "crush", "zcode"):
        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
                   (agent + ":one", agent, "one", "old", "/project", agent + " title", 1))
        db.execute("INSERT INTO msgs VALUES(?,?,?)",
                   (agent + ":one", "user", "archive needle retained message"))
    db.commit()
    yield path, db
    db.close()


@pytest.mark.parametrize("agent", ["omp", "opencode", "crush"])
def test_cli_search_with_no_tui_executables_is_read_only(database, agent):
    path, db = database
    before = path.read_bytes()
    env = {**os.environ, "SESSION_INDEX_DIR": str(path.parent), "PATH": ""}
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--json",
                             "--agent", agent, "needle"], env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert len(rows) == 1 and rows[0]["agent"] == agent
    assert path.read_bytes() == before


def test_empty_refresh_retains_all_seventeen_client_types(database):
    _, db = database
    for number in range(13):
        name = f"legacy{number}"
        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
                   (name, name, name, "old", "", "", 0))
    db.commit()
    before = db.execute("SELECT * FROM files ORDER BY key").fetchall()
    history.refresh(db, [SimpleNamespace(AGENT="pi", sessions=lambda: iter(()))])
    assert db.execute("SELECT * FROM files ORDER BY key").fetchall() == before
    assert db.execute("SELECT count(DISTINCT agent) FROM files").fetchone()[0] == 17


@pytest.mark.parametrize("empty", [False, True, "attribute"])
def test_failed_or_empty_source_does_not_erase_indexed_text(database, empty):
    _, db = database
    def load():
        if empty == "attribute":
            return [].get("text")
        if not empty:
            raise ValueError("malformed retained source")
        return "", "", []
    entry = dict(key="omp:one", sid="one", fp="changed", mtime=2, load=load)
    stats = history.refresh(db, [SimpleNamespace(AGENT="omp", sessions=lambda: iter([entry]))])
    assert stats["omp"]["skipped"] == 1
    assert history.search(db, ["needle"], ["omp"], 10)
    assert db.execute("SELECT fp FROM files WHERE key='omp:one'").fetchone()[0] == "old"


def test_changed_source_refreshes_only_its_own_successful_record(database):
    _, db = database
    entry = dict(key="omp:one", sid="one", fp="changed", mtime=2,
                 load=lambda: ("/project", "new title", [("user", "updated source content")]))
    history.refresh(db, [SimpleNamespace(AGENT="omp", sessions=lambda: iter([entry]))])
    assert history.search(db, ["updated"], ["omp"], 10)
    assert not history.search(db, ["needle"], ["omp"], 10)
    assert len(history.search(db, ["needle"], [], 10)) == 3


def test_many_matching_messages_cannot_hide_other_sessions(database):
    _, db = database
    db.executemany("INSERT INTO msgs VALUES(?,?,?)",
                   [("omp:one", "user", "needle needle") for _ in range(250)])
    db.commit()
    assert {r["agent"] for r in history.search(db, ["needle"], [], 4)} == {
        "omp", "opencode", "crush", "zcode"}


def test_query_input_is_data_and_literal_search_still_works(database):
    _, db = database
    assert history.search(db, ["archive needle"], ["crush"], 1, literal=True)
    assert history.search(db, ['"; DROP TABLE files; --'], [], 10) == []
    assert db.execute("SELECT count(*) FROM files").fetchone()[0] == 4


def test_missing_database_search_does_not_create_one(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_INDEX_DIR", str(tmp_path / "absent"))
    assert history.main(["needle"]) == 2
    assert not (tmp_path / "absent").exists()


def test_unsupported_refresh_does_not_mutate_existing_database(database, monkeypatch):
    path, _ = database
    monkeypatch.setenv("SESSION_INDEX_DIR", str(path.parent))
    before = path.read_bytes()
    assert history.main(["--update-only", "--agent", "unknown-client"]) == 2
    assert path.read_bytes() == before


def test_jsonl_adapter_refresh_without_client_executable(tmp_path, monkeypatch):
    adapter = history.load_reader("pi")
    source = tmp_path / "retained-pi"
    source.mkdir()
    sid = "11111111-1111-4111-8111-111111111111"
    log = source / ("2026-11-08T00-00-00_" + sid + ".jsonl")
    log.write_text(json.dumps({"type": "session", "id": sid, "cwd": "/archived"}) + "\n" +
                   json.dumps({"type": "message", "message": {"role": "user",
                                    "content": [{"type": "text", "text": "archived pi canary"}]}}) + "\n")
    monkeypatch.setattr(adapter, "ROOT", source)
    for name in adapter.ROOT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "")
    db = sqlite3.connect(":memory:")
    db.executescript(history.SCHEMA)
    stats = history.refresh(db, [adapter])
    assert stats["pi"]["updated"] == 1
    assert history.search(db, ["canary"], ["pi"], 1)[0]["sid"] == sid
    db.close()


def test_crush_refresh_uses_retained_project_path_without_registry(database, tmp_path, monkeypatch):
    _, db = database
    source = tmp_path / "retained-project" / "crush.db"
    source.parent.mkdir()
    with sqlite3.connect(source) as native:
        native.execute("CREATE TABLE sessions(id,title,message_count,updated_at)")
        native.execute("CREATE TABLE messages(session_id,role,parts,created_at)")
        native.execute("INSERT INTO sessions VALUES('saved','retained',1,2)")
        native.execute("INSERT INTO messages VALUES(?,?,?,1)",
                       ("saved", "user", json.dumps([{"type": "text", "data": {"text": "crush source canary"}}])))
    before = source.read_bytes()
    key = f"crush:{source}#saved"
    db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
               (key, "crush", "saved", "old", "/retained-project", "old", 1))
    db.commit()
    reader = history.load_reader("crush")
    monkeypatch.setattr(reader, "DB", tmp_path / "absent-shared.db")
    monkeypatch.setattr(reader, "PROJECTS", ())
    monkeypatch.setenv("PATH", "")
    assert history.refresh(db, [reader])["crush"]["updated"] == 1
    assert history.search(db, ["canary"], ["crush"], 1)[0]["key"] == key
    assert source.read_bytes() == before


@pytest.mark.parametrize("during_iteration", [False, True])
def test_reader_enumeration_failure_preserves_history_and_continues(database, during_iteration):
    _, db = database
    before = db.execute("SELECT * FROM files ORDER BY key").fetchall()
    def eager_failure():
        raise TypeError("invalid source timestamp")
    def late_failure():
        yield dict(key="omp:one", fp="old")
        raise TypeError("invalid source timestamp")
    broken = SimpleNamespace(AGENT="omp", sessions=late_failure if during_iteration else eager_failure)
    valid = SimpleNamespace(AGENT="pi", sessions=lambda: iter([
        dict(key="pi:new", sid="new", fp="new", mtime=3,
             load=lambda: ("/project", "new", [("user", "later reader canary")]))]))
    stats = history.refresh(db, [broken, valid])
    assert stats["omp"]["skipped"] == 1
    assert stats["pi"]["updated"] == 1
    assert history.search(db, ["canary"], ["pi"], 1)
    assert [row for row in db.execute("SELECT * FROM files ORDER BY key")
            if row[0] != "pi:new"] == before


def test_status_reports_historical_global_refresh_separately(database):
    _, db = database
    db.execute("INSERT INTO meta VALUES('updated',123)")
    result = history.status(db)
    assert result["legacy_refresh"] == 123
    assert result["refresh"] == {}


@pytest.mark.parametrize("agent", ["omp", "pi"])
@pytest.mark.parametrize("damage", [b'{"unfinished":\n', b'7\n',
    b'{"type":"message","message":{"role":"user","content":"broken\xfftext"}}\n'])
def test_damaged_jsonl_never_replaces_previous_complete_transcript(tmp_path, monkeypatch, agent, damage):
    reader = history.load_reader(agent)
    root = tmp_path / "sessions"
    bucket = root / "project"
    bucket.mkdir(parents=True)
    monkeypatch.setattr(reader, "ROOT", root)
    if agent == "omp":
        monkeypatch.setattr(reader, "CONFIG", tmp_path / "no-profiles")
    else:
        for name in reader.ROOT_ENV:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "")
    sid = "11111111-1111-4111-8111-111111111111"
    log = bucket / ("2026-11-08T00-00-00Z_" + sid + ".jsonl")
    def line(record):
        return (json.dumps(record) + "\n").encode()
    def message(text):
        return line({"type": "message", "message": {"role": "user", "content": text}})
    header = line({"type": "session", "id": sid, "cwd": "/retained"})
    anchor, canary, tail = (message(t) for t in ("healthy anchor", "previously indexed canary", "healthy tail"))
    log.write_bytes(header + anchor + canary + tail)
    db = sqlite3.connect(":memory:")
    db.executescript(history.SCHEMA)
    assert history.refresh(db, [reader])[agent]["updated"] == 1
    before = db.execute("SELECT key,fp FROM files").fetchall()
    log.write_bytes(header + anchor + damage + tail)
    stats = history.refresh(db, [reader])[agent]
    assert stats["updated"] == 0 and stats["skipped"] == 1
    assert db.execute("SELECT key,fp FROM files").fetchall() == before
    assert history.search(db, ["canary"], [agent], 1)
    assert db.execute("SELECT count(*) FROM msgs").fetchone()[0] == 3
    db.close()


def test_claude_archived_session_refresh_and_read_only_search(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    project = root / "project"
    project.mkdir(parents=True)
    paseo = tmp_path / "agents" / "project"
    paseo.mkdir(parents=True)
    sid = "11111111-1111-4111-8111-111111111111"
    agent_id = "22222222-2222-4222-8222-222222222222"
    log = project / (sid + ".jsonl")
    url = "https://github.com/settings/tokens"
    records = [
        {"type": "user", "cwd": "/project", "message": {"role": "user", "content": "hello"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "x" * 2500 + url},
            {"type": "thinking", "thinking": "hidden canary"},
            {"type": "tool_use", "input": {"secret": "tool canary"}}]}},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    (paseo / "agent.json").write_text(json.dumps({"id": agent_id, "provider": "claude",
        "cwd": "/project", "title": "Archived task", "updatedAt": "2026-11-29",
        "archivedAt": "2026-11-29", "runtimeInfo": {"sessionId": sid}}))
    (paseo / "deep.json").write_text("[" * 5000 + "]" * 5000)
    (project / "33333333-3333-4333-8333-333333333333.jsonl").write_text(
        json.dumps({"type": "user", "message": {"content": "invalid \ud800 text"}}) + "\n")
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(root))
    monkeypatch.setenv("PASEO_AGENTS_DIR", str(paseo.parent))
    reader = history.load_reader("claude")
    db = sqlite3.connect(":memory:")
    db.executescript(history.SCHEMA)
    assert history.refresh(db, [reader])["claude"] == {"seen": 2, "updated": 1, "skipped": 1}
    row = history.search(db, [url], ["claude"], 10, literal=True)[0]
    assert (row["sid"], row["paseo_agent_id"], row["title"], row["log_path"]) == (
        sid, agent_id, "Archived task", str(log))
    assert not history.search(db, ["hidden canary"], ["claude"], 10, literal=True)
    assert not history.search(db, ["tool canary"], ["claude"], 10, literal=True)
    before = db.total_changes
    history.search(db, [url], [], 10, literal=True)
    assert db.total_changes == before
    monkeypatch.setattr(reader, "RECORD_BYTES", 4096)
    with log.open("a") as fh:
        fh.write(json.dumps({"type": "user", "message": {"content": "x" * 4096}}) + "\n")
    assert history.refresh(db, [reader])["claude"]["skipped"] == 2
    assert history.search(db, [url], ["claude"], 10, literal=True)
    before = db.execute("SELECT * FROM session_sources").fetchall()
    with monkeypatch.context() as limit:
        limit.setattr(reader, "METADATA_SCAN_FILES", 1)
        assert history.refresh(db, [reader])["claude"] == {"seen": 0, "updated": 0, "skipped": 1}
    assert db.execute("SELECT * FROM session_sources").fetchall() == before
    (paseo / "agent.json").unlink()
    other_id = "44444444-4444-4444-8444-444444444444"
    other = {"id": other_id, "provider": "claude", "cwd": "/other", "title": "Other agent",
             "updatedAt": "2026-11-28", "runtimeInfo": {"sessionId": sid}}
    (paseo / "other.json").write_text(json.dumps(other))
    log.write_text("".join(json.dumps(r) + "\n" for r in reversed(records)))
    assert history.refresh(db, [reader])["claude"]["updated"] == 1
    row = history.search(db, [url], ["claude"], 10, literal=True)[0]
    assert (row["paseo_agent_id"], row["title"]) == (agent_id, "Archived task")
    (paseo / "other.json").write_text(json.dumps(dict(other, updatedAt="2026-11-30")))
    assert history.refresh(db, [reader])["claude"]["updated"] == 1
    row = history.search(db, [url], ["claude"], 10, literal=True)[0]
    assert (row["paseo_agent_id"], row["title"]) == (other_id, "Other agent")
    db.close()


@pytest.mark.parametrize("source", ["persistence_only", "runtime_only", "malformed_persistence", "both"])
def test_claude_metadata_resolves_retained_paseo_session(tmp_path, source):
    project = tmp_path / "project"
    project.mkdir()
    sid = "11111111-1111-4111-8111-111111111111"
    agent_id = "22222222-2222-4222-8222-222222222222"
    data = {"id": agent_id, "provider": "claude", "archivedAt": "2026-11-29"}
    if source in ("persistence_only", "both"):
        data["persistence"] = {"sessionId": sid}
    elif source == "malformed_persistence":
        data["persistence"] = {"sessionId": "not-a-uuid"}
    if source != "persistence_only":
        runtime_sid = "33333333-3333-4333-8333-333333333333" if source == "both" else sid
        data["runtimeInfo"] = {"sessionId": runtime_sid}
    (project / "agent.json").write_text(json.dumps(data))
    matches = history.load_reader("claude")._agents(tmp_path)
    assert matches == {sid: ("", agent_id, "", "")}


def test_claude_source_swap_does_not_read_replacement(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    project = root / "project"
    project.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    sid = "11111111-1111-4111-8111-111111111111.jsonl"
    for directory, content in ((project, "original text"), (outside, "outside text")):
        (directory / sid).write_text(json.dumps({"type": "user", "message": {"content": content}}))
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(root))
    monkeypatch.setenv("PASEO_AGENTS_DIR", str(tmp_path / "absent"))
    with closing(history.load_reader("claude").sessions()) as entries:
        entry = next(entries)
        project.rename(root / "original")
        project.symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValueError, match="moved during refresh"):
            entry["load"]()


def test_claude_cli_refuses_shared_index_and_escapes_control_text(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SESSION_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("PASEO_AGENTS_DIR", str(tmp_path / "absent"))
    assert history.main(["--agent", "claude", "--update-only"]) == 0
    path = history.database_path()
    assert path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(path) as db:
        key = "claude:/retained/transcript.jsonl"
        db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
                   (key, "claude", "one", "fingerprint", "", "title\nLog: fake", 1))
        db.execute("INSERT INTO msgs VALUES(?,?,?)", (key, "user", "needle \u009b31m"))
    path.chmod(0o644)
    before = path.read_bytes()
    assert history.main(["--agent", "claude", "--update-only"]) == 2
    assert path.read_bytes() == before
    capsys.readouterr()
    assert history.main(["--literal", "needle"]) == 0
    output = capsys.readouterr().out
    assert "title\\nLog: fake" in output and "\u009b" not in output
    assert history.main(["--json", "--literal", "needle"]) == 0
    output = capsys.readouterr().out
    assert "\u009b" not in output and "\u009b" in json.loads(output)[0]["excerpt"]


def test_default_refresh_requires_explicit_opt_in_for_claude(database, monkeypatch):
    path, _ = database
    monkeypatch.setenv("SESSION_INDEX_DIR", str(path.parent))
    seen = []

    def reader(name):
        seen.append(name)
        return SimpleNamespace(AGENT=name, sessions=lambda **_: ())

    monkeypatch.setattr(history, "load_reader", reader)
    path.chmod(0o644)
    assert history.main(["--update-only"]) == 0
    assert seen == ["omp", "opencode", "crush", "pi"]


def test_claude_refresh_keeps_concurrent_stronger_match(database):
    path, db = database
    key = "claude:/retained/transcript.jsonl"

    def refresh(connection, rank, load=None):
        entry = dict(key=key, sid="one", fp=str(rank), mtime=rank,
                     paseo_updated=f"2026-11-{rank:02d}", paseo_id=f"agent-{rank}",
                     load=load or (lambda: (f"/cwd-{rank}", f"title-{rank}",
                                             [("user", "search needle")])))
        reader = SimpleNamespace(AGENT="claude", sessions=lambda: iter([entry]))
        return history.refresh(connection, [reader])["claude"]

    assert refresh(db, 10)["updated"] == 1

    def load_while_other_refresh_commits():
        with closing(sqlite3.connect(path, timeout=1)) as other:
            assert refresh(other, 30)["updated"] == 1
        return "/cwd-20", "title-20", [("user", "search needle")]

    assert refresh(db, 20, load_while_other_refresh_commits)["updated"] == 1
    row = history.search(db, ["needle"], ["claude"], 1)[0]
    assert (row["paseo_agent_id"], row["cwd"], row["title"]) == (
        "agent-30", "/cwd-30", "title-30")


def test_claude_refresh_migrates_existing_source_ranks(database):
    _, db = database
    key = "claude:/retained/transcript.jsonl"
    db.execute("CREATE TABLE session_sources(key TEXT PRIMARY KEY, paseo_id TEXT)")
    db.execute("INSERT INTO session_sources VALUES(?,?)", (key, "retained-agent"))
    db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)",
               (key, "claude", "one", "old", "/retained", "retained title", 1))
    db.execute("INSERT INTO msgs VALUES(?,?,?)", (key, "user", "previous message"))
    db.commit()
    entry = dict(key=key, sid="one", fp="changed", mtime=2,
                 load=lambda: ("/detached", "different title", [("user", "new message")]))
    reader = SimpleNamespace(AGENT="claude", sessions=lambda: iter([entry]))
    assert history.refresh(db, [reader])["claude"]["updated"] == 1
    row = history.search(db, ["new"], ["claude"], 1)[0]
    assert (row["paseo_agent_id"], row["cwd"], row["title"]) == (
        "retained-agent", "/retained", "retained title")


def test_claude_cli_refuses_untrusted_index_ancestor(tmp_path, monkeypatch):
    ancestor = tmp_path / "shared"
    index = ancestor / "index"
    index.mkdir(parents=True, mode=0o700)
    ancestor.chmod(0o777)
    monkeypatch.setenv("SESSION_INDEX_DIR", str(index))
    assert history.main(["--agent", "claude", "--update-only"]) == 2
    assert not history.database_path().exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACL regression")
def test_claude_cli_iterates_deny_only_and_mixed_index_acls(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("PASEO_AGENTS_DIR", str(tmp_path / "absent"))
    cmd = [sys.executable, "-I", "-B", str(SCRIPT), "--agent", "claude", "--update-only"]
    assert subprocess.run(cmd, timeout=5).returncode == 0
    path = history.database_path()
    sidecar = path.with_name(path.name + "-journal")
    try:
        for index, acl in enumerate(("everyone deny execute", "everyone deny delete")):
            subprocess.run(["/bin/chmod", "+a#", str(index), acl, path], check=True)
        assert path.stat().st_mode & 0o777 == 0o600
        assert subprocess.run(cmd, timeout=5).returncode == 0
        sidecar.touch(mode=0o600)
        for index, acl in enumerate(("everyone deny execute", "everyone deny delete",
                                     "everyone allow read")):
            subprocess.run(["/bin/chmod", "+a#", str(index), acl, sidecar], check=True)
        before = path.read_bytes()
        assert subprocess.run(cmd, timeout=5).returncode == 2
        assert path.read_bytes() == before
    finally:
        for file in (path, sidecar):
            if file.exists():
                subprocess.run(["/bin/chmod", "-N", file], check=True)
