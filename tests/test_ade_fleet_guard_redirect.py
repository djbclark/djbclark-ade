"""Phase 2D send-guard cross-host redirect & transferring fence tests (`docs/fleet-load-distribution.md` §XII.E.3).

Covers Phase 2D verification gates:
- Gate 3: external `paseo send` to a predecessor mid-handoff (`state == "transferring"`) is refused (`exit 4`)
  over both local and `--host` remote sends, never waking the predecessor.
- Gate 5: cross-host redirect rewrites both `--host <target_server_id>` (injects when remote & absent, replaces
  existing `--host`, strips `--host` when redirected back to local) and `<agent_id>`, while still refusing
  `--behavior steer|interrupt`, self-redirect, and invalid `target_server_id`.
- Fail-closed successor verification before redirecting: archived, unknown, or unreachable successors on the
  target daemon are refused (`exit 4`) so redirects can never un-archive a dead successor.
- Fail-closed behavior on unexpected guard errors and chained local -> cross-host succession.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))

import ade_send_guard as guard  # noqa: E402
from test_ade_lead_succession import A, B, C, write_link  # noqa: E402
from test_ade_paseo_guard import HELPER, sw  # noqa: E402,F401
from test_archived_send_guard import world  # noqa: E402,F401

REMOTE_AWARE_FAKE = """#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"argv": a}) + "\\n")
host = None
rest = list(a)
if len(rest) >= 2 and rest[0] == "--host":
    host = rest[1]
    rest = rest[2:]
elif rest and rest[0].startswith("--host="):
    host = rest[0].split("=", 1)[1]
    rest = rest[1:]
unreachable = {h for h in os.environ.get("FAKE_UNREACHABLE_HOSTS", "").split(",") if h}
if rest[:2] == ["agent", "inspect"]:
    if host and host in unreachable:
        sys.stderr.write(f"dial {host}: connection refused\\n")
        sys.exit(1)
    agents = json.load(open(os.environ["FAKE_AGENTS"]))
    hit = [k for k in agents if k == rest[2]] or [k for k in agents if k.startswith(rest[2])]
    if len(hit) == 1:
        v = agents[hit[0]]
        print(json.dumps({"Id": hit[0], "ParentAgentId": None, **(v if isinstance(v, dict) else {"Archived": v})}))
        sys.exit(0)
    sys.stderr.write("Agent not found: %s\\n" % rest[2:3])
    sys.exit(1)
print("real paseo ran: " + " ".join(a))
sys.exit(0)
"""


def _load_guard_helper():
    loader = importlib.machinery.SourceFileLoader("ade_paseo_guard_phase2d", str(HELPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeLeadCoordServer:
    """Minimal AF_UNIX NDJSON server answering `fleet lead list` for end-to-end shim tests."""

    def __init__(self, sock_path: Path, leads: list[dict]):
        self.sock_path = sock_path
        self.leads = leads
        self.calls: list[dict] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            sock_path.unlink()
        self._sock.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                req = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
                self.calls.append(req)
                if req.get("command") == "fleet lead list":
                    resp = {"ok": True, "result": {"leads": [{"record": r} for r in self.leads]}}
                else:
                    resp = {"ok": False, "error": {"code": "UNKNOWN_COMMAND"}}
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        self.sock_path.unlink(missing_ok=True)


@pytest.fixture
def rsw(sw):  # noqa: F811
    """`sw` with a `--host`-aware fake paseo supporting remote `agent inspect` and simulated host outages."""
    p = sw.bindir / "paseo"
    p.write_text(REMOTE_AWARE_FAKE)
    p.chmod(0o755)
    return sw


@pytest.fixture
def lead_sock():
    servers: list[FakeLeadCoordServer] = []
    # Use /tmp so the AF_UNIX path stays well below macOS's 104-byte sun_path limit.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ade-p2d-") as sock_dir:
        base = Path(sock_dir)

        def start(leads: list[dict]) -> Path:
            sock_path = base / f"c{len(servers)}.sock"
            srv = FakeLeadCoordServer(sock_path, leads)
            servers.append(srv)
            return sock_path

        try:
            yield start
        finally:
            for srv in servers:
                srv.close()


# --- Unit tests: rewrite_host_flag -----------------------------------------------------------------------------------


def test_rewrite_host_flag_injects_replaces_strips_and_respects_boundaries():
    helper = _load_guard_helper()

    # Remote redirect with no existing --host injects at front.
    assert helper.rewrite_host_flag(["send", B, "hi"], "srv_VPS", local_server_id="srv_MAC") == [
        "--host",
        "srv_VPS",
        "send",
        B,
        "hi",
    ]
    # Replaces existing --host and collapses duplicates.
    assert helper.rewrite_host_flag(
        ["--host", "srv_OLD", "send", "--host=srv_OLD2", B, "hi"],
        "srv_VPS",
        local_server_id="srv_MAC",
    ) == ["--host", "srv_VPS", "send", B, "hi"]
    # Strips --host when redirected back to local daemon.
    assert helper.rewrite_host_flag(
        ["--host", "srv_VPS", "send", "--host=srv_OTHER", B, "hi"],
        "srv_MAC",
        local_server_id="srv_MAC",
    ) == ["send", B, "hi"]
    # Never rewrites operands of value flags or tokens after `--`.
    assert helper.rewrite_host_flag(
        ["send", "--prompt", "--host", "--", B, "--host", "literal"],
        "srv_VPS",
        local_server_id="srv_MAC",
    ) == ["--host", "srv_VPS", "send", "--prompt", "--host", "--", B, "--host", "literal"]
    # Rejects unsafe/option-shaped server_id.
    with pytest.raises(ValueError, match="unsafe target_server_id"):
        helper.rewrite_host_flag(["send", B, "hi"], "--evil", local_server_id="srv_MAC")


# --- Unit tests: ade_send_guard fleet lead fence & chaining ----------------------------------------------------------


def test_decision_as_dict_only_emits_target_server_id_when_set():
    assert "target_server_id" not in guard.Decision(guard.PASS, A).as_dict()
    assert guard.Decision(guard.REDIRECT, B, "moved", target_server_id="srv_VPS").as_dict() == {
        "action": "redirect",
        "target": B,
        "reason": "moved",
        "target_server_id": "srv_VPS",
    }


def test_check_fleet_lead_fence_transferring_and_active_redirect():
    transferring = [
        {
            "repo": "djbclark-ade",
            "epoch": 3,
            "state": "transferring",
            "owner": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
            "candidate": {"host": "vps-hub", "server_id": "srv_VPS", "attempt_id": "att-1"},
            "predecessor": {"host": "mac", "server_id": "srv_MAC", "agent_id": C},
        }
    ]
    d_owner = guard._check_fleet_lead_fence(A, fleet_leads=transferring)
    assert d_owner is not None and d_owner.action == guard.REFUSE and "transferring" in d_owner.reason
    d_pred = guard._check_fleet_lead_fence(C, fleet_leads=transferring)
    assert d_pred is not None and d_pred.action == guard.REFUSE and "transferring" in d_pred.reason

    active = [
        {
            "repo": "djbclark-ade",
            "epoch": 4,
            "state": "active",
            "owner": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": B},
            "candidate": None,
            "predecessor": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
        }
    ]
    d_redir = guard._check_fleet_lead_fence(A, fleet_leads=active)
    assert d_redir is not None
    assert d_redir.action == guard.REDIRECT
    assert d_redir.target == B
    assert d_redir.target_server_id == "srv_VPS"


def test_local_handoff_chained_to_cross_host_fleet_lead_redirects_to_final_host(rsw, lead_sock):
    # Local handoff A -> B, then cross-host handoff B -> C (live on srv_VPS).
    write_link(rsw.state, rsw.home, A, B)
    rsw.live(**{A: True, B: False, C: False})
    sock_path = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 2,
                "state": "active",
                "owner": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": C},
                "candidate": None,
                "predecessor": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": B},
            }
        ]
    )
    p = rsw.run(
        "send",
        A,
        "chained hello",
        env={"ADE_FLEET_COORD_SOCK": str(sock_path), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"},
    )
    assert p.returncode == 0
    assert rsw.sends() == [["--host", "srv_VPS", "send", C, "chained hello"]]


# --- End-to-end shim tests (Phase 2D Gates 3 & 5) --------------------------------------------------------------------


def test_gate3_external_send_to_transferring_lead_refused_local_and_remote(rsw, lead_sock):
    rsw.live(**{A: False})
    sock_path = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 5,
                "state": "transferring",
                "owner": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
                "candidate": {"host": "vps-hub", "server_id": "srv_VPS", "attempt_id": "att-5"},
                "predecessor": None,
            }
        ]
    )
    env = {"ADE_FLEET_COORD_SOCK": str(sock_path), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"}
    # Local send to transferring lead (both full UUID and prefix) is refused with exit 4.
    for argv in (["send", A, "wake up"], ["send", A[:8], "wake up"]):
        rsw.log.unlink(missing_ok=True)
        p = rsw.run(*argv, env=env)
        assert p.returncode == guard.EXIT_REFUSED
        assert "transferring" in p.stderr
        assert rsw.sends() == []

    # Remote `--host` send to transferring lead is also refused with exit 4.
    rsw.log.unlink(missing_ok=True)
    p_remote = rsw.run("--host", "srv_BIGMAC", "send", A, "wake up", env=env)
    assert p_remote.returncode == guard.EXIT_REFUSED
    assert "transferring" in p_remote.stderr
    assert rsw.sends() == []


def test_gate5_cross_host_redirect_rewrites_host_and_target_both_directions(rsw, lead_sock):
    rsw.live(**{A: True, B: False})
    sock_remote = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 6,
                "state": "active",
                "owner": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": B},
                "candidate": None,
                "predecessor": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
            }
        ]
    )
    env = {"ADE_FLEET_COORD_SOCK": str(sock_remote), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"}

    # 1. Local send to A injects `--host srv_VPS` and rewrites A -> B.
    p1 = rsw.run("send", "--no-wait", A, "hello remote", env=env)
    assert p1.returncode == 0
    assert rsw.sends() == [["--host", "srv_VPS", "send", "--no-wait", B, "hello remote"]]
    assert f"replaced by {B} on srv_VPS" in p1.stderr

    # 2. Remote send targeting old host replaces `--host` and rewrites A -> B.
    rsw.log.unlink(missing_ok=True)
    p2 = rsw.run("--host", "srv_OLD", "send", A, "hello again", env=env)
    assert p2.returncode == 0
    assert rsw.sends() == [["--host", "srv_VPS", "send", B, "hello again"]]

    # 3. Redirect back to local host strips `--host` and rewrites B -> A (A live locally).
    rsw.live(**{A: False, B: True})
    sock_local = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 7,
                "state": "active",
                "owner": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
                "candidate": None,
                "predecessor": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": B},
            }
        ]
    )
    rsw.log.unlink(missing_ok=True)
    p3 = rsw.run(
        "send",
        "--host=srv_VPS",
        B,
        "welcome home",
        env={"ADE_FLEET_COORD_SOCK": str(sock_local), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"},
    )
    assert p3.returncode == 0
    assert rsw.sends() == [["send", A, "welcome home"]]


def test_cross_host_redirect_refuses_archived_unknown_and_unreachable_successor(rsw, lead_sock):
    """Codex P1 guard: redirecting to an archived, unknown, or unreachable fleet successor fails closed (exit 4)."""
    sock_remote = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 10,
                "state": "active",
                "owner": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": B},
                "candidate": None,
                "predecessor": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
            }
        ]
    )
    env = {"ADE_FLEET_COORD_SOCK": str(sock_remote), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"}

    # 1. Remote successor B is archived -> MUST REFUSE (never un-archive B)!
    rsw.live(**{A: True, B: True})
    p_arch = rsw.run("send", A, "do not wake archived successor", env=env)
    assert p_arch.returncode == guard.EXIT_REFUSED
    assert "archived" in p_arch.stderr
    assert rsw.sends() == []

    # 2. Remote daemon srv_VPS is unreachable -> MUST REFUSE fail-closed!
    rsw.live(**{A: True, B: False})
    rsw.log.unlink(missing_ok=True)
    p_unreach = rsw.run("send", A, "remote down", env={**env, "FAKE_UNREACHABLE_HOSTS": "srv_VPS"})
    assert p_unreach.returncode == guard.EXIT_REFUSED
    assert "cannot verify fleet redirect successor" in p_unreach.stderr
    assert rsw.sends() == []

    # 3. Remote successor B is unknown on srv_VPS -> MUST REFUSE fail-closed!
    rsw.live(**{A: True})
    rsw.log.unlink(missing_ok=True)
    p_unk = rsw.run("send", A, "missing successor", env=env)
    assert p_unk.returncode == guard.EXIT_REFUSED
    assert "unknown" in p_unk.stderr
    assert rsw.sends() == []

    # 4. Local successor (redirected back to local srv_BIGMAC) is archived -> MUST REFUSE!
    rsw.live(**{A: True, B: True})
    sock_local = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 11,
                "state": "active",
                "owner": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
                "candidate": None,
                "predecessor": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": B},
            }
        ]
    )
    rsw.log.unlink(missing_ok=True)
    p_loc_arch = rsw.run(
        "--host",
        "srv_VPS",
        "send",
        B,
        "do not wake archived local successor",
        env={"ADE_FLEET_COORD_SOCK": str(sock_local), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"},
    )
    assert p_loc_arch.returncode == guard.EXIT_REFUSED
    assert "archived" in p_loc_arch.stderr
    assert rsw.sends() == []


def test_cross_host_redirect_refuses_control_self_redirect_and_invalid_server_id(rsw, lead_sock):
    rsw.live(**{A: True, B: False})
    sock_ok = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 8,
                "state": "active",
                "owner": {"host": "vps-hub", "server_id": "srv_VPS", "agent_id": B},
                "candidate": None,
                "predecessor": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
            }
        ]
    )
    env = {"ADE_FLEET_COORD_SOCK": str(sock_ok), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"}

    # Control behavior (`--behavior steer`) refused on cross-host redirect.
    p_ctl = rsw.run("send", "--behavior", "steer", A, "hold", env=env)
    assert p_ctl.returncode == guard.EXIT_REFUSED and rsw.sends() == []

    # Self-redirect refused when caller IS the successor.
    p_self = rsw.run("send", A, "loop", env={**env, guard.SENDER_ENV: B})
    assert p_self.returncode == guard.EXIT_REFUSED and rsw.sends() == []

    # Invalid/option-shaped server_id refused fail-closed.
    sock_bad = lead_sock(
        [
            {
                "repo": "djbclark-ade",
                "epoch": 9,
                "state": "active",
                "owner": {"host": "vps-hub", "server_id": "--evil", "agent_id": B},
                "candidate": None,
                "predecessor": {"host": "bigmac", "server_id": "srv_BIGMAC", "agent_id": A},
            }
        ]
    )
    p_bad = rsw.run(
        "send",
        A,
        "hi",
        env={"ADE_FLEET_COORD_SOCK": str(sock_bad), "ADE_LOCAL_SERVER_ID": "srv_BIGMAC"},
    )
    assert p_bad.returncode == guard.EXIT_REFUSED
    assert "invalid cross-host target_server_id" in p_bad.stderr
    assert rsw.sends() == []

    # ADE_FLEET_DISABLE_LEADS=1 disables coord.sock lead lookup cleanly.
    rsw.live(**{A: False})
    p_dis = rsw.run("send", A, "local pass", env={**env, "ADE_FLEET_DISABLE_LEADS": "1"})
    assert p_dis.returncode == 0 and rsw.sends() == [["send", A, "local pass"]]
