"""Tests for bin/ade_permit_guard.py, ade-paseo-guard permit enforcement, and archived_send_gate respond_to_permission."""
from __future__ import annotations

import json
import os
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


# --- parse_permit_argv ------------------------------------------------------------------------------------------------

def test_parse_permit_argv_allow_and_deny_forms():
    cmd = pguard.parse_permit_argv(["permit", "allow", A, "req-123"])
    assert cmd.verb == "allow"
    assert cmd.target == A
    assert cmd.request_id == "req-123"
    assert not cmd.allow_all
    assert cmd.parse_error == ""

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


def test_operator_shell_without_paseo_agent_id_passes_cli():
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


def test_agent_blocked_on_question_answers_payload():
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


def test_agent_blocked_on_pending_permission_kind_question():
    records = {
        A: {"Id": A, "Archived": False, "ParentAgentId": None},
        B: {
            "Id": B,
            "Archived": False,
            "ParentAgentId": A,
            "PendingPermissions": [{"id": "req-7", "kind": "question", "toolName": "ask_question"}],
        },
    }
    dec = pguard.check_permit_call(
        B,
        "req-7",
        sender=A,
        inspect=_make_inspector(records),
        ls_label=lambda _lbl: [],
    )
    assert dec.allowed is False
    assert "question" in dec.reason.lower()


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
            "PendingPermissions": [{"id": "tool-req-99", "kind": "tool", "toolName": "Bash"}],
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

def test_shim_blocks_agent_permit_on_elicitation_and_top_level_peer(sw):  # noqa: F811
    sw.live(**{A: False, B: False})

    # Elicitation card blocked (exit 4), real paseo never runs permit.
    p = sw.run("permit", "allow", B, "elicitation:call_195963202998480703:6", env={"PASEO_AGENT_ID": A})
    assert p.returncode == 4
    assert "elicitation" in p.stderr.lower()
    assert not any(c[:1] == ["permit"] for c in sw.calls())

    # Top-level peer non-elicitation tool approval blocked (exit 4).
    p2 = sw.run("permit", "allow", B, "tool-req-1", env={"PASEO_AGENT_ID": A})
    assert p2.returncode == 4
    assert "not the verified parent/lead owner" in p2.stderr
    assert not any(c[:1] == ["permit"] for c in sw.calls())

    # --all blocked for agent.
    p3 = sw.run("permit", "allow", B, "--all", env={"PASEO_AGENT_ID": A})
    assert p3.returncode == 4
    assert "--all" in p3.stderr

    # Read-only permit ls passes through for agent.
    p_ls = sw.run("permit", "ls", "--json", env={"PASEO_AGENT_ID": A})
    assert p_ls.returncode == 0
    assert ["permit", "ls", "--json"] in sw.calls()


def test_shim_allows_owned_child_tool_permit_and_pops_override_env(sw):  # noqa: F811
    sw.live(**{A: {"Archived": False, "ParentAgentId": None}, B: {"Archived": False, "ParentAgentId": A}})

    p = sw.run("permit", "allow", B, "tool-req-42", env={"PASEO_AGENT_ID": A})
    assert p.returncode == 0
    assert ["permit", "allow", B, "tool-req-42"] in sw.calls()

    # Non-agent operator shell passes through even on elicitation.
    p_op = sw.run("permit", "allow", STRANGER, "elicitation:call_1:2")
    assert p_op.returncode == 0
    assert ["permit", "allow", STRANGER, "elicitation:call_1:2"] in sw.calls()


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
    hook_env = {**sw.env, "PATH": f"{sw.bindir}:{os.environ['PATH']}", "PASEO_AGENT_ID": A, "ADE_PASEO_TRANSPORT": "cli"}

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


def test_hook_denies_bash_paseo_permit_elicitation(sw):  # noqa: F811
    sw.live(**{A: False, B: False})
    hook_env = {**sw.env, "PATH": f"{sw.bindir}:{os.environ['PATH']}", "PASEO_AGENT_ID": A, "ADE_PASEO_TRANSPORT": "cli"}

    out = _run_hook(hook_env, "Bash", {"command": f"paseo permit allow {B} elicitation:call_9:1"})
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "elicitation" in out["hookSpecificOutput"]["permissionDecisionReason"].lower()

    # Non-elicitation owned child allowed through hook (both MCP and Bash).
    sw.live(**{A: {"Archived": False, "ParentAgentId": None}, B: {"Archived": False, "ParentAgentId": A}})
    out_ok = _run_hook(
        hook_env,
        "mcp__paseo__respond_to_permission",
        {"agentId": B, "requestId": "tool-req-55", "response": {"behavior": "allow"}},
    )
    assert out_ok is None
    out_bash_ok = _run_hook(hook_env, "Bash", {"command": f"paseo permit allow {B} tool-req-55"})
    assert out_bash_ok is None
