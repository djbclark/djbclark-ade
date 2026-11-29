"""Unit tests for claude/hooks/handed_off_predecessor_guard.py."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "claude" / "hooks" / "handed_off_predecessor_guard.py"
SETTINGS_TMPL = ROOT / "agents" / "claude" / "settings.json.tmpl"

PRED = "11111111-1111-4111-8111-111111111111"
SUCC = "22222222-2222-4222-8222-222222222222"


def _run_hook(env_extra: dict[str, str], stdin: str = "{}") -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PASEO_AGENT_ID", "ADE_SELF_SESSION_STATE", "PASEO_HOME")}
    env.update(env_extra)
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, text=True, env=env, timeout=10)


def _write_record(state_dir: Path, home: Path, status: str = "acknowledged", **extra) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "kind": "handoff",
        "home": str(home.resolve()),
        "predecessor": PRED,
        "successor": SUCC,
        "status": status,
        "token": "tok-abc123",
    }
    rec.update(extra)
    p = state_dir / f"handoff-{PRED}.json"
    p.write_text(json.dumps(rec))
    return p


def test_warns_for_all_active_handoff_statuses(tmp_path: Path) -> None:
    home = tmp_path / "paseo"
    home.mkdir()
    state = tmp_path / "self-session"
    for status in ("awaiting-ack", "ack-pending-turn", "acknowledged", "archive-unknown", "archived"):
        _write_record(state, home, status=status)
        r = _run_hook({"PASEO_AGENT_ID": PRED, "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
        assert r.returncode == 0
        assert "[handed-off-predecessor-guard]" in r.stdout
        assert f"{SUCC[:7]} ({SUCC})" in r.stdout
        assert f"status={status}" in r.stdout


def test_silent_for_failed_or_aborted_handoff_statuses(tmp_path: Path) -> None:
    home = tmp_path / "paseo"
    home.mkdir()
    state = tmp_path / "self-session"
    for status in ("creation-refused", "creation-unknown", "aborted", "first-turn-failed", "retry-ready"):
        _write_record(state, home, status=status)
        r = _run_hook({"PASEO_AGENT_ID": PRED, "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
        assert r.returncode == 0
        assert r.stdout == ""


def test_silent_for_successor_or_different_home_or_unset_agent(tmp_path: Path) -> None:
    home = tmp_path / "paseo"
    other_home = tmp_path / "paseo-other"
    home.mkdir()
    other_home.mkdir()
    state = tmp_path / "self-session"
    _write_record(state, home, status="acknowledged")

    # Successor is not a handed-off predecessor.
    r_succ = _run_hook({"PASEO_AGENT_ID": SUCC, "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
    assert r_succ.returncode == 0 and r_succ.stdout == ""

    # Different daemon home is ignored.
    r_home = _run_hook({"PASEO_AGENT_ID": PRED, "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(other_home)})
    assert r_home.returncode == 0 and r_home.stdout == ""

    # Unset or non-UUID PASEO_AGENT_ID is ignored.
    r_unset = _run_hook({"ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
    assert r_unset.returncode == 0 and r_unset.stdout == ""
    r_bad = _run_hook({"PASEO_AGENT_ID": "../etc/passwd", "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
    assert r_bad.returncode == 0 and r_bad.stdout == ""


def test_refuses_symlink_and_fails_open_on_corrupt_json(tmp_path: Path) -> None:
    home = tmp_path / "paseo"
    home.mkdir()
    state = tmp_path / "self-session"
    state.mkdir()
    real = tmp_path / "real.json"
    real.write_text(json.dumps({
        "kind": "handoff", "home": str(home.resolve()), "predecessor": PRED,
        "successor": SUCC, "status": "acknowledged", "token": "t",
    }))
    link = state / f"handoff-{PRED}.json"
    link.symlink_to(real)
    r_sym = _run_hook({"PASEO_AGENT_ID": PRED, "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
    assert r_sym.returncode == 0 and r_sym.stdout == ""

    link.unlink()
    link.write_text("{not json")
    r_bad = _run_hook({"PASEO_AGENT_ID": PRED, "ADE_SELF_SESSION_STATE": str(state), "PASEO_HOME": str(home)})
    assert r_bad.returncode == 0 and r_bad.stdout == ""


def test_hook_is_wired_in_claude_settings_template() -> None:
    tmpl = json.loads(SETTINGS_TMPL.read_text())
    ups = tmpl["hooks"]["UserPromptSubmit"]
    cmds = [h["command"] for g in ups for h in g.get("hooks", [])]
    assert any("handed_off_predecessor_guard.py" in c for c in cmds)
