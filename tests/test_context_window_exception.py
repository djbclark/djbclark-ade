"""Issue 1301 (2026-12-05): the operator-approved per-session exception to the 300k compaction window.

bin/ade-context-window-exception writes an append-only ledger; compaction_wall (the hook's, and so context-watch's) honours an
active grant for the session id, but only where the window cannot be observed from settings or env (adversary review of 34721ca9).
Every test uses a scratch HOME or a scratch ledger path, never the host's."""
import importlib.util
import json
import os
import stat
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
T0 = time.time()
SETTINGS = {"autoCompactWindow": 300_000, "modelSettings": {"claude-opus-5-5": {"autoCompactWindow": 300_000}}}


@pytest.fixture()
def hook(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("nudge_exc", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "EXCEPTIONS_PATH", tmp_path / "exc.jsonl")
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    return mod


def ev(kind, eid="cwx-1", **kw):
    return {"event": kind, "id": eid, "ts": T0 - 10, **kw}


def grant_events(window=400_000, via="launch-flag", expires=T0 + 3600, session=SESS):
    return [ev("request", session=session, window=window),
            ev("grant", session=session, window=window, applied_via=via, expires=expires, ts=T0 - 9)]


def write_ledger(hook, events):
    Path(hook.EXCEPTIONS_PATH).write_text("".join(json.dumps(e) + "\n" for e in events))


def test_launch_flag_grant_beats_the_saved_per_model_window_for_that_session_only(hook):
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS) == 267_000   # no ledger: the standing 300k
    write_ledger(hook, grant_events())
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS) == 367_000   # --autocompact beats modelSettings
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", OTHER) == 267_000
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", None) == 267_000
    assert hook.compaction_wall(SETTINGS, "claude-haiku-5-5", SESS) == 167_000  # still capped by the model's own window


def test_autocompact_grant_is_a_record_only_and_never_overrides_the_saved_window(hook):
    """M2: after `/autocompact 300k` an old 900k autocompact grant must not leave the nudges at 867k."""
    write_ledger(hook, grant_events(window=900_000, via="autocompact"))
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS) == 267_000
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS, session_env_visible=False) == 267_000
    assert hook.active_exception(SESS, read := hook.read_exception_ledger(), T0) is None and read
    assert hook.active_exception(SESS, read, T0, include_record_only=True)["window"] == 900_000


def test_env_grant_is_for_context_watch_only_because_the_hook_reads_its_own_env(hook):
    write_ledger(hook, grant_events(via="env"))
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS) == 267_000
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS, session_env_visible=False) == 367_000


def test_env_window_of_the_session_beats_a_grant(hook, monkeypatch):
    write_ledger(hook, grant_events())
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "500000")
    assert hook.compaction_wall({"autoCompactWindow": 300_000}, "claude-opus-5-5", SESS) == 467_000


@pytest.mark.parametrize("events", [
    [],                                                                                   # nothing
    grant_events()[:1],                                                                   # a request alone is not in effect
    grant_events(expires=T0 - 5),                                                         # expired
    grant_events(via="trust-me"),                                                         # not a way Claude Code gets a window
    grant_events(via="autocompact"), grant_events(via="env"),                             # record-only / not hook-visible
    grant_events(window=99_999), grant_events(window=1_000_001), grant_events(window=True), grant_events(window=400_000.5),
    grant_events(expires=True), grant_events(expires="soon"), grant_events(expires=None),
    grant_events(expires=float("inf")), grant_events(expires=float("nan")),              # L1: never expires
    grant_events(expires=T0 + 169 * 3600),                                                # past the 168 h cap
    grant_events(expires=T0 - 9),                                                         # expires at its own ts
    grant_events() + [ev("revoke", session=SESS, ts=T0 - 8)],                             # revoked
    [grant_events()[1]],                                                                  # a grant with no request
    [ev("request", session=OTHER, window=400_000), grant_events()[1]],                    # grant names another session
])
def test_inactive_grants_never_count(hook, events):
    assert hook.active_exception(SESS, events, now=T0) is None


def test_regrant_after_revoke_and_newest_grant_wins(hook):
    events = grant_events(window=400_000) + [ev("revoke", session=SESS, ts=T0 - 8),
                                            ev("grant", session=SESS, window=350_000, applied_via="launch-flag", expires=T0 + 3600, ts=T0 - 7),
                                            ev("request", "cwx-2", session=SESS, window=500_000),
                                            ev("grant", "cwx-2", session=SESS, window=450_000, applied_via="launch-flag", expires=T0 + 3600, ts=T0 - 6)]
    assert hook.active_exception(SESS, events, now=T0)["id"] == "cwx-2"


def test_a_poisoned_ledger_fails_safe_never_raises(hook):
    """M1: a deeply nested line or a string ts must not stop the hard-tier nudge or crash context-watch."""
    p = Path(hook.EXCEPTIONS_PATH)
    mixed = [grant_events()[0], dict(grant_events()[1], ts="late"), dict(grant_events()[1], ts=T0 - 8, window=350_000)]
    p.write_text("[" * 200_000 + "\nnot json\n[1]\n" + json.dumps({"event": "grant"}) + "\n"
                 + "".join(json.dumps(e) + "\n" for e in mixed))
    assert hook.read_exception_ledger() != [] and all(isinstance(e["ts"], float) for e in hook.read_exception_ledger())
    assert hook.active_exception(SESS)["window"] == 350_000
    # a mixed-type ts that reaches the matcher directly is swallowed (never raised), as the hard-tier call needs
    assert hook.active_exception(SESS, [grant_events()[0], dict(grant_events()[1], ts="x"), grant_events()[1]], now=T0) in (None, grant_events()[1])
    assert hook.compaction_wall(SETTINGS, "claude-opus-5-5", SESS) == 317_000
    note = hook._exception_note(SESS, 267_000)
    assert "never grant it yourself" in note


def test_non_regular_or_symlinked_ledger_is_ignored_and_reading_is_capped(hook, tmp_path):
    fifo = tmp_path / "fifo.jsonl"
    os.mkfifo(fifo)
    assert hook.read_exception_ledger(fifo) == []                                       # a FIFO would block a read
    real = tmp_path / "real.jsonl"
    real.write_text("".join(json.dumps(e) + "\n" for e in grant_events()))
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)
    assert hook.read_exception_ledger(link) == [] and len(hook.read_exception_ledger(real)) == 2
    big = tmp_path / "big.jsonl"
    filler = json.dumps(ev("revoke", "cwx-filler", session=OTHER, pad="x" * 2000)) + "\n"
    big.write_text(filler * 700 + "".join(json.dumps(e) + "\n" for e in grant_events()))  # ~1.4 MB: the newest events sit in the tail
    got = hook.read_exception_ledger(big)
    assert len(got) < 700 and got[-1]["event"] == "grant" and got[-1]["id"] == "cwx-1"
    assert hook.read_exception_ledger(tmp_path / "missing.jsonl") == []


def cli(home, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PASEO"))}
    env["HOME"] = str(home)
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env, timeout=60)


def ledger_path(home):
    return Path(home) / ".claude" / "state" / "context-window-exceptions.jsonl"


def ledger(home):
    p = ledger_path(home)
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def request(home, window="400000", reason=REASON, session=SESS):
    r = cli(home, "request", "--session", session, "--window", window, "--reason", reason)
    return r, (json.loads(r.stdout)["id"] if r.returncode == 0 else None)


def test_cli_request_grant_list_revoke_round_trip_and_modes(tmp_path):
    r, eid = request(tmp_path)
    assert r.returncode == 0 and "Not in effect" in r.stderr
    assert [e["event"] for e in ledger(tmp_path)] == ["request"] and ledger(tmp_path)[0]["reason"] == REASON
    assert stat.S_IMODE(ledger_path(tmp_path).stat().st_mode) == 0o600
    assert stat.S_IMODE(ledger_path(tmp_path).parent.stat().st_mode) == 0o700           # created by the tool: 0700 (L4)
    assert "requested" in cli(tmp_path, "list").stdout

    g = cli(tmp_path, "grant", eid, "--operator-said", "yes, 400k for this one", "--applied-via", "launch-flag")
    assert g.returncode == 0, g.stderr
    out = json.loads(g.stdout)
    assert out["status"] == "active" and out["wall"] == 367_000 and out["expires"] > time.time() + 47 * 3600
    grant = ledger(tmp_path)[-1]
    assert grant["operator_said"] == "yes, 400k for this one" and grant["reason"] == REASON and grant["applied_via"] == "launch-flag"
    rows = json.loads(cli(tmp_path, "list", "--json").stdout)
    assert rows[0]["status"] == "active" and rows[0]["session"] == SESS

    assert json.loads(cli(tmp_path, "revoke", eid, "--why", "task done").stdout)["status"] == "revoked"
    assert json.loads(cli(tmp_path, "list", "--json").stdout)[0]["status"] == "revoked"
    assert cli(tmp_path, "grant", eid, "--operator-said", "ok", "--applied-via", "env").returncode == 1  # settled: new request needed


def test_cli_forces_an_existing_ledger_to_0600(tmp_path):
    p = ledger_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text("")
    p.chmod(0o644)
    assert request(tmp_path)[0].returncode == 0
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_cli_autocompact_grant_lists_as_active_record_only(tmp_path):
    _, eid = request(tmp_path)
    assert cli(tmp_path, "grant", eid, "--operator-said", "yes", "--applied-via", "autocompact").returncode == 0
    row = json.loads(cli(tmp_path, "list", "--json").stdout)[0]
    assert row["status"] == "active" and row["record_only"] is True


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


def test_cli_grant_can_lower_the_window_and_every_control_character_is_stripped(tmp_path):
    nasty = "line one\x1b[31m\nline two \x9b31m RED \u061c\u2060\ufeff\u202e is the rest of the reason"
    _, eid = request(tmp_path, reason=nasty)
    reason = ledger(tmp_path)[0]["reason"]
    assert not any(c in reason for c in "\x1b\n\x9b\u061c\u2060\ufeff\u202e") and "line two" in reason
    g = cli(tmp_path, "grant", eid, "--operator-said", "ok, but 350k\x9b", "--applied-via", "launch-flag", "--window", "350000", "--ttl-hours", "2")
    assert json.loads(g.stdout)["wall"] == 317_000 and "\x9b" not in ledger(tmp_path)[-1]["operator_said"]
    # a hand-written ledger line is sanitised again when listed (L3)
    with ledger_path(tmp_path).open("a") as f:
        f.write(json.dumps({"event": "request", "id": "cwx-evil\x9b", "ts": T0, "session": "S\x1b[2J", "window": 150000, "reason": "r\x9b31m"}) + "\n")
    listed = cli(tmp_path, "list").stdout
    assert "\x9b" not in listed and "\x1b" not in listed and "cwx-evil" in listed


def test_context_watch_ceiling_honours_launch_flag_and_env_grants_and_marks_the_row(tmp_path):
    home = tmp_path
    (home / ".claude" / "projects" / "-x").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"autoCompactWindow": 300000}))
    (home / ".claude" / "projects" / "-x" / f"{SESS}.jsonl").write_text(json.dumps({
        "type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": {
            "input_tokens": 1000, "cache_read_input_tokens": 50000, "cache_creation_input_tokens": 0, "output_tokens": 9}}}) + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PASEO", "CONTEXT_WATCH"))}
    env.update(HOME=str(home), PASEO_HOME=str(home / ".paseo"), CONTEXT_WATCH_PASEO="/nonexistent/paseo")

    def watch(*extra):
        r = subprocess.run([sys.executable, str(WATCH), "--source", "recent", *extra], capture_output=True, text=True, env=env, timeout=60)
        return r

    row = json.loads(watch("--json").stdout)[0]
    assert row["ceiling"] == 267_000 and row["window_exception"] is None
    _, eid = request(home)
    assert json.loads(watch("--json").stdout)[0]["ceiling"] == 267_000               # requested only: not honoured
    cli(home, "grant", eid, "--operator-said", "yes", "--applied-via", "autocompact")
    assert json.loads(watch("--json").stdout)[0]["ceiling"] == 267_000               # record only: the saved setting is the truth
    cli(home, "revoke", eid)
    _, eid2 = request(home)
    cli(home, "grant", eid2, "--operator-said", "yes", "--applied-via", "env")
    row = json.loads(watch("--json").stdout)[0]
    assert row["ceiling"] == 367_000 and row["window_exception"] == eid2             # context-watch cannot see the session's env
    assert watch().stdout.rstrip().endswith("· exception")
    cli(home, "revoke", eid2)
    _, eid3 = request(home)
    cli(home, "grant", eid3, "--operator-said", "yes", "--applied-via", "launch-flag")
    assert json.loads(watch("--json").stdout)[0]["ceiling"] == 367_000


def test_a_poisoned_ledger_does_not_crash_context_watch(tmp_path):
    home = tmp_path
    (home / ".claude" / "projects" / "-x").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"autoCompactWindow": 300000}))
    (home / ".claude" / "projects" / "-x" / f"{SESS}.jsonl").write_text(json.dumps({
        "type": "assistant", "message": {"model": "claude-sonnet-5-5", "usage": {"input_tokens": 1000, "output_tokens": 9}}}) + "\n")
    ledger_path(home).parent.mkdir(parents=True)
    ledger_path(home).write_text("[" * 200_000 + "\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PASEO", "CONTEXT_WATCH"))}
    env.update(HOME=str(home), PASEO_HOME=str(home / ".paseo"), CONTEXT_WATCH_PASEO="/nonexistent/paseo")
    r = subprocess.run([sys.executable, str(WATCH), "--source", "recent", "--json"], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0 and json.loads(r.stdout)[0]["ceiling"] == 267_000


def test_hard_nudge_note_names_the_session_and_the_policy():
    spec = importlib.util.spec_from_file_location("nudge_note", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    note = mod._exception_note(SESS, 267_000)
    assert f"--session {SESS}" in note and "never grant it yourself" in note and "300,000" in note
