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
        subprocess.run(["git", "init", "-q", str(self.cwd)], check=True, timeout=30)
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
            "ANTHROPIC_API_KEY": "parent-key",
            "ANTHROPIC_BASE_URL": "https://example.invalid",
            "HERDR_PANE_ID": "parent-pane",
            "CODEX_THREAD_ID": "parent-thread",
            "OMP_X": "1",
            "ACP_RUN_AGENT": "1",
            "TERM_SESSION_ID": "t",
            "PASEO_HOME": "/parent/.paseo",
            "PASEO_TERMINAL_ID": "parent-terminal",
            "PASEO_ACTIVITY_TOKEN": "parent-activity",
            "PASEO_TERMINAL_ACTIVITY_URL": "http://parent.invalid",
            "KEEP_ME": "yes",
            "ADE_CLAIM_ID": "parent-claim",
            "ADE_COORD_ROLE": "lead",
            "REF_AGENT": "parent-ref",
            "AGENT_ID": "parent-agent-id",
            "CURSOR_CONVERSATION_ID": "parent-cursor",
            "OMP_PROFILE": "parent-profile",
        }

    def argv(self, *extra, mode="pty", timeout="40", accept=True):
        # Both fakes are always passed, so no test can reach the real claude or Paseo; a later flag in `extra` wins.
        return [sys.executable, str(TOOL), "run", "--cwd", str(self.cwd), "--brief", str(self.brief),
                "--report", str(self.report), "--mode", mode, "--timeout", timeout, "--json",
                "--claude-bin", str(FAKES / "claude"), "--paseo-bin", str(FAKES / "paseo"),
                *(["--accept-trust"] if accept else []), *extra]

    def run(self, *extra, mode="pty", timeout="40", accept=True, **env):
        proc = subprocess.run(self.argv(*extra, mode=mode, timeout=timeout, accept=accept), env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=90)
        result = json.loads(proc.stdout) if proc.stdout.strip() else None
        return proc, result

    def trust(self, path):
        entry = {os.path.realpath(path): {"hasTrustDialogAccepted": True}}
        (self.home / ".claude.json").write_text(json.dumps({"projects": entry}))

    def claude(self):
        return json.loads((self.state / "claude.json").read_text())

    def typed(self):
        path = self.state / "typed.bin"
        return path.read_bytes() if path.exists() else b""

    def paseo_calls(self):
        return [json.loads(ln) for ln in (self.state / "paseo-calls.jsonl").read_text().splitlines()]


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    # A failing test must not leave a fake behind.
    for name, mark in (("claude.json", str(FAKES / "claude")), ("orphan.pid", "sleep 60")):
        path = r.state / name
        if not path.exists():
            continue
        pid = r.claude()["pid"] if name == "claude.json" else int(path.read_text())
        # The pid may have been reused: kill only what still looks like the fake.
        ps = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        if mark in ps.stdout:
            os.kill(pid, signal.SIGKILL)


def assert_gone(pid):
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail(f"process {pid} is still alive")


def assert_clean_env(env, code_mode):
    denied = ("CLAUDE", "ANTHROPIC_", "CODEX_", "HERDR_", "ACP_", "OMP_", "PASEO_")
    names = ("TERM_SESSION_ID", "ITERM_SESSION_ID", "ADE_CLAIM_ID", "ADE_COORD_ROLE", "REF_AGENT", "AGENT_ID",
             "CURSOR_CONVERSATION_ID")
    leaked = sorted(k for k in env if k.startswith(denied) or k in names)
    assert leaked == ["ACP_RUN_AGENT", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE", "PASEO_AGENT_ID"]
    assert (env["PASEO_AGENT_ID"], env["ACP_RUN_AGENT"]) == ("", "1")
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
    launcher = sent[0].removeprefix(" exec ").strip("'")
    assert sent[0].startswith(" exec ") and launcher.endswith("/launch") and sent[1] == "Enter"
    assert sent[2:] == ["\x1b[B", "Enter", "/exit", "Enter"]
    assert not Path(launcher).parent.exists()  # the launcher directory is removed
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


# Waits longer than --timeout, so only the run deadline can end these quickly.
LONG_WAITS = {"ADE_CODEMODE_PROMPT_WAIT_S": "60", "ADE_CODEMODE_LAUNCH_WAIT_S": "60"}


@pytest.mark.parametrize("knob,phrase", [
    ("FAKE_PASEO_SILENT_SHELL", "waiting for the terminal's shell"),
    ("FAKE_PASEO_NO_LAUNCH", "waiting for the launcher"),
])
def test_timeout_bounds_paseo_startup_waits(rig, knob, phrase):
    proc, result = rig.run(mode="paseo", timeout="2", **LONG_WAITS, **{knob: "1"})
    assert (proc.returncode, result["status"]) == (124, "timeout"), proc.stderr
    assert phrase in result["error"] or "paseo terminal" in result["error"]
    assert result["wall_seconds"] < 10 and "cleanup_error" not in result
    assert rig.paseo_calls()[-1][1] == "kill"
    assert not (rig.state / "claude.json").exists()
    if knob == "FAKE_PASEO_SILENT_SHELL":
        assert not any(c[1] == "send-keys" for c in rig.paseo_calls())


@pytest.mark.parametrize("sub", ["create", "capture", "send-keys"])
def test_timeout_cuts_off_a_hanging_paseo_call(rig, sub):
    proc, result = rig.run(mode="paseo", timeout="2", FAKE_PASEO_HANG=sub, **LONG_WAITS)
    assert (proc.returncode, result["status"]) == (124, "timeout"), proc.stderr
    assert f"paseo terminal {sub} failed" in result["error"]
    assert result["wall_seconds"] < 15
    assert_gone(int((rig.state / "hang.pid").read_text()))
    if sub == "create":  # nothing listed under the name: the result says what may be left
        assert "may exist" in result["cleanup_error"]
        assert [c[1] for c in rig.paseo_calls()] == ["create", "ls"]
    else:
        assert rig.paseo_calls()[-1][1] == "kill" and "cleanup_error" not in result


def test_cut_off_create_kills_only_the_terminal_with_the_generated_name(rig):
    proc, result = rig.run(mode="paseo", timeout="4", FAKE_PASEO_CREATE_THEN_HANG="1")
    assert (proc.returncode, result["status"]) == (124, "timeout"), proc.stderr
    assert "cleanup_error" not in result, result
    calls = rig.paseo_calls()
    assert calls[1:] == [["terminal", "ls", "--all", "--json"], ["terminal", "kill", "term-fake-0001", "--json"]]
    assert calls[0][calls[0].index("--name") + 1] == f"codemode-worker {result['session_id']}"


@pytest.mark.parametrize("knobs,tried", [
    ({"FAKE_PASEO_FAIL": "ls"}, ["ls"]),
    ({"FAKE_PASEO_FAIL": "kill"}, ["ls", "kill"]),
    ({"FAKE_PASEO_LS": "garbage"}, ["ls"]),
    ({"FAKE_PASEO_LS": "decoys-only"}, ["ls"]),  # near matches are never killed
    ({"FAKE_PASEO_LS": "twice"}, ["ls"]),  # ambiguous
    ({"FAKE_PASEO_LS": "option-id"}, ["ls"]),
])
def test_cut_off_create_keeps_the_report_when_cleanup_cannot_be_sure(rig, knobs, tried):
    proc, result = rig.run(mode="paseo", timeout="4", FAKE_PASEO_CREATE_THEN_HANG="1", **knobs)
    assert (proc.returncode, result["status"]) == (124, "timeout"), proc.stderr
    assert "may exist" in result["cleanup_error"]
    assert [c[1] for c in rig.paseo_calls()] == ["create", *tried]


def test_cut_off_create_with_a_caller_chosen_name_kills_nothing(rig):
    # --name need not be unique, so an exact match may be somebody else's terminal
    proc, result = rig.run("--name", "my worker", mode="paseo", timeout="4", FAKE_PASEO_CREATE_THEN_HANG="1")
    assert (proc.returncode, result["status"]) == (124, "timeout"), proc.stderr
    assert "may exist" in result["cleanup_error"]
    assert [c[1] for c in rig.paseo_calls()] == ["create"]


# Replies of a `terminal create` that exits 0 without a usable id, and the error each one raises.
UNUSABLE_REPLIES = [
    ("not json", "no terminal id"),
    ("", "no terminal id"),
    ("[]", "no terminal id"),
    ('{"name": "x"}', "no terminal id"),
    ('{"id": ""}', "bad terminal id"),
    ('{"id": "--all"}', "bad terminal id"),
    ('[{"id": 7}]', "bad terminal id"),
]


@pytest.mark.parametrize("reply,phrase", UNUSABLE_REPLIES)
def test_unreadable_create_output_kills_the_terminal_with_the_generated_name(rig, reply, phrase):
    proc, result = rig.run(mode="paseo", FAKE_PASEO_CREATE_REPLY=reply)
    assert (proc.returncode, result["status"], result["terminal_id"]) == (1, "error", None), proc.stderr
    assert phrase in result["error"]
    assert "cleanup_error" not in result, result
    calls = rig.paseo_calls()
    assert calls[1:] == [["terminal", "ls", "--all", "--json"], ["terminal", "kill", "term-fake-0001", "--json"]]


@pytest.mark.parametrize("reply,phrase", [UNUSABLE_REPLIES[0], UNUSABLE_REPLIES[-2]])
@pytest.mark.parametrize("extra,knobs,tried", [
    ((), {"FAKE_PASEO_LS": "decoys-only"}, ["ls"]),
    ((), {"FAKE_PASEO_FAIL": "kill"}, ["ls", "kill"]),
    (("--name", "my worker"), {}, []),
])
def test_unreadable_create_output_reports_what_it_could_not_clean(rig, reply, phrase, extra, knobs, tried):
    proc, result = rig.run(*extra, mode="paseo", FAKE_PASEO_CREATE_REPLY=reply, **knobs)
    assert (proc.returncode, result["status"]) == (1, "error"), proc.stderr
    assert phrase in result["error"]
    assert "may exist" in result["cleanup_error"] and "no usable id" in result["cleanup_error"]
    assert [c[1] for c in rig.paseo_calls()] == ["create", *tried]


def test_default_name_carries_the_full_session_id(rig):
    proc, result = rig.run(mode="paseo")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    create = rig.paseo_calls()[0]
    assert len(result["session_id"]) == 36
    assert create[create.index("--name") + 1] == f"codemode-worker {result['session_id']}"


def test_launcher_that_starts_after_the_timeout_is_ended(rig):
    proc, result = rig.run(mode="paseo", timeout="2", FAKE_PASEO_LATE_LAUNCH="1", FAKE_CLAUDE="stubborn",
                           FAKE_DIALOGS="", **LONG_WAITS)
    assert (proc.returncode, result["status"]) == (124, "timeout"), proc.stderr
    assert "cleanup_error" not in result, result
    assert_gone(rig.claude()["pid"])


@pytest.mark.parametrize("accept", [True, False])
def test_dialog_text_above_the_exec_line_is_not_a_dialog(rig, accept):
    rig.trust(rig.cwd)
    noise = "Quick safety check:\n \u276f No, exit\n   Yes, I trust this folder\n"
    proc, result = rig.run(mode="paseo", accept=accept, FAKE_CLAUDE="silent", FAKE_DIALOGS="",
                           FAKE_PASEO_PROMPT_NOISE=noise, ADE_CODEMODE_STARTUP_S="3")
    assert (proc.returncode, result["status"]) == (1, "error"), proc.stderr
    assert "no transcript" in result["error"]
    assert b"\r" not in rig.typed() and b"\x1b[B" not in rig.typed()


def test_below_line():
    mark = "/tmp/x/launch"
    assert W.below_line("above\n$  exec /tmp/x/launch\nbelow\n", mark) == "below\n"
    assert W.below_line("above\n$  exec /tmp/x/lau\nnch\nbelow", mark) == "below"
    assert W.below_line("exec /tmp/x/launch\nmid\nexec /tmp/x/launch\nlast", mark) == "last"
    assert W.below_line("exec /tmp/x/launch", mark) == ""
    assert W.below_line("claude cleared the screen", mark) == "claude cleared the screen"


def test_pty_start_after_the_deadline_forks_nothing():
    session = W.PtySession(["/bin/sh"], "/", {})
    with pytest.raises(W.DeadlineExpired):
        session.start(time.monotonic() - 1)
    assert session.pid is None


def test_paseo_create_failure(rig):
    proc, result = rig.run(mode="paseo", FAKE_PASEO_FAIL="create")
    assert (proc.returncode, result["status"], result["terminal_id"]) == (1, "error", None)
    assert "create refused" in result["error"]
    assert "may exist" in result["cleanup_error"]
    assert [c[1] for c in rig.paseo_calls()] == ["create", "ls"]


@pytest.mark.parametrize("fault,phrase,reason", [
    ("invalid-utf8", "invalid UTF-8", "returned no usable id"),
    ("exit", "exited 7: fake paseo: create failed after creation", "exited nonzero"),
])
@pytest.mark.parametrize("extra,knobs,tried", [
    ((), {}, ["ls", "kill"]),
    ((), {"FAKE_PASEO_LS": "decoys-only"}, ["ls"]),
    (("--name", "my worker"), {}, []),
])
def test_create_fault_is_unconfirmed(rig, fault, phrase, reason, extra, knobs, tried):
    proc, result = rig.run(*extra, mode="paseo", FAKE_PASEO_CREATE_FAULT=fault, **knobs)
    assert (proc.returncode, result["status"], result["terminal_id"]) == (1, "error", None), proc.stderr
    calls = rig.paseo_calls()
    assert [c[1] for c in calls] == ["create", *tried]
    assert phrase in result["error"]
    if "kill" in tried:
        assert calls[1:] == [["terminal", "ls", "--all", "--json"], ["terminal", "kill", "term-fake-0001", "--json"]]
        assert "cleanup_error" not in result
    else:
        name = extra[-1] if extra else f"codemode-worker {result['session_id']}"
        assert result["cleanup_error"] == f"a terminal named {name!r} may exist: `terminal create` {reason}"


def test_invalid_utf8_in_capture_reports_an_error_and_kills_the_known_id(rig):
    proc, result = rig.run(mode="paseo", FAKE_PASEO_INVALID_CAPTURE="1")
    assert (proc.returncode, result["status"], result["terminal_id"]) == (1, "error", "term-fake-0001")
    assert "paseo terminal capture" in result["error"] and "invalid UTF-8" in result["error"]
    assert "cleanup_error" not in result
    calls = rig.paseo_calls()
    assert [c[1] for c in calls] == ["create", "capture", "capture", "kill"]
    assert calls[-1] == ["terminal", "kill", "term-fake-0001", "--json"]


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


# --- repair: env, trust, cwd, teardown --------------------------------------


@pytest.mark.parametrize("mode", ["pty", "paseo"])
def test_keep_env(rig, mode):
    proc, result = rig.run("--keep-env", "PASEO_HOME", "--permission-mode", "plan", mode=mode)
    assert result["status"] == "done", proc.stderr
    env = rig.claude()["env"]
    assert env["PASEO_HOME"] == ("/parent/.paseo" if mode == "pty" else "daemon-home")
    assert "OMP_PROFILE" not in env
    assert "ANTHROPIC_API_KEY" not in env and "CODEX_THREAD_ID" not in env and "ADE_CLAIM_ID" not in env
    assert rig.claude()["argv"][4:6] == ["--permission-mode", "plan"]
    assert "--dangerously-skip-permissions" not in rig.claude()["argv"]


@pytest.mark.parametrize("extra", [
    ["--keep-env", "CLAUDE_CONFIG_DIR"], ["--keep-env", "CLAUDE_CODE_ENTRYPOINT"], ["--keep-env", "A=B"],
    ["--keep-env", "ANTHROPIC_API_KEY"], ["--keep-env", "ADE_CLAIM_ID"],
    ["--keep-env", "CLAUDE_CODE_USE_BEDROCK"], ["--keep-env", "ACP_OPERATOR_APPROVED"], ["--model=--settings=/x"], ["--model", "a b"], ["--permission-mode=--x"],
    ["--keep-env", "PASEO_TERMINAL_ID"], ["--keep-env", "PASEO_ACTIVITY_TOKEN"],
    ["--keep-env", "PASEO_TERMINAL_ACTIVITY_URL"],
])
@pytest.mark.parametrize("mode", ["pty", "paseo"])
def test_bad_arguments_are_refused(rig, mode, extra):
    proc, result = rig.run(*extra, mode=mode)
    assert proc.returncode == 2 and result is None, proc.stderr
    assert not (rig.state / "claude.json").exists()
    assert not (rig.state / "paseo-calls.jsonl").exists()


@pytest.mark.parametrize("name", [
    "PASEO_AGENT_ID", "PASEO_AGENT_CWD", "PASEO_WORKSPACE_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDECODE", "CODEX_THREAD_ID", "HERDR_PANE_ID", "ACP_RUN_AGENT", "ADE_CLAIM_ID", "ADE_COORD_ROLE", "REF_AGENT",
    "AGENT_ID", "CURSOR_CONVERSATION_ID", "TERM_SESSION_ID", "ITERM_SESSION_ID", "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_SOMETHING_NEW", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
    "ACP_OPERATOR_APPROVED", "OMP_PROFILE", "PASEO_TERMINAL_ID", "PASEO_ACTIVITY_TOKEN",
    "PASEO_TERMINAL_ACTIVITY_URL", "PASEO_TERMINAL_SOMETHING_NEW", "PASEO_ACTIVITY_SOMETHING_NEW",
])
def test_identity_and_credential_names_are_never_kept(name):
    assert W.never_keep(name)


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_report_that_is_the_brief_is_refused(rig, link):
    link(rig.brief, rig.report)
    proc, _ = rig.run()
    assert proc.returncode == 2 and "same file" in proc.stderr


def test_untrusted_cwd_needs_accept_trust(rig):
    proc, result = rig.run(accept=False)
    assert proc.returncode == 2 and result is None and "--accept-trust" in proc.stderr
    assert not (rig.state / "claude.json").exists() and not (rig.home / ".claude.json").exists()


def test_trust_recorded_elsewhere_or_declined_is_not_trust(rig):
    cwd = os.path.realpath(rig.cwd)
    others = {os.path.join(cwd, "sub"): True, cwd + "-sibling": True, cwd: False}
    entries = {path: {"hasTrustDialogAccepted": ok} for path, ok in others.items()}
    (rig.home / ".claude.json").write_text(json.dumps({"projects": entries}))
    proc, result = rig.run(accept=False)
    assert proc.returncode == 2 and result is None and "--accept-trust" in proc.stderr
    assert not (rig.state / "claude.json").exists()


def test_trusted_ancestor_needs_no_flag(rig):
    rig.trust(rig.tmp)
    before = (rig.home / ".claude.json").read_bytes()
    proc, result = rig.run(accept=False, FAKE_DIALOGS="bypass")
    assert result["status"] == "done", proc.stderr
    assert (rig.home / ".claude.json").read_bytes() == before


@pytest.mark.parametrize("mode", ["pty", "paseo"])
def test_trust_dialog_is_never_answered_without_the_flag(rig, mode):
    rig.trust(rig.cwd)
    proc, result = rig.run(mode=mode, accept=False)
    assert (proc.returncode, result["status"]) == (1, "error"), proc.stderr
    assert "trust dialog" in result["error"]
    typed = rig.typed() if (rig.state / "typed.bin").exists() else b""
    assert b"\r" not in typed and b"\x1b[B" not in typed and b"/exit" not in typed
    assert_gone(rig.claude()["pid"])


def test_cwd_refusals(tmp_path, monkeypatch):
    home = tmp_path / "up" / "home"
    shared = tmp_path / "shared"
    repo = tmp_path / "repo"
    for d in (home, shared, repo / "sub"):
        d.mkdir(parents=True)
    for d in (home, home.parent, shared, repo):
        subprocess.run(["git", "init", "-q", str(d)], check=True, timeout=30)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(shared))
    for bad in (home, home.parent, tmp_path, Path("/"), Path("/tmp"), Path("/private/tmp"), shared, repo / "sub"):
        if bad.exists():
            assert W.cwd_refusal(str(bad)), bad
    assert W.cwd_refusal(str(repo)) is None
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True, timeout=30)
    subprocess.run([*git, "worktree", "add", "-q", str(tmp_path / "linked")], check=True, timeout=30)
    assert W.cwd_refusal(str(tmp_path / "linked")) is None


@pytest.mark.parametrize("mode", ["pty", "paseo"])
def test_no_transcript_is_an_early_error_and_prompt_disarms_dialogs(rig, mode):
    proc, result = rig.run(mode=mode, FAKE_CLAUDE="prompt-then-quote", FAKE_DIALOGS="", ADE_CODEMODE_STARTUP_S="4")
    assert (proc.returncode, result["status"]) == (1, "error"), proc.stderr
    assert "no transcript" in result["error"] and result["wall_seconds"] < 20
    assert (rig.state / "typed-after-quote.bin").read_bytes() == b""
    assert b"/exit" not in rig.typed()


@pytest.mark.parametrize("mode,knobs", [("pty", {}), ("paseo", {}), ("paseo", {"FAKE_PASEO_NOT_LEADER": "1"})])
def test_the_whole_process_group_is_ended(rig, mode, knobs):
    proc, result = rig.run(mode=mode, FAKE_ORPHAN="1", **knobs)
    assert result["status"] == "done", proc.stderr
    assert "cleanup_error" not in result
    assert_gone(int((rig.state / "orphan.pid").read_text()))


def test_signal_during_terminal_create_still_kills_it(rig):
    proc, result = rig.run(mode="paseo", FAKE_PASEO_SIGNAL_CREATE="1")
    assert (proc.returncode, result["status"]) == (1, "error"), proc.stderr
    assert "interrupted" in result["error"] and result["terminal_id"] == "term-fake-0001"
    assert [c[1] for c in rig.paseo_calls()] == ["create", "capture", "kill"]  # nothing is typed


@pytest.mark.parametrize("field,reported", [(0, False), (1, True)])
def test_a_pid_that_changed_identity_is_not_signalled(field, reported):
    child = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        session = W.PaseoSession([], "/", True, "n")
        session.pid = child.pid
        identity = list(W.proc_info(child.pid))
        identity[field] = "something else"
        session.identity = tuple(identity)
        session._end_processes()
        assert child.poll() is None
        assert bool(session.cleanup_error) is reported
    finally:
        child.kill()
        child.wait(timeout=10)


# --- units -------------------------------------------------------------------


def test_paseo_command_lines():
    assert W.paseo_text_argv("paseo", "t1", "-x") == [
        "paseo", "terminal", "send-keys", "t1", "--literal", "--json", "--", "-x"]
    assert W.paseo_enter_argv("paseo", "t1") == ["paseo", "terminal", "send-keys", "t1", "--json", "--", "Enter"]
    assert W.paseo_capture_argv("paseo", "t1") == ["paseo", "terminal", "capture", "t1", "--json"]
    assert W.paseo_kill_argv("paseo", "t1") == ["paseo", "terminal", "kill", "t1", "--json"]


def test_clean_env_never_sets_entrypoint():
    dirty = {"CLAUDE_X": "1", "CLAUDECODE": "1", "PASEO_HOST": "h", "ITERM_SESSION_ID": "i", "OTHER": "o",
             "CLAUDE_CODE_ENTRYPOINT": "sdk-ts", "ANTHROPIC_AUTH_TOKEN": "t"}
    forced = {"PASEO_AGENT_ID": "", "ACP_RUN_AGENT": "1"}
    assert W.clean_env(dirty, True) == {"OTHER": "o", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1", **forced}
    kept = W.clean_env(dirty, False, ["PASEO_HOST"])
    assert kept == {"OTHER": "o", "PASEO_HOST": "h", "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "0", **forced}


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
    warning = "WARNING: Claude Code running in Bypass Permissions mode\n"
    sentence = "By proceeding, you accept all responsibility for actions taken\n while running in Bypass Permissions mode.\n"
    options = " ❯ 1. No, exit\n 2. Yes, I accept\n"
    bypass = warning + sentence + options
    assert W.match_dialog(bypass, set()) == "bypass"
    assert W.match_dialog(warning + options, set()) is None
    assert W.match_dialog("Bypass Permissions mode, Yes, I accept\n" + options, set()) is None
    # A trust screen with reworded options that also shows bypass text is never answered as bypass.
    for marker in ("Quick safety check:", "trust this folder", "Accessing workspace:", "Do you trust this?"):
        assert W.match_dialog(f"{marker}\n{bypass}", set()) is None
        assert W.match_dialog(f"{marker}\n{bypass}", {"trust"}) is None
    assert W.match_dialog("❯ No, exit\n Yes, I accept\n", set()) is None
