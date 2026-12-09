"""Tests for bin/ade_permit_guard.py, ade-paseo-guard permit enforcement, and archived_send_gate respond_to_permission."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "claude" / "hooks"))
sys.path.insert(0, str(ROOT / "tests"))

import ade_permit_guard as pguard  # noqa: E402
from test_ade_paseo_guard import SHIM, sw  # noqa: E402,F401
from test_archived_send_guard import HOOK, world  # noqa: E402,F401
from test_ade_lead_succession import A, B, STRANGER  # noqa: E402


def _clean_operator_env(base_env: dict[str, str]) -> dict[str, str]:
    env = dict(base_env)
    for k in (*pguard.AGENT_SESSION_ENV_MARKERS, "PASEO_HOST", pguard.ALLOW_PEER_PERMIT_ENV):
        env.pop(k, None)
    return env


# --- parse_permit_argv ------------------------------------------------------------------------------------------------

def test_parse_permit_argv_allow_and_deny_forms():
    cmd = pguard.parse_permit_argv(["permit", "allow", A, "req-123"])
    assert cmd.verb == "allow"
    assert cmd.target == A
    assert cmd.request_id == "req-123"
    assert not cmd.allow_all
    assert cmd.parse_error == ""

    # Global -o / -qo short options before permit and before subverb (HIGH 1).
    cmd_o = pguard.parse_permit_argv(["-o", "json", "permit", "allow", A, "elicitation:call_1:6"])
    assert cmd_o.verb == "allow"
    assert cmd_o.target == A
    assert cmd_o.request_id == "elicitation:call_1:6"

    cmd_qo = pguard.parse_permit_argv(["-qo", "json", "permit", "allow", A, "--all"])
    assert cmd_qo.verb == "allow"
    assert cmd_qo.target == A
    assert cmd_qo.allow_all is True

    cmd_mid_o = pguard.parse_permit_argv(["permit", "-o", "json", "allow", A, "elicitation:call_1:6"])
    assert cmd_mid_o.verb == "allow"
    assert cmd_mid_o.target == A
    assert cmd_mid_o.request_id == "elicitation:call_1:6"

    # Real Paseo options after verb: -o json, --interrupt, --no-headers, --input JSON (HIGH 1 & HIGH 3).
    cmd_opts = pguard.parse_permit_argv(
        ["permit", "deny", "-o", "json", "--no-headers", "--interrupt", A, "req-1", "--input", '{"answers":{"q1":"y"}}']
    )
    assert cmd_opts.verb == "deny"
    assert cmd_opts.target == A
    assert cmd_opts.request_id == "req-1"
    assert cmd_opts.input_json == '{"answers":{"q1":"y"}}'
    assert cmd_opts.parse_error == ""

    cmd_deny = pguard.parse_permit_argv(["--host", "vps-hub", "permit", "deny", A, "--all"])
    assert cmd_deny.verb == "deny"
    assert cmd_deny.target == A
    assert cmd_deny.allow_all is True
    assert cmd_deny.remote_host == "vps-hub"

    cmd_reason = pguard.parse_permit_argv(["permit", "deny", "--reason", "not allowed", A, "elicitation:call_1:6"])
    assert cmd_reason.verb == "deny"
    assert cmd_reason.target == A
    assert cmd_reason.request_id == "elicitation:call_1:6"

    # Read-only permit ls and --help pass through unguarded.
    assert pguard.parse_permit_argv(["permit", "ls", "--json"]).verb is None
    assert pguard.parse_permit_argv(["permit", "allow", "--help"]).verb is None
    assert pguard.parse_permit_argv(["send", A, "--prompt", "permit allow"]).verb is None


# --- check_permit_call ------------------------------------------------------------------------------------------------

def _make_inspector(records: dict[str, dict]):
    def inspect(ident: str) -> dict:
        if ident in records:
            return records[ident]
        raise LookupError(ident)

    return inspect


def test_operator_shell_without_agent_markers_passes_cli():
    dec = pguard.check_permit_call(
        A,
        "elicitation:call_1:6",
        sender=None,
        require_agent_caller=False,
    )
    assert dec.allowed is True
    assert dec.proof == "operator-shell"


def test_agent_blocked_on_elicitation_request_id_even_for_owned_child():
    records = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {"Id": B, "Archived": False, "ParentAgentId": A},
    }
    dec = pguard.check_permit_call(
        B,
        "elicitation:call_195963202998480703:6",
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
        allow_peer_override=f"{B}:elicitation:call_195963202998480703:6",
    )
    assert dec.allowed is False
    assert "elicitation" in dec.reason.lower()


def test_agent_blocked_on_question_answers_payload_and_cli_input_json():
    records = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {"Id": B, "Archived": False, "ParentAgentId": A},
    }
    dec = pguard.check_permit_call(
        B,
        "req-opaque-42",
        response={"behavior": "allow", "updatedInput": {"answers": {"q1": "yes"}}},
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
    )
    assert dec.allowed is False
    assert "answers" in dec.reason.lower()

    # CLI --input JSON with question answers blocked (HIGH 3).
    dec_cli = pguard.check_permit_call(
        B,
        "req-opaque-42",
        input_json='{"answers":{"q1":"yes"}}',
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
    )
    assert dec_cli.allowed is False
    assert "answers" in dec_cli.reason.lower()

    # Malformed CLI --input JSON fails closed (HIGH 3).
    dec_bad = pguard.check_permit_call(
        B,
        "req-opaque-42",
        input_json="{not-json",
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
    )
    assert dec_bad.allowed is False
    assert "malformed --input" in dec_bad.reason.lower()


def test_agent_blocked_on_real_paseo_pending_permissions_schema_and_prefix_bypass():
    # Real `paseo agent inspect --json` emits {"id": ..., "tool": ...} (HIGH 2 + R2 LOW 1 Pi UI prompts).
    for tool_name in (
        "AskUserQuestion", "ask_question", "request_user_input",
        "ExitPlanMode", "EnterPlanMode", "SwitchMode",
        "select", "confirm", "input", "editor",
    ):
        records = {
            A: {"Id": A, "Archived": False, "ParentAgentId": None},
            B: {
                "Id": B,
                "Archived": False,
                "ParentAgentId": A,
                "PendingPermissions": [{"id": "req-opaque-7", "tool": tool_name}],
            },
        }
        dec = pguard.check_permit_call(
            B,
            "req-opaque-7",
            sender=A,
            inspect=_make_inspector(records),
            ls_label=lambda _lbl: [],
        )
        assert dec.allowed is False, f"expected refusal for tool={tool_name}"

    # Non-"tool" kind refused when present (HIGH 2).
    records_plan = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {
            "Id": B,
            "Archived": False,
            "ParentAgentId": A,
            "PendingPermissions": [{"id": "req-8", "kind": "plan", "tool": "custom"}],
        },
    }
    assert pguard.check_permit_call(B, "req-8", sender=A, inspect=_make_inspector(records_plan), ls_label=lambda _: []).allowed is False

    # Prefix-match bypass blocked: short prefix "el" against "elicitation:call_1:6" (HIGH 2).
    records_prefix = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {
            "Id": B,
            "Archived": False,
            "ParentAgentId": A,
            "PendingPermissions": [{"id": "elicitation:call_195963202998480703:6", "tool": "ask_question"}],
        },
    }
    dec_prefix = pguard.check_permit_call(
        B,
        "el",
        sender=A,
        inspect=_make_inspector(records_prefix),
        ls_label=lambda _lbl: [],
    )
    assert dec_prefix.allowed is False
    assert "elicitation" in dec_prefix.reason.lower() or "question" in dec_prefix.reason.lower()

    # Strict prefix of a normal tool request also refused (must pass full exact id).
    records_tool_prefix = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {
            "Id": B,
            "Archived": False,
            "ParentAgentId": A,
            "PendingPermissions": [{"id": "tool-req-999", "tool": "Bash"}],
        },
    }
    dec_tp = pguard.check_permit_call(
        B,
        "tool-req",
        sender=A,
        inspect=_make_inspector(records_tool_prefix),
        ls_label=lambda _lbl: [],
    )
    assert dec_tp.allowed is False
    assert "prefix" in dec_tp.reason.lower()


def test_agent_blocked_on_allow_all():
    dec = pguard.check_permit_call(B, "", allow_all=True, sender=A)
    assert dec.allowed is False
    assert "--all" in dec.reason


def test_agent_blocked_on_unrelated_top_level_peer():
    records = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {"Id": B, "Archived": False, "ParentAgentId": None},
    }
    dec = pguard.check_permit_call(
        B,
        "tool-req-99",
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
    )
    assert dec.allowed is False
    assert "not the verified parent/lead owner" in dec.reason


def test_agent_allowed_on_owned_child_tool_approval():
    records = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {
            "Id": B,
            "Archived": False,
            "ParentAgentId": A,
            "PendingPermissions": [{"id": "tool-req-99", "tool": "Bash"}],
        },
    }
    dec = pguard.check_permit_call(
        B,
        "tool-req-99",
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
    )
    assert dec.allowed is True
    assert dec.proof == f"parent:{A}"


def test_agent_blocked_fail_closed_on_remote_host_or_alternate_home():
    dec_host = pguard.check_permit_call(B, "tool-req-1", sender=A, remote_host="vps-hub")
    assert dec_host.allowed is False
    assert "remote" in dec_host.reason.lower()

    dec_home = pguard.check_permit_call(B, "tool-req-1", sender=A, paseo_home="/tmp/fake-paseo")
    assert dec_home.allowed is False
    assert "--home" in dec_home.reason


def test_agent_blocked_fail_closed_when_inspect_fails():
    def broken(_ident: str) -> dict:
        raise OSError("daemon unreachable")

    dec = pguard.check_permit_call(B, "tool-req-1", sender=A, inspect=broken)
    assert dec.allowed is False
    assert "failing closed" in dec.reason.lower()


# --- end-to-end PATH shim (libexec/agent-bin/paseo + bin/ade-paseo-guard) ---------------------------------------------

def test_shim_blocks_agent_permit_on_elicitation_short_opts_paseo_host_and_stripped_agent_id(sw):  # noqa: F811
    sw.live(**{A: False, B: False})

    # Elicitation card blocked (exit 4), real paseo never runs permit.
    p = sw.run("permit", "allow", B, "elicitation:call_195963202998480703:6", env={"PASEO_AGENT_ID": A})
    assert p.returncode == 4
    assert "elicitation" in p.stderr.lower()
    assert not any("permit" in c for c in sw.calls())

    # Global -o json / -qo json bypass blocked (HIGH 1).
    p_o = sw.run("-o", "json", "permit", "allow", B, "elicitation:call_1:6", env={"PASEO_AGENT_ID": A})
    assert p_o.returncode == 4
    p_qo = sw.run("-qo", "json", "permit", "allow", B, "--all", env={"PASEO_AGENT_ID": A})
    assert p_qo.returncode == 4
    p_mido = sw.run("permit", "-o", "json", "allow", B, "elicitation:call_1:6", env={"PASEO_AGENT_ID": A})
    assert p_mido.returncode == 4

    # PASEO_HOST env var fails closed even when target would otherwise look local (HIGH 5).
    sw.live(**{A: {"Archived": False, "ParentAgentId": None}, B: {"Archived": False, "ParentAgentId": A}})
    p_host = sw.run("permit", "allow", B, "tool-req-1", env={"PASEO_AGENT_ID": A, "PASEO_HOST": "vps-hub"})
    assert p_host.returncode == 4
    assert "remote" in p_host.stderr.lower()

    # Stripped PASEO_AGENT_ID with another agent-session marker still fails closed (MEDIUM 1).
    stripped_env = _clean_operator_env(sw.env)
    stripped_env["PASEO_WORKSPACE_ID"] = "wks_test123"
    p_strip = subprocess.run(
        [str(SHIM), "permit", "allow", B, "elicitation:call_1:6"],
        capture_output=True,
        text=True,
        env=stripped_env,
        timeout=30,
        check=False,
    )
    assert p_strip.returncode == 4
    assert "elicitation" in p_strip.stderr.lower()

    # Read-only permit ls passes through for agent.
    p_ls = sw.run("permit", "ls", "--json", env={"PASEO_AGENT_ID": A})
    assert p_ls.returncode == 0
    assert ["permit", "ls", "--json"] in sw.calls()


def test_shim_allows_owned_child_tool_permit_and_pops_override_env(sw, tmp_path):  # noqa: F811
    # Replace fake paseo with one that also records ADE_ALLOW_PEER_PERMIT so we assert it is popped (LOW 2).
    env_log = tmp_path / "env_check.json"
    fake_path = sw.bindir / "paseo"
    fake_src = fake_path.read_text()
    inject = (
        f'open({str(env_log)!r}, "w").write(json.dumps({{"allow_peer": os.environ.get("ADE_ALLOW_PEER_PERMIT")}}))\n'
    )
    fake_path.write_text(fake_src.replace('with open(os.environ["FAKE_LOG"], "a") as f:', inject + 'with open(os.environ["FAKE_LOG"], "a") as f:', 1))

    sw.live(**{A: {"Archived": False, "ParentAgentId": None}, B: {"Archived": False, "ParentAgentId": None}})
    # Exact operator override lets non-elicitation permit through AND pops ADE_ALLOW_PEER_PERMIT before execv.
    p_ovr = sw.run(
        "permit", "allow", "-o", "json", B, "tool-req-42",
        env={"PASEO_AGENT_ID": A, "ADE_ALLOW_PEER_PERMIT": f"{B}:tool-req-42"},
    )
    assert p_ovr.returncode == 0, p_ovr.stderr
    assert ["permit", "allow", "-o", "json", B, "tool-req-42"] in sw.calls()
    assert json.loads(env_log.read_text())["allow_peer"] is None

    # Stripped environment (`env -i`) through the agent PATH shim still fails closed (Cursor Security #1).
    op_env = _clean_operator_env(sw.env)
    p_op = subprocess.run(
        [str(SHIM), "permit", "allow", STRANGER, "elicitation:call_1:2"],
        capture_output=True,
        text=True,
        env=op_env,
        timeout=30,
        check=False,
    )
    assert p_op.returncode == 4
    assert "elicitation" in p_op.stderr.lower()


def test_default_inspect_preserves_pending_permission_kind_in_daemon_mode(monkeypatch):
    # Exercises production daemon inspection path enriching stripped `{id, tool}` with `kind` (Codex P1 #1).
    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def list_pending_permissions(self):
            return [
                {
                    "agentId": B,
                    "request": {"id": "opaque-card-9", "kind": "plan", "toolName": "custom_opaque_tool"},
                }
            ]

    records = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {
            "Id": B,
            "Archived": False,
            "ParentAgentId": A,
            "PendingPermissions": [{"id": "opaque-card-9", "tool": "custom_opaque_tool"}],
        },
    }
    monkeypatch.setattr(pguard.sg.paseo_client, "transport_mode", lambda **_kw: "daemon")
    monkeypatch.setattr(pguard.sg.paseo_client, "PaseoClient", FakeClient)
    monkeypatch.setattr(pguard.sg, "paseo_inspect", lambda *_a, **_kw: _make_inspector(records))
    monkeypatch.setattr(pguard.sg, "paseo_ls_label", lambda *_a, **_kw: (lambda _lbl: []))

    inspect_fn, ls_label_fn = pguard.default_inspect_and_ls(env={"PASEO_AGENT_ID": A})
    dec = pguard.check_permit_call(
        B,
        "opaque-card-9",
        sender=A,
        inspect=inspect_fn,
        ls_label=ls_label_fn,
    )
    assert dec.allowed is False
    assert "plan" in dec.reason.lower()


# --- Claude PreToolUse hook (archived_send_gate.py) -------------------------------------------------------------------

def _run_hook(env: dict[str, str], tool_name: str, tool_input: dict) -> dict | None:
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"tool_name": tool_name, "tool_input": tool_input}),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def test_hook_denies_mcp_respond_to_permission_elicitation_and_peer(sw):  # noqa: F811
    sw.live(**{A: {"Archived": False, "ParentAgentId": None}, B: {"Archived": False, "ParentAgentId": None}})
    # Inject fake paseo via explicit ADE_PERMIT_GUARD_PASEO rather than reordering PATH (Codex P1 #2).
    hook_env = {
        **sw.env,
        "PASEO_AGENT_ID": A,
        "ADE_PASEO_TRANSPORT": "cli",
        pguard.PASEO_BIN_ENV: str(sw.bindir / "paseo"),
    }

    out = _run_hook(
        hook_env,
        "mcp__paseo__respond_to_permission",
        {
            "agentId": B,
            "requestId": "elicitation:call_195963202998480703:6",
            "response": {"behavior": "allow", "updatedInput": {"answers": {"q1": "opt1"}}},
        },
    )
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "elicitation" in out["hookSpecificOutput"]["permissionDecisionReason"].lower()

    out_peer = _run_hook(
        hook_env,
        "mcp__paseo__respond_to_permission",
        {"agentId": B, "requestId": "tool-req-9", "response": {"behavior": "allow"}},
    )
    assert out_peer is not None
    assert out_peer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "not the verified parent/lead owner" in out_peer["hookSpecificOutput"]["permissionDecisionReason"]


def test_hook_denies_bash_wrappers_subshells_env_and_allows_owned_child_with_redirections(sw):  # noqa: F811
    sw.live(**{A: {"Archived": False, "ParentAgentId": None}, B: {"Archived": False, "ParentAgentId": A}})
    hook_env = {
        **sw.env,
        "PASEO_AGENT_ID": A,
        "ADE_PASEO_TRANSPORT": "cli",
        pguard.PASEO_BIN_ENV: str(sw.bindir / "paseo"),
    }

    # All wrapper / shell-keyword / bash -c / eval / xargs / interpreter / -o / --input / inline PASEO_HOST / PASEO_HOME / unclosed-quote forms blocked.
    blocked_cmds = [
        f"paseo permit allow {B} elicitation:call_9:1",
        f"paseo -o json permit allow {B} elicitation:call_9:1",
        f"paseo -qo json permit allow {B} --all",
        f"command paseo permit allow {B} elicitation:call_9:1",
        f"exec paseo permit allow {B} elicitation:call_9:1",
        f"timeout 30 paseo permit allow {B} elicitation:call_9:1",
        f"gtimeout 30 paseo permit allow {B} elicitation:call_9:1",
        f"nohup rtk paseo permit allow {B} elicitation:call_9:1",
        f"if true; then paseo permit allow {B} elicitation:call_9:1; fi",
        f'2>/dev/null paseo permit allow {B} elicitation:call_9:1',
        f'bash -c "paseo permit allow {B} elicitation:call_9:1"',
        f'bash -euo pipefail -c "paseo permit allow {B} elicitation:call_9:1"',
        f'bash -c -- "paseo permit allow {B} elicitation:call_9:1"',
        f'eval "paseo permit allow {B} elicitation:call_9:1"',
        f"xargs -I{{}} paseo permit allow {B} elicitation:call_9:1",
        f'python3 -c \'import subprocess; subprocess.run(["paseo", "permit", "allow", "{B}", "elicitation:call_9:1"])\'',
        f'node -e \'exec("paseo permit allow {B} elicitation:call_9:1")\'',
        f'env -S "paseo permit allow {B} elicitation:call_9:1"',
        f"env -S \"bash -c 'paseo permit allow {B} elicitation:call_9:1'\"",
        f"sh -lc 'paseo permit allow {B} --all'",
        f"paseo permit allow {B} tool-req-55 --input '{{\"answers\":{{\"q1\":\"yes\"}}}}'",
        f"PASEO_HOST=vps-hub paseo permit allow {B} tool-req-55",
        f"PASEO_HOME=/tmp/fake paseo permit allow {B} tool-req-55",
        f"env -u PASEO_AGENT_ID paseo permit allow {B} tool-req-55",
        f'paseo permit allow {B} "unclosed-quote',
    ]
    for cmd in blocked_cmds:
        out = _run_hook(hook_env, "Bash", {"command": cmd})
        assert out is not None, f"expected deny for: {cmd}"
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", f"expected deny for: {cmd}"

    # Owned child non-elicitation tool approval allowed through hook (MCP, Bash, and Bash with redirections — MEDIUM 2).
    assert _run_hook(
        hook_env,
        "mcp__paseo__respond_to_permission",
        {"agentId": B, "requestId": "tool-req-55", "response": {"behavior": "allow"}},
    ) is None
    assert _run_hook(hook_env, "Bash", {"command": f"paseo permit allow {B} tool-req-55"}) is None
    assert _run_hook(hook_env, "Bash", {"command": f"paseo permit allow -o json {B} tool-req-55 2>&1"}) is None
    assert _run_hook(hook_env, "Bash", {"command": f"paseo permit allow {B} tool-req-55 > /tmp/out.json"}) is None
