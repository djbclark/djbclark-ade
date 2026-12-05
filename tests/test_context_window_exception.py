"""Issue 1301 (2026-12-05): the operator-approved per-session exception to the 300k compaction window.

bin/ade-context-window-exception writes an append-only ledger; compaction_wall (the hook's, and so context-watch's) honours an
active grant for the session id. Every test uses a scratch HOME or a scratch ledger path, never the host's."""
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "claude" / "hooks" / "context_size_nudge.py"
TOOL = ROOT / "bin" / "ade-context-window-exception"
WATCH = ROOT / "bin" / "context-watch"
SESS = "5e5a0000-0000-4000-8000-00000000000a"
OTHER = "5e5b0000-0000-4000-8000-00000000000b"
REASON = "a 40-file migration that cannot be split across sessions"


@pytest.fixture()
def hook(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("nudge_exc", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "EXCEPTIONS_PATH", tmp_path / "exc.jsonl")
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    return mod


def ev(kind, eid="cwx-1", **kw):
    return {"event": kind, "id": eid, "ts": 100.0, **kw}


def grant_events(window=400_000, via="autocompact", expires=2_000_000_000, session=SESS):
    return [ev("request", session=session, window=window), ev("grant", session=session, window=window, applied_via=via,
                                                              expires=expires, ts=101.0)]


def test_active_grant_sets_the_wall_for_that_session_only(hook):
    settings = {"autoCompactWindow": 300_000, "modelSettings": {"claude-opus-5-5": {"autoCompactWindow": "auto"}}}
    assert hook.compaction_wall(settings, "claude-opus-5-5", SESS) == 267_000   # no ledger: the standing 300k
    Path(hook.EXCEPTIONS_PATH).write_text("".join(json.dumps(e) + "\n" for e in grant_events()))
    assert hook.compaction_wall(settings, "claude-opus-5-5", SESS) == 367_000
    assert hook.compaction_wall(settings, "claude-opus-5-5", OTHER) == 267_000
    assert hook.compaction_wall(settings, "claude-opus-5-5", None) == 267_000
    assert hook.compaction_wall(settings, "claude-haiku-5-5", SESS) == 167_000  # still capped by the model's own window


def test_env_window_of_the_session_beats_a_grant(hook, monkeypatch):
    Path(hook.EXCEPTIONS_PATH).write_text("".join(json.dumps(e) + "\n" for e in grant_events()))
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "500000")
    assert hook.compaction_wall({"autoCompactWindow": 300_000}, "claude-opus-5-5", SESS) == 467_000


@pytest.mark.parametrize("events", [
    [],                                                                                   # nothing
    grant_events()[:1],                                                                   # a request alone is not in effect
    grant_events(expires=1.0),                                                            # expired
    grant_events(via="trust-me"),                                                         # not applied to Claude Code for real
    grant_events(window=99_999), grant_events(window=1_000_001), grant_events(window=True),
    grant_events(expires=True), grant_events(expires="soon"),
    grant_events() + [ev("revoke", session=SESS, ts=102.0)],                              # revoked
    [grant_events()[1]],                                                                  # a grant with no request
    [ev("request", session=OTHER, window=400_000), grant_events()[1]],                    # grant names another session than the request
])
def test_inactive_grants_never_count(hook, events):
    assert hook.active_exception(SESS, events, now=1000.0) is None
    assert hook.compaction_wall({"autoCompactWindow": 300_000}, "claude-opus-5-5", SESS) == 267_000 or events == []


def test_regrant_after_revoke_and_newest_grant_wins(hook):
    events = grant_events(window=400_000) + [ev("revoke", session=SESS, ts=102.0),
                                            ev("grant", session=SESS, window=350_000, applied_via="env", expires=2e9, ts=103.0),
                                            ev("request", "cwx-2", session=SESS, window=500_000),
                                            ev("grant", "cwx-2", session=SESS, window=450_000, applied_via="launch-flag", expires=2e9, ts=104.0)]
    assert hook.active_exception(SESS, events, now=1000.0)["id"] == "cwx-2"


def test_junk_lines_in_the_ledger_are_skipped(hook):
    p = Path(hook.EXCEPTIONS_PATH)
    p.write_text("not json\n[1]\n" + json.dumps({"event": "grant"}) + "\n" + "".join(json.dumps(e) + "\n" for e in grant_events()))
    assert hook.active_exception(SESS)["window"] == 400_000
    assert hook.read_exception_ledger(p.parent / "missing.jsonl") == []


def cli(home, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PASEO"))}
    env["HOME"] = str(home)
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env, timeout=60)


def ledger(home):
    p = Path(home) / ".claude" / "state" / "context-window-exceptions.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def request(home, window="400000", reason=REASON, session=SESS):
    r = cli(home, "request", "--session", session, "--window", window, "--reason", reason)
    return r, (json.loads(r.stdout)["id"] if r.returncode == 0 else None)


def test_cli_request_grant_list_revoke_round_trip(tmp_path):
    r, eid = request(tmp_path)
    assert r.returncode == 0 and "Not in effect" in r.stderr
    assert [e["event"] for e in ledger(tmp_path)] == ["request"] and ledger(tmp_path)[0]["reason"] == REASON
    assert oct((tmp_path / ".claude" / "state" / "context-window-exceptions.jsonl").stat().st_mode & 0o777) == "0o600"
    assert "requested" in cli(tmp_path, "list").stdout

    g = cli(tmp_path, "grant", eid, "--operator-said", "yes, 400k for this one", "--applied-via", "autocompact")
    assert g.returncode == 0, g.stderr
    out = json.loads(g.stdout)
    assert out["status"] == "active" and out["wall"] == 367_000 and out["expires"] > time.time() + 47 * 3600
    grant = ledger(tmp_path)[-1]
    assert grant["operator_said"] == "yes, 400k for this one" and grant["reason"] == REASON and grant["applied_via"] == "autocompact"
    rows = json.loads(cli(tmp_path, "list", "--json").stdout)
    assert rows[0]["status"] == "active" and rows[0]["session"] == SESS

    assert json.loads(cli(tmp_path, "revoke", eid, "--why", "task done").stdout)["status"] == "revoked"
    assert json.loads(cli(tmp_path, "list", "--json").stdout)[0]["status"] == "revoked"
    assert cli(tmp_path, "grant", eid, "--operator-said", "ok", "--applied-via", "env").returncode == 1  # settled: new request needed


def test_cli_refusals_write_nothing(tmp_path):
    for window in ("99999", "1000001"):
        assert request(tmp_path, window)[0].returncode == 2
    assert request(tmp_path, reason="because")[0].returncode == 2                     # no real reason
    assert request(tmp_path, session="../etc/passwd")[0].returncode == 2
    assert ledger(tmp_path) == []
    assert cli(tmp_path, "grant", "cwx-nope", "--operator-said", "yes", "--applied-via", "env").returncode == 1
    _, eid = request(tmp_path, "400000")
    n = len(ledger(tmp_path))
    assert cli(tmp_path, "grant", eid, "--operator-said", "", "--applied-via", "env").returncode == 2
    assert cli(tmp_path, "grant", eid, "--operator-said", "yes", "--applied-via", "env", "--window", "500000").returncode == 1  # never above the request
    assert cli(tmp_path, "grant", eid, "--operator-said", "yes", "--applied-via", "env", "--ttl-hours", "500").returncode == 2
    assert cli(tmp_path, "grant", eid, "--operator-said", "yes", "--applied-via", "vibes").returncode == 2
    assert len(ledger(tmp_path)) == n


def test_cli_grant_can_lower_the_window_and_control_chars_are_stripped(tmp_path):
    _, eid = request(tmp_path, reason="line one\x1b[31m\nline two is the rest of the reason")
    assert "\x1b" not in ledger(tmp_path)[0]["reason"] and "\n" not in ledger(tmp_path)[0]["reason"]
    g = cli(tmp_path, "grant", eid, "--operator-said", "ok, but 350k", "--applied-via", "launch-flag", "--window", "350000", "--ttl-hours", "2")
    assert json.loads(g.stdout)["wall"] == 317_000


def test_context_watch_ceiling_honours_a_grant_and_marks_the_row(tmp_path):
    home = tmp_path
    (home / ".claude" / "projects" / "-x").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"autoCompactWindow": 300000}))
    (home / ".claude" / "projects" / "-x" / f"{SESS}.jsonl").write_text(json.dumps({
        "type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": {
            "input_tokens": 1000, "cache_read_input_tokens": 50000, "cache_creation_input_tokens": 0, "output_tokens": 9}}}) + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PASEO", "CONTEXT_WATCH"))}
    env.update(HOME=str(home), PASEO_HOME=str(home / ".paseo"), CONTEXT_WATCH_PASEO="/nonexistent/paseo")

    def watch():
        r = subprocess.run([sys.executable, str(WATCH), "--source", "recent", "--json"], capture_output=True, text=True, env=env, timeout=60)
        return json.loads(r.stdout)[0]

    row = watch()
    assert row["ceiling"] == 267_000 and row["window_exception"] is None
    _, eid = request(home)
    assert watch()["ceiling"] == 267_000                                              # requested only: not honoured
    cli(home, "grant", eid, "--operator-said", "yes", "--applied-via", "autocompact")
    row = watch()
    assert row["ceiling"] == 367_000 and row["window_exception"] == eid
    r = subprocess.run([sys.executable, str(WATCH), "--source", "recent"], capture_output=True, text=True, env=env, timeout=60)
    assert r.stdout.rstrip().endswith("· exception")


def test_hard_nudge_carries_the_request_line_until_a_grant_exists(tmp_path):
    spec = importlib.util.spec_from_file_location("nudge_note", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    note = mod._exception_note(SESS, 267_000)
    assert f"--session {SESS}" in note and "never grant it yourself" in note and "300,000" in note
