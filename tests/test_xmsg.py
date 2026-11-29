"""bin/xmsg (2026-11-21): the cross-harness messaging contract, machine-checkable.

The reply path is explicit, an ack file is written only by its receiver, and the
sender's own `queued` status is never an ack. paseo is faked; nothing reaches a live Paseo.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
XMSG = REPO / "bin" / "xmsg"


def _fake_paseo(tmp_path: Path, status: str = "queued", rc: int = 0, stdout: str | None = None) -> tuple[dict[str, str], Path]:
    """A `paseo` on PATH that records its argv (one arg per line) and answers JSON."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    log = tmp_path / "paseo.argv"
    out = stdout if stdout is not None else '{"status": "%s"}' % status
    script = "#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\" >> '" + str(log) + "'; done\n"
    script += "printf '%s\\n' '" + out + "'\nexit " + str(rc) + "\n"
    _ = (bin_dir / "paseo").write_text(script)
    _ = (bin_dir / "paseo").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "PASEO_AGENT_ID"}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return env, log


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(XMSG), *args], capture_output=True, text=True, env=env)


def test_to_claude_writes_atomically_to_the_exact_path(tmp_path: Path) -> None:
    target = tmp_path / "deep" / "lead-reply.md"
    r = _run("to-claude", str(target), "ack sess-1 hello")
    assert r.returncode == 0, r.stderr
    assert target.read_text() == "ack sess-1 hello\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["lead-reply.md"]  # no temp litter


def test_ack_writes_the_first_line_the_sender_requires(tmp_path: Path) -> None:
    target = tmp_path / "lead-reply.md"
    r = _run("ack", str(target), "ack sess-9 hello")
    assert r.returncode == 0, r.stderr
    assert target.read_text().splitlines()[0] == "ack sess-9 hello"


def test_ack_never_clobbers_an_existing_file_unless_replace(tmp_path: Path) -> None:
    target = tmp_path / "lead-reply.md"
    assert _run("ack", str(target), "ack first").returncode == 0
    r = _run("ack", str(target), "ack second")
    assert r.returncode == 3 and "already exists" in r.stderr
    assert target.read_text() == "ack first\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["lead-reply.md"]  # temp removed on refusal
    assert _run("ack", "--replace", str(target), "ack second").returncode == 0
    assert target.read_text() == "ack second\n"


def test_to_paseo_never_writes_the_ack_file_only_a_status_file(tmp_path: Path) -> None:
    """M2: the sender's own `queued` must not appear where the peer's ack lands."""
    env, _ = _fake_paseo(tmp_path, "queued")
    reply = tmp_path / "lead-reply.md"
    r = _run("to-paseo", "--reply-file", str(reply), "--reply-name", "djbclark-3b", "b0b47ad8", "hello", env=env)
    assert r.returncode == 5, r.stderr  # accepted, not delivered
    assert not reply.exists()
    assert Path(str(reply) + ".status").read_text() == "xmsg-status: queued\n"


def test_peer_ack_after_to_paseo_is_not_overwritten_by_the_sender(tmp_path: Path) -> None:
    env, _ = _fake_paseo(tmp_path, "queued")
    reply = tmp_path / "lead-reply.md"
    assert _run("ack", str(reply), "ack peer-1 real ack").returncode == 0  # peer ack lands first
    r = _run("to-paseo", "--reply-file", str(reply), "--reply-name", "n", "b0b47ad8", "again", env=env)
    assert r.returncode == 3  # refuses a pre-existing reply path
    assert reply.read_text() == "ack peer-1 real ack\n"


def test_reply_path_and_route_are_in_the_message_text(tmp_path: Path) -> None:
    env, log = _fake_paseo(tmp_path, "queued")
    reply = tmp_path / "r.md"
    _ = _run("to-paseo", "--reply-file", str(reply), "--reply-name", "djbclark-3b", "b0b47ad8", "hello", env=env)
    argv = log.read_text().splitlines()
    assert argv[:3] == ["send", "--json", "--no-wait"]
    assert argv[-2:] == ["--", "b0b47ad8"]  # id after --, so a leading "-" cannot be a flag
    prompt = argv[argv.index("--prompt") + 1:argv.index("--")]
    text = "\n".join(prompt)
    assert "hello" in text and f"xmsg ack {reply}" in text and "SendMessage to djbclark-3b" in text


def test_sender_outside_paseo_needs_both_reply_routes(tmp_path: Path) -> None:
    env, log = _fake_paseo(tmp_path)
    assert _run("to-paseo", "b0b47ad8", "hi", env=env).returncode == 2
    assert _run("to-paseo", "--reply-file", str(tmp_path / "r.md"), "b0b47ad8", "hi", env=env).returncode == 2
    assert _run("to-paseo", "--reply-name", "n", "b0b47ad8", "hi", env=env).returncode == 2
    assert not log.exists()  # nothing was sent


def test_a_paseo_sender_asks_for_an_ack_to_its_own_id(tmp_path: Path) -> None:
    env, log = _fake_paseo(tmp_path, "queued")
    env["PASEO_AGENT_ID"] = "aaaa1111-0000-0000-0000-000000000000"
    r = _run("to-paseo", "b0b47ad8", "hi", env=env)
    assert r.returncode == 5
    assert "ack aaaa1111-0000-0000-0000-000000000000" in log.read_text()


def test_exit_code_separates_delivered_from_accepted_from_failed(tmp_path: Path) -> None:
    for status, want in (("sent", 0), ("completed", 0), ("queued", 5)):
        sub = tmp_path / status
        sub.mkdir()
        env, _ = _fake_paseo(sub, status)
        env["PASEO_AGENT_ID"] = "me"
        assert _run("to-paseo", "x", "hi", env=env).returncode == want, status
    sub = tmp_path / "fail"
    sub.mkdir()
    env, _ = _fake_paseo(sub, rc=1)
    env["PASEO_AGENT_ID"] = "me"
    assert _run("to-paseo", "x", "hi", env=env).returncode == 1
    sub = tmp_path / "notjson"
    sub.mkdir()
    env, _ = _fake_paseo(sub, stdout="not json")
    env["PASEO_AGENT_ID"] = "me"
    r = _run("to-paseo", "x", "hi", env=env)
    assert r.returncode == 1 and "failed" in r.stderr


def test_unknown_direction_and_missing_args_are_usage_errors() -> None:
    assert _run("bogus").returncode == 2
    assert _run("ack", "only-a-path").returncode == 2
    assert _run().returncode == 2


def test_agent_surfaces_skill_never_routes_keystrokes_into_an_agent_pane() -> None:
    """M1 and M3, held in the skill text."""
    text = (REPO / "skills" / "agent-surfaces" / "SKILL.md").read_text()
    assert "inbox/<anything>" not in text and ".msg" not in text
    assert "SendMessage" in text and "xmsg to-claude" in text
    # the only mention of pane typing is the prohibition (matches the herdr skill's ADE overlay)
    flat = " ".join(text.split())
    assert re.search(r"Never `herdr agent prompt`, `send-keys` or `pane run` into an agent pane", flat)
    allowed = flat.replace("Never `herdr agent prompt`, `send-keys` or `pane run` into an agent pane", "")
    assert "herdr agent prompt" not in allowed and "pane run" not in allowed.replace("`pane run` has no", "")


def _fake_herdr(tmp_path: Path, tabs: list[dict], agents: list[dict]) -> Path:
    import json
    bin_dir = tmp_path / "herdrbin"
    bin_dir.mkdir(exist_ok=True)
    tabs_json = json.dumps({"id": "cli:tab:list", "result": {"tabs": tabs, "type": "tab_list"}})
    agents_json = json.dumps({"id": "cli:agent:list", "result": {"agents": agents, "type": "agent_list"}})
    script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        f"if args == ['tab', 'list']: print({tabs_json!r})\n"
        f"elif args == ['agent', 'list']: print({agents_json!r})\n"
        "else: sys.exit(2)\n"
    )
    herdr_path = bin_dir / "herdr"
    herdr_path.write_text(script)
    herdr_path.chmod(0o755)
    return herdr_path


def _load_xmsg_module():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("xmsg_mod", str(XMSG))
    spec = importlib.util.spec_from_loader("xmsg_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_herdr_bind_creates_and_reuses_herdr_pi_binding(tmp_path: Path, monkeypatch) -> None:
    herdr_bin = _fake_herdr(
        tmp_path,
        tabs=[{"tab_id": "w3H:t2B", "label": "aiuse-src"}],
        agents=[{
            "agent": "pi",
            "pane_id": "w3H:p2B",
            "tab_id": "w3H:t2B",
            "terminal_id": "term_aiuse_1",
            "cwd": "/Users/djbclark/src/aiuse",
        }],
    )
    monkeypatch.setenv("ADE_HERDR_BIN", str(herdr_bin))
    mod = _load_xmsg_module()

    # Verify contract against the REAL ade_paseo_client classes (prevents mock drift).
    real_pc = mod._load_paseo_client_module()
    assert hasattr(real_pc.PaseoClient, "_ws")
    assert hasattr(real_pc.WsClient, "fetch_agents")
    assert hasattr(real_pc.WsClient, "rpc")

    rpc_calls: list[dict] = []
    existing_rows: list[dict] = []

    class FakeWs:
        def fetch_agents(self, include_archived=False, labels=None):
            return list(existing_rows)
        def rpc(self, msg, timeout=None):
            rpc_calls.append(msg)
            return {"agent": {"id": "11111111-2222-3333-4444-555555555555"}}, []
        def close(self):
            pass

    monkeypatch.setattr(real_pc.PaseoClient, "_ws", lambda self: FakeWs())

    # First bind creates a new herdr-pi binding with herdrBind + labels.
    info = mod.bind_herdr_agent(tab="aiuse-src")
    assert info["agentId"] == "11111111-2222-3333-4444-555555555555"
    assert info["provider"] == "herdr-pi"
    assert info["reused"] is False
    assert len(rpc_calls) == 1
    cfg = rpc_calls[0]["config"]
    assert cfg["provider"] == "herdr-pi"
    assert cfg["model"] == "native-default"
    assert cfg["providerOptions"] == {"herdrBind": {"terminalId": "term_aiuse_1", "paneId": "w3H:p2B"}}
    assert rpc_calls[0]["labels"]["ade.herdr-terminal"] == "term_aiuse_1"

    # Closed, error, and mismatched-provider bindings are ignored; a live matching binding is reused.
    existing_rows.extend([
        {
            "id": "old-closed-id",
            "provider": "herdr-pi",
            "status": "closed",
            "labels": {"ade.herdr-terminal": "term_aiuse_1"},
        },
        {
            "id": "old-error-id",
            "provider": "herdr-pi",
            "status": "error",
            "labels": {"ade.herdr-terminal": "term_aiuse_1"},
        },
        {
            "id": "wrong-provider-id",
            "provider": "herdr-generic",
            "status": "idle",
            "labels": {"ade.herdr-terminal": "term_aiuse_1"},
        },
        {
            "id": "11111111-2222-3333-4444-555555555555",
            "provider": "herdr-pi/native-default",
            "status": "idle",
            "labels": {"ade.herdr-terminal": "term_aiuse_1"},
        },
    ])
    reused = mod.bind_herdr_agent(tab="aiuse-src")
    assert reused["agentId"] == "11111111-2222-3333-4444-555555555555"
    assert reused["reused"] is True
    assert len(rpc_calls) == 1  # no duplicate create_agent_request

    # --fresh skips reuse and calls create_agent_request again.
    fresh = mod.bind_herdr_agent(tab="aiuse-src", fresh=True)
    assert fresh["reused"] is False
    assert len(rpc_calls) == 2


def test_herdr_bind_uses_herdr_generic_for_claude_and_refuses_plain_shells(tmp_path: Path, monkeypatch) -> None:
    herdr_bin = _fake_herdr(
        tmp_path,
        tabs=[
            {"tab_id": "w1:t1", "label": "claude-tab"},
            {"tab_id": "w1:t2", "label": "shell-tab"},
        ],
        agents=[
            {"agent": "claude", "pane_id": "w1:p1", "tab_id": "w1:t1", "terminal_id": "term_c1", "cwd": "/repo"},
            {"agent": "", "pane_id": "w1:p2", "tab_id": "w1:t2", "terminal_id": "term_s1", "cwd": "/repo"},
        ],
    )
    monkeypatch.setenv("ADE_HERDR_BIN", str(herdr_bin))
    mod = _load_xmsg_module()
    real_pc = mod._load_paseo_client_module()

    rpc_calls: list[dict] = []

    class FakeWs:
        def fetch_agents(self, include_archived=False, labels=None):
            return []
        def rpc(self, msg, timeout=None):
            rpc_calls.append(msg)
            return {"agent": {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}}, []
        def close(self):
            pass

    monkeypatch.setattr(real_pc.PaseoClient, "_ws", lambda self: FakeWs())

    info = mod.bind_herdr_agent(tab="claude-tab")
    assert info["provider"] == "herdr-generic"
    assert rpc_calls[0]["config"]["provider"] == "herdr-generic"

    try:
        mod.bind_herdr_agent(tab="shell-tab")
        assert False, "plain shell pane must be refused"
    except RuntimeError as exc:
        assert "no detected agent" in str(exc)


def test_herdr_bind_cli_rejects_empty_selector_values(monkeypatch) -> None:
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    r = _run("herdr-bind", "--tab", "")
    assert r.returncode == 2 and "must not be empty" in r.stderr
    r2 = _run("herdr-bind", "--pane", "   ")
    assert r2.returncode == 2 and "must not be empty" in r2.stderr


def test_to_paseo_from_herdr_stamps_paseo_agent_id_and_reply_ack(tmp_path: Path, monkeypatch) -> None:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    env_log = tmp_path / "paseo.env"
    argv_log = tmp_path / "paseo.argv"
    script = (
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"open({str(env_log)!r}, 'w').write(os.environ.get('PASEO_AGENT_ID', ''))\n"
        f"open({str(argv_log)!r}, 'w').write('\\n'.join(sys.argv[1:]))\n"
        "print('{\"status\": \"sent\"}')\n"
    )
    paseo_path = bin_dir / "paseo"
    paseo_path.write_text(script)
    paseo_path.chmod(0o755)
    monkeypatch.delenv("PASEO_AGENT_ID", raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    mod = _load_xmsg_module()
    monkeypatch.setattr(
        mod,
        "bind_herdr_agent",
        lambda **kwargs: {"agentId": "99999999-1111-2222-3333-444444444444", "provider": "herdr-pi", "reused": True},
    )
    rc = mod.to_paseo("da998a19-1776-433d-8ac2-eaefdfa5d6da", "hello from aiuse-src", None, None, from_herdr=True)
    assert rc == 0
    assert env_log.read_text() == "99999999-1111-2222-3333-444444444444"
    sent_argv = argv_log.read_text()
    assert "ack 99999999-1111-2222-3333-444444444444" in sent_argv
    assert "hello from aiuse-src" in sent_argv
