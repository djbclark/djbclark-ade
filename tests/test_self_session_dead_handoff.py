"""Regression tests for ADE-DEAD-HANDOFF-RECORD (2026-11-30):
1. `accept` tolerates fast-forward HEAD ancestry (matching `finish`), recording `accepted_head` and
   `head_advanced`, while failing closed on rewind/rebase/git errors/repo-flip.
2. `reconcile` marks unacknowledged `awaiting-ack` records whose successor is archived or missing as
   `successor-archived` and restores `HANDING OFF ...` title; `handoff` cleanly supersedes either
   `successor-archived` or live-detected dead `awaiting-ack` records (including keeper 949b64e5's shape).
3. Retire-last guidance is present in the successor prompt and docs.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))

import ade_self_session as ss  # noqa: E402
from test_self_session import (  # noqa: F401,E402
    HEAD,
    OTHER,
    PRED,
    SUCC,
    accept,
    isolated_claims,
    isolated_net_resume_plist,
    isolated_quota,
    isolated_supervisor,
    setup,
    start,
)

NEW_HEAD = "b" * 40
OTHER_HEAD = "c" * 40


def test_accept_tolerates_fast_forward_with_recorded_head_in_ack_and_finishes(setup):
    service, native, record, path = start(setup)
    native.head = NEW_HEAD
    native.ancestor_rc = 0
    native.git_log = "bbbbbbb ledger update\naaaaaaa earlier\n"
    saw = []
    service.progress = saw.append

    # Standard ack carries record['head']; live HEAD has fast-forwarded to NEW_HEAD.
    done_accept = accept(service, record, path)
    assert done_accept["status"] == "acknowledged"
    assert done_accept["head"] == HEAD  # immutable creation head
    assert done_accept["accepted_head"] == NEW_HEAD
    assert done_accept["head_advanced"] == {
        "from": HEAD,
        "to": NEW_HEAD,
        "commits": ["bbbbbbb ledger update", "aaaaaaa earlier"],
        "more": False,
    }
    assert any("HEAD advanced 2 commit(s)" in m for m in saw)

    # finish completes cleanly on the same fast-forwarded HEAD.
    native.rows[PRED]["Status"] = "idle"
    done_finish = service.finish(path)
    assert done_finish["status"] == "archived"
    assert done_finish["head"] == HEAD
    assert done_finish["accepted_head"] == NEW_HEAD


def test_accept_also_accepts_fast_forwarded_head_in_ack_receipt(setup):
    service, native, record, path = start(setup)
    native.head = NEW_HEAD
    native.ancestor_rc = 0
    native.git_log = "bbbbbbb ledger update\n"

    service.env["PASEO_AGENT_ID"] = record["successor"]
    ack_path = service.state / "ack-ff.json"
    ack_path.write_text(json.dumps({
        "token": record["token"],
        "checkpoint_sha256": record["checkpoint_sha256"],
        "head": NEW_HEAD,
        "next_action": "continue keeper loop at new head",
    }))
    done = service.accept(path, ack_path)
    assert done["status"] == "acknowledged"
    assert done["accepted_head"] == NEW_HEAD
    assert done["ack"]["head"] == NEW_HEAD


def test_accept_rejects_unrelated_head_in_ack_even_on_fast_forward(setup):
    service, native, record, path = start(setup)
    native.head = NEW_HEAD
    native.ancestor_rc = 0
    service.env["PASEO_AGENT_ID"] = record["successor"]
    ack_path = service.state / "ack-bad-head.json"
    ack_path.write_text(json.dumps({
        "token": record["token"],
        "checkpoint_sha256": record["checkpoint_sha256"],
        "head": OTHER_HEAD,
        "next_action": "should fail",
    }))
    with pytest.raises(ss.SessionError, match="ack must attest"):
        service.accept(path, ack_path)


@pytest.mark.parametrize("rc", [1, 128, 2])
def test_accept_blocks_non_fast_forward_or_git_error(setup, rc):
    service, native, record, path = start(setup)
    native.head = NEW_HEAD
    native.ancestor_rc = rc
    with pytest.raises(ss.SessionError, match="checkpoint or HEAD changed.*not a fast-forward"):
        accept(service, record, path)
    saved = json.loads(path.read_text())
    assert saved["status"] == "awaiting-ack"
    assert "accepted_head" not in saved


@pytest.mark.parametrize("err", [OSError("no git"), subprocess.TimeoutExpired("git", 10)])
def test_accept_blocks_when_ancestry_check_cannot_run(setup, err):
    service, native, record, path = start(setup)
    native.head = NEW_HEAD
    native.ancestor_rc = err
    with pytest.raises(ss.SessionError, match="not a fast-forward"):
        accept(service, record, path)


def test_reconcile_marks_archived_unacknowledged_successor_and_restores_title(setup):
    service, native, checkpoint = setup
    native.rows[PRED]["Name"] = "Dann VPS 9 (keeper)"
    record = service.handoff(checkpoint, quiesced=True, requested_role="keeper", requested_reason="context pressure")
    path = Path(record["record"])
    assert record["status"] == "awaiting-ack"
    assert native.rows[PRED]["Name"] == "HANDING OFF Dann VPS 9 (keeper)"

    # Live successor: reconcile is a no-op.
    service.env["PASEO_AGENT_ID"] = PRED
    unchanged = service.reconcile(path)
    assert unchanged["status"] == "awaiting-ack"

    # Successor archives itself before accepting (keeper 949b64e5 live failure mode).
    native.rows[SUCC]["Archived"] = True
    native.rows[SUCC]["Status"] = "closed"
    native.rows[SUCC]["ArchivedAt"] = "2026-11-30T19:12:46.898Z"

    # Unauthorized caller cannot reconcile.
    service.env["PASEO_AGENT_ID"] = OTHER
    with pytest.raises(ss.SessionError, match="only predecessor"):
        service.reconcile(path)

    # Predecessor reconciles -> marked successor-archived, title restored.
    service.env["PASEO_AGENT_ID"] = PRED
    reconciled = service.reconcile(path)
    assert reconciled["status"] == "successor-archived"
    assert reconciled["abandoned_successor"]["successor"] == SUCC
    assert reconciled["abandoned_successor"]["cause"] == "successor-archived-before-ack"
    assert native.rows[PRED]["Name"] == "Dann VPS 9 (keeper)"

    # Unauthorized caller cannot replace the successor-archived record via handoff.
    service.env["PASEO_AGENT_ID"] = OTHER
    with pytest.raises(ss.SessionError, match="only predecessor"):
        service.handoff(checkpoint, quiesced=True, predecessor=PRED)

    # Next handoff cleanly supersedes the reconciled record and creates a fresh successor at NEW_HEAD.
    service.env["PASEO_AGENT_ID"] = PRED
    native.head = NEW_HEAD
    created_before = native.created
    new_rec = service.handoff(checkpoint, quiesced=True)
    assert native.created == created_before + 1
    assert new_rec["status"] == "awaiting-ack"
    assert new_rec["token"] != record["token"]
    assert new_rec["head"] == NEW_HEAD
    assert new_rec["identity"]["labels"]["ade.role"] == "keeper"
    assert new_rec["identity"]["title"] == "Dann VPS 9 (keeper)"
    assert new_rec["reason"] == "context pressure"
    assert len(new_rec["abandoned_attempts"]) == 1
    assert new_rec["abandoned_attempts"][0]["successor"] == SUCC
    assert new_rec["abandoned_attempts"][0]["token"] == record["token"]
    assert new_rec["abandoned_attempts"][0]["cause"] == "successor-archived-before-ack"


def test_handoff_stays_idempotent_without_paseo_probes_until_reconcile(setup, monkeypatch):
    """Fail-closed: transient Paseo daemon error raises in reconcile(strict=True); awaiting-ack handoff stays idempotent."""
    service, native, record, path = start(setup)
    service.env["PASEO_AGENT_ID"] = PRED
    monkeypatch.setattr(
        service,
        "inspect",
        lambda agent: (_ for _ in ()).throw(
            ss.NativeError("daemon timeout", {"op": "agent inspect", "code": None, "message": "daemon timeout", "rc": None, "stderr_tail": ""}, "unknown")
        ),
    )
    # reconcile raises (strict=True)
    with pytest.raises(ss.SessionError, match="daemon timeout"):
        service.reconcile(path)
    # handoff returns existing without making any Paseo inspect call
    calls_before = len(native.calls)
    same = service.handoff(Path(record["checkpoint"]), quiesced=True)
    assert same["token"] == record["token"]
    assert same["successor"] == SUCC
    assert len(native.calls) == calls_before


def test_reconcile_handles_missing_successor_agent_not_found(setup, monkeypatch):
    service, native, record, path = start(setup)
    service.env["PASEO_AGENT_ID"] = PRED
    real_inspect = service.inspect

    def missing_succ(agent):
        if agent == SUCC:
            raise ss.NativeError(
                "agent not found",
                {"op": "agent inspect", "code": "AGENT_NOT_FOUND", "message": "agent not found", "rc": 1, "stderr_tail": ""},
                "refused",
            )
        return real_inspect(agent)

    monkeypatch.setattr(service, "inspect", missing_succ)
    reconciled = service.reconcile(path)
    assert reconciled["status"] == "successor-archived"
    assert reconciled["abandoned_successor"]["cause"] == "successor-missing-before-ack"


def test_retire_last_guidance_present_in_prompt_and_docs(setup):
    service, native, record, _path = start(setup)
    run_call = next(argv for argv, _kw in native.calls if "agent" in argv and "run" in argv)
    prompt = run_call[-1]
    assert "Never archive yourself or the predecessor before accept" in prompt
    doc = (ROOT / "docs" / "self-session.md").read_text(encoding="utf-8")
    skill = (ROOT / "skills" / "self-handoff" / "SKILL.md").read_text(encoding="utf-8")
    assert "accepted_head" in doc and "successor-archived" in doc and "Retire last" in doc
    assert "never archive yourself or the predecessor before `accept`" in skill


def test_cli_exit_codes_for_successor_archived_reconcile_vs_status(setup, monkeypatch, capsys):
    """CLI `reconcile` exits 0 on `successor-archived` (action succeeded); `status` exits 1 (not healthy)."""
    import importlib.machinery
    import importlib.util

    service, native, record, path = start(setup)
    native.rows[SUCC]["Archived"] = True
    native.rows[SUCC]["Status"] = "closed"

    cli_path = ROOT / "bin" / "ade-self-session"
    loader = importlib.machinery.SourceFileLoader("ade_self_session_cli_test", str(cli_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    cli = importlib.util.module_from_spec(spec)
    loader.exec_module(cli)

    service.env["PASEO_AGENT_ID"] = PRED
    monkeypatch.setattr(cli, "Service", lambda *_a, **_kw: service)
    monkeypatch.setattr(sys, "argv", ["ade-self-session", "--state-dir", str(service.state), "--paseo-home", str(service.home), "reconcile", "--record", str(path)])
    rc_rec = cli.main()
    out_rec = capsys.readouterr()
    assert rc_rec == 0
    assert json.loads(out_rec.out)["status"] == "successor-archived"
    assert "re-run handoff" in out_rec.err

    monkeypatch.setattr(sys, "argv", ["ade-self-session", "--state-dir", str(service.state), "--paseo-home", str(service.home), "status", "--record", str(path)])
    rc_stat = cli.main()
    out_stat = capsys.readouterr()
    assert rc_stat == 1
    assert json.loads(out_stat.out)["status"] == "successor-archived"

    # Lead succession must NEVER redirect to a successor-archived record.
    import ade_lead_succession as als
    assert als.successor_of(PRED, state_dir=service.state, home=service.home) is None
