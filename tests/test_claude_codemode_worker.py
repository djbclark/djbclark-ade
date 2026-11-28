"""bin/claude-codemode-worker against a fake `claude` (and a fake `paseo terminal`), injected with --claude-bin/--paseo-bin."""
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "bin" / "claude-codemode-worker"
FAKES = ROOT / "tests" / "fakes" / "codemode"


def _load():
    loader = importlib.machinery.SourceFileLoader("claude_codemode_worker", str(TOOL))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


W = _load()


class Rig:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.state, self.home, self.cwd, out = (tmp_path / n for n in ("state", "home", "repo", "out"))
        for d in (self.state, self.home, self.cwd, out):
            d.mkdir()
        self.brief = tmp_path / "brief.md"
        self.brief.write_text("SECRET-BRIEF-BODY: create a file\n")
        self.report = out / "report.md"
        self.result_file = Path(f"{self.report}.worker.json")
        self.env = {
            "PATH": os.environ["PATH"],  # never reordered: the fakes are injected by path (docs/code-review.md rule 2)
            "HOME": str(self.home),
            "TMPDIR": str(tmp_path),
            "FAKE_CODEMODE_DIR": str(self.state),
            "ADE_CODEMODE_STABLE_S": "0.5",
            "ADE_CODEMODE_POLL_S": "0.1",
            "ADE_CODEMODE_GRACE_S": "3",
            "ADE_CODEMODE_PROMPT_WAIT_S": "2",
            "ADE_CODEMODE_LAUNCH_WAIT_S": "15",
            # the parent session's identity, which must not reach the child
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "Paseo",
            "CLAUDE_CODE_SESSION_ID": "parent",
            "PASEO_AGENT_ID": "parent-agent",
            "PASEO_AGENT_CWD": "/parent",
            "PASEO_WORKSPACE_ID": "wks_parent",
            "KEEP_ME": "yes",
        }

    def argv(self, *extra, mode="pty", timeout="40"):
        # Both fakes are always passed, so no test can reach the real claude or Paseo; a later flag in `extra` wins.
        return [sys.executable, str(TOOL), "run", "--cwd", str(self.cwd), "--brief", str(self.brief),
                "--report", str(self.report), "--mode", mode, "--timeout", timeout, "--json",
                "--claude-bin", str(FAKES / "claude"), "--paseo-bin", str(FAKES / "paseo"), *extra]

    def run(self, *extra, mode="pty", timeout="40", **env):
        proc = subprocess.run(self.argv(*extra, mode=mode, timeout=timeout), env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=90)
        result = json.loads(proc.stdout) if proc.stdout.strip() else None
        return proc, result

    def claude(self):
        return json.loads((self.state / "claude.json").read_text())

    def typed(self):
        return (self.state / "typed.bin").read_bytes()

    def paseo_calls(self):
        return [json.loads(ln) for ln in (self.state / "paseo-calls.jsonl").read_text().splitlines()]


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    # A failing test must not leave a fake behind.
    if (r.state / "claude.json").exists():
        try:
            os.kill(r.claude()["pid"], signal.SIGKILL)
        except (OSError, ValueError):
            pass


def assert_gone(pid):
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail(f"process {pid} is still alive")


def assert_clean_env(env, code_mode):
    leaked = sorted(k for k in env if k.startswith(("CLAUDE", "PASEO_AGENT_")) or k == "PASEO_WORKSPACE_ID")
    assert leaked == ["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"]
    assert env["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] == code_mode


# --- end to end, pty ---------------------------------------------------------


def test_pty_done_end_to_end(rig):
    proc, result = rig.run(FAKE_QUERIES="1")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert result["status"] == "done"
    assert result == json.loads(rig.result_file.read_text())
    assert result["code_mode_active"] is True
    assert result["terminal_id"] is None
    assert result["transcript"].endswith(f"{result['session_id']}.jsonl")
    assert 0 < result["wall_seconds"] < 40
    assert "screen_tail" not in result and "cleanup_error" not in result
    claude = rig.claude()
    assert claude["argv"][:5] == ["--model", "claude-sonnet-5-5", "--session-id", result["session_id"],
                                  "--dangerously-skip-permissions"]
    prompt = claude["argv"][5]
    assert str(rig.brief) in prompt and str(rig.report) in prompt
    assert "SECRET-BRIEF-BODY" not in prompt
    assert claude["cwd"] == os.path.realpath(rig.cwd)
    assert_clean_env(claude["env"], "1")
    assert claude["env"]["KEEP_ME"] == "yes"
    typed = rig.typed()
    assert b"SECRET" not in typed
    assert b"\x1b[1;1R" in typed and b"\x1b[?62;22c" in typed
    assert typed.index(b"\x1b[B") < typed.index(b"\r") < typed.index(b"/exit\r")
    assert_gone(claude["pid"])


def test_pty_code_mode_off_and_bypass_dialog(rig):
    proc, result = rig.run("--code-mode", "off", "--model", "claude-haiku-5-5", FAKE_DIALOGS="trust,bypass")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert result["code_mode_active"] is False
    assert rig.claude()["argv"][1] == "claude-haiku-5-5"
    assert_clean_env(rig.claude()["env"], "0")
    assert rig.typed().count(b"\x1b[B") == 2


def test_pty_blocked(rig):
    proc, result = rig.run(FAKE_CLAUDE="blocked")
    assert (proc.returncode, result["status"]) == (3, "blocked")


@pytest.mark.parametrize("scenario", ["noend", "noreport", "hang"])
def test_pty_timeout(rig, scenario):
    rig.report.write_text("STATUS: working\n")
    proc, result = rig.run(FAKE_CLAUDE=scenario, timeout="4")
    assert (proc.returncode, result["status"]) == (124, "timeout")
    assert result["wall_seconds"] < 20
    assert rig.result_file.exists()
    assert_gone(rig.claude()["pid"])


def test_pty_early_exit_replaces_stale_result(rig):
    rig.result_file.write_text('{"status": "done"}')
    proc, result = rig.run(FAKE_CLAUDE="exit")
    assert (proc.returncode, result["status"]) == (4, "exited")
    assert json.loads(rig.result_file.read_text())["status"] == "exited"


@pytest.mark.parametrize("scenario", ["stubborn", "flood"])
def test_pty_shutdown_is_bounded(rig, scenario):
    proc, result = rig.run(FAKE_CLAUDE=scenario, ADE_CODEMODE_GRACE_S="1")
    assert (proc.returncode, result["status"]) == (0, "done"), proc.stderr
    assert "cleanup_error" not in result
    assert_gone(rig.claude()["pid"])


def test_dialog_text_after_start_gets_no_keys(rig):
    # no startup dialog, so the quoted one is not skipped merely because it was already handled
    proc, result = rig.run(FAKE_CLAUDE="quote", FAKE_DIALOGS="")
    assert result["status"] == "done", proc.stderr
    assert (rig.state / "typed-after-quote.bin").read_bytes() == b""


def test_signal_kills_child_and_writes_result(rig):
    proc = subprocess.Popen(rig.argv(), env=dict(rig.env, FAKE_CLAUDE="hang"), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        end = time.time() + 20
        while not list(rig.home.glob(".claude/projects/*/*.jsonl")):
            assert time.time() < end and proc.poll() is None
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
    finally:
        proc.kill()
    assert proc.returncode == 1
    assert "interrupted" in json.loads(out)["error"]
    assert json.loads(rig.result_file.read_text())["status"] == "error"
    assert_gone(rig.claude()["pid"])


@pytest.mark.parametrize("text", ["old\nDONE\n", "BLOCKED: old\n"])
def test_finished_report_is_refused_before_launch(rig, text):
    rig.report.write_text(text)
    rig.result_file.write_text("previous")
    proc, result = rig.run()
    assert proc.returncode == 2 and result is None
    assert rig.result_file.read_text() == "previous"
    assert not (rig.state / "claude.json").exists()


@pytest.mark.parametrize("timeout", ["0", "-1", "inf", "nan"])
def test_unbounded_or_empty_timeout_is_refused(rig, timeout):
    proc = subprocess.run(rig.argv(f"--timeout={timeout}"), env=rig.env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 2


def test_missing_claude_is_an_error_with_a_result(rig):
    proc, result = rig.run("--claude-bin", str(rig.tmp / "no-such-claude"))
    assert (proc.returncode, result["status"]) == (1, "error")
    assert "claude not found" in result["error"]
    assert rig.result_file.exists()


# --- end to end, paseo -------------------------------------------------------


def test_paseo_done_end_to_end(rig):
    proc, result = rig.run("--name", "my worker", mode="paseo")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert (result["status"], result["terminal_id"], result["code_mode_active"]) == ("done", "term-fake-0001", True)
    assert "cleanup_error" not in result
    claude = rig.claude()
    assert_clean_env(claude["env"], "1")  # the fake "daemon" added its own CLAUDE_* and PASEO_* variables
    assert claude["env"]["DAEMON_MARKER"] == "kept"
    assert claude["cwd"] == os.path.realpath(rig.cwd)
    calls = rig.paseo_calls()
    assert calls[0] == ["terminal", "create", "--cwd", str(rig.cwd), "--name", "my worker", "--json"]
    assert calls[-1] == ["terminal", "kill", "term-fake-0001", "--json"]
    sent = [c[c.index("--") + 1] for c in calls if c[1] == "send-keys"]
    assert sent[0].strip("'").endswith("/launch") and sent[1] == "Enter"
    assert sent[2:] == ["\x1b[B", "Enter", "/exit", "Enter"]
    assert not Path(sent[0].strip("'")).parent.exists()  # the launcher directory is removed
    assert_gone(claude["pid"])


def test_paseo_timeout_kills_the_terminal(rig):
    proc, result = rig.run(mode="paseo", timeout="5", FAKE_CLAUDE="hang")
    assert (proc.returncode, result["status"]) == (124, "timeout")
    assert rig.paseo_calls()[-1][1] == "kill"
    assert_gone(rig.claude()["pid"])


def test_paseo_early_exit_types_nothing_into_the_shell(rig):
    proc, result = rig.run(mode="paseo", FAKE_CLAUDE="exit")
    assert (proc.returncode, result["status"]) == (4, "exited")
    assert not any("/exit" in c for c in rig.paseo_calls())
    assert rig.paseo_calls()[-1][1] == "kill"


def test_paseo_create_failure(rig):
    proc, result = rig.run(mode="paseo", FAKE_PASEO_FAIL="create")
    assert (proc.returncode, result["status"], result["terminal_id"]) == (1, "error", None)
    assert "create refused" in result["error"]
    assert [c[1] for c in rig.paseo_calls()] == ["create"]


def test_paseo_kill_failure_is_reported(rig):
    proc, result = rig.run(mode="paseo", FAKE_PASEO_FAIL="kill")
    assert result["status"] == "done"
    assert "term-fake-0001 may still exist" in result["cleanup_error"]


@pytest.mark.parametrize("mode", ["pty", "paseo"])
def test_child_gets_default_sigpipe(rig, mode):
    fake = rig.tmp / "claude-sh"
    fake.write_text('#!/bin/bash\nyes 2>/dev/null | head -n 1 >/dev/null\n'
                    'echo "${PIPESTATUS[0]}" > "$FAKE_CODEMODE_DIR/yes-status"\n')
    fake.chmod(0o755)
    proc, result = rig.run("--claude-bin", str(fake), mode=mode)
    assert result["status"] == "exited", proc.stderr
    assert (rig.state / "yes-status").read_text().strip() == "141"  # killed by SIGPIPE, as from a shell


# --- units -------------------------------------------------------------------


def test_paseo_command_lines():
    assert W.paseo_text_argv("paseo", "t1", "-x") == [
        "paseo", "terminal", "send-keys", "t1", "--literal", "--json", "--", "-x"]
    assert W.paseo_enter_argv("paseo", "t1") == ["paseo", "terminal", "send-keys", "t1", "--json", "--", "Enter"]
    assert W.paseo_capture_argv("paseo", "t1") == ["paseo", "terminal", "capture", "t1", "--json"]
    assert W.paseo_kill_argv("paseo", "t1") == ["paseo", "terminal", "kill", "t1", "--json"]


def test_clean_env_never_sets_entrypoint():
    env = W.clean_env({"CLAUDE_X": "1", "CLAUDECODE": "1", "PASEO_AGENT_ID": "a", "PASEO_WORKSPACE_ID": "w",
                       "PASEO_HOST": "h", "CLAUDE_CODE_ENTRYPOINT": "sdk-ts"}, True)
    assert env == {"PASEO_HOST": "h", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}


@pytest.mark.parametrize("text,verdict", [
    ("x\nDONE", "done"),
    ("x\n  DONE  \n\n\n", "done"),
    ("BLOCKED: q\nDONE\n", "blocked"),
    ("x\nBLOCKED: q\n", None),
    ("DONE\nmore\n", None),
    ("x\nDONE.\n", None),
    ("STATUS: working\n", None),
    ("", None),
])
def test_report_verdict(text, verdict):
    assert W.report_verdict(text) == verdict


def _jsonl(path, *records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + '{"half')
    return str(path)


END = {"type": "assistant", "uuid": "a", "message": {"stop_reason": "end_turn", "content": []}}
TOOL_USE = {"type": "assistant", "uuid": "t", "message": {"stop_reason": "tool_use", "content": []}}
USER = {"type": "user", "uuid": "u", "message": {"content": "hi"}}


def test_ended_turn(tmp_path):
    f = tmp_path / "t.jsonl"
    assert W.ended_turn(_jsonl(f, USER, END, {"type": "system"})) == "a"
    assert W.ended_turn(_jsonl(f, END, {**TOOL_USE, "isSidechain": True})) == "a"
    assert W.ended_turn(_jsonl(f, END, USER)) is None
    assert W.ended_turn(_jsonl(f, USER, TOOL_USE)) is None
    assert W.ended_turn(_jsonl(f, {"type": "system"})) is None
    assert W.ended_turn(str(tmp_path / "missing")) is None


def test_code_mode_active(tmp_path):
    f = tmp_path / "t.jsonl"
    repl = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "REPL"}]}}
    assert W.code_mode_active(_jsonl(f, {"type": "repl-mode", "replMode": True}))
    assert W.code_mode_active(_jsonl(f, repl))
    assert not W.code_mode_active(_jsonl(f, USER, END, {"type": "repl-mode", "replMode": False}))
    assert not W.code_mode_active(None)


def test_done_rule_needs_stability_and_a_new_report(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / ".claude" / "projects" / "p"
    project.mkdir(parents=True)
    transcript = project / "sid.jsonl"
    report = tmp_path / "r.md"
    report.write_text("old\nDONE\n")
    rule = W.DoneRule(str(report), "sid", W.file_digest(report), 8.0)
    _jsonl(transcript, USER, END)
    assert rule.poll(0) is None and rule.poll(100) is None  # the report is unchanged since launch
    report.write_text("new\nDONE\n")
    assert rule.poll(200) is None
    assert rule.poll(207.9) is None
    assert rule.poll(208) == "done"
    _jsonl(transcript, USER, END, USER)  # the session went on (a stop hook): not done
    assert rule.poll(300) is None
    _jsonl(transcript, USER, END, USER, {**END, "uuid": "b"})
    assert rule.poll(400) is None  # a new final turn restarts the clock
    report.write_text("newer\nDONE\n")
    assert rule.poll(408) is None
    assert rule.poll(416) == "done"


def test_match_dialog():
    trust = ("\x1b[2GQuick\x1b[8Gsafety\x1b[15Gcheck:\r\n\x1b[38;5;153m❯\x1b[4GNo,\x1b[8Gexit\x1b[39m\r\n"
             "\x1b[4GYes,\x1b[9GI\x1b[11Gtrust\x1b[17Gthis\x1b[22Gfolder")
    assert W.match_dialog(trust, set()) == "trust"
    assert W.match_dialog(trust, {"trust"}) is None
    rendered = " Quick safety check: ...\n ❯ No, exit\n   Yes, I trust this folder\n"
    assert W.match_dialog(rendered, set()) == "trust"
    # Down from a highlighted "Yes" would pick "No": do not touch another layout.
    assert W.match_dialog(" ❯ Yes, I trust this folder\n   No, exit\n", set()) is None
    assert W.match_dialog("Do you trust the files in this folder?", set()) is None
    bypass = "WARNING: Claude Code running in Bypass Permissions mode\n ❯ 1. No, exit\n 2. Yes, I accept\n"
    assert W.match_dialog(bypass, set()) == "bypass"
    assert W.match_dialog("❯ No, exit\n Yes, I accept\n", set()) is None
