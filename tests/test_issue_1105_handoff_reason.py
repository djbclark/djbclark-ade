"""Regression tests for Issue #1105: top-level handoff `reason` field (distinct from `ack.next_action`),
validation, retry/creation-refused preservation, and docs/self-session.md coverage."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))

import ade_self_session as ss  # noqa: E402
from test_self_session import (  # noqa: F401,E402
    PRED,
    isolated_claims,
    isolated_net_resume_plist,
    isolated_quota,
    isolated_supervisor,
    setup as self_session_setup,
)


def test_handoff_records_top_level_reason_and_defaults_to_empty_string(self_session_setup):
    service, _native, checkpoint = self_session_setup
    rec = service.handoff(checkpoint, quiesced=True, requested_reason="context near limit after wave 7")
    assert rec["reason"] == "context near limit after wave 7"
    saved = json.loads(Path(rec["record"]).read_text(encoding="utf-8"))
    assert saved["reason"] == "context near limit after wave 7"

    # Duplicate handoff with a different explicit --reason must be refused.
    with pytest.raises(ss.SessionError, match="different requested reason"):
        service.handoff(checkpoint, quiesced=True, requested_reason="different motive")

    # Duplicate handoff with the same explicit --reason returns the existing record idempotently.
    same = service.handoff(checkpoint, quiesced=True, requested_reason="context near limit after wave 7")
    assert same["token"] == rec["token"]


def test_handoff_omitted_reason_writes_empty_top_level_key(self_session_setup):
    service, _native, checkpoint = self_session_setup
    rec = service.handoff(checkpoint, quiesced=True)
    assert "reason" in rec
    assert rec["reason"] == ""


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "line1\nline2",
        "has\x00nul",
        "csi\x9b31m",
        "bidi\u202espoof",
        "zwsp\u200bchar",
        "bom\ufeffmark",
        "surr\ud800gate",
        "x" * (ss.MESSAGE_LIMIT + 1),
    ],
)
def test_reason_ident_rejects_empty_multiline_control_or_oversized(bad):
    with pytest.raises(ss.SessionError):
        ss.reason_ident(bad)


def test_retry_and_creation_refused_preserve_requested_reason(self_session_setup, monkeypatch):
    service, native, checkpoint = self_session_setup
    service.planner = None
    native.providers = [
        {"provider": "claude", "status": "available", "enabled": True, "modes": "default, bypassPermissions"},
        {"provider": "pi", "status": "available", "enabled": True, "modes": ""},
    ]
    native.rows[PRED]["Provider"] = "pi"
    native.rows[PRED]["Model"] = "opencode-go-djbclark/deepseek-v4.1-flash"
    native.rows[PRED]["AvailableModes"] = []

    monkeypatch.setattr(
        service,
        "route_successor",
        lambda kind, excluded, cwd, *, role=None: (
            {"service": "clinepass", "model": "clinepass/cline-pass/deepseek-v4.1-flash"}
            if "go" in excluded
            else {"service": "go", "model": "opencode-go/deepseek-v4.1-flash"}
        ),
    )

    rec1 = service.handoff(checkpoint, quiesced=True, route_kind="code", requested_reason="pool headroom low")
    assert rec1["reason"] == "pool headroom low"
    rec_path = Path(rec1["record"])
    rec1["status"] = "first-turn-failed"
    rec1["first_turn_failure"] = "provider error"
    service.save(rec_path, rec1)
    native.rows[rec1["successor"]]["Status"] = "idle"
    native.rows[rec1["successor"]]["PendingPermissions"] = []

    rec2 = service.retry(rec_path)
    assert rec2["reason"] == "pool headroom low"


def test_creation_refused_replacement_preserves_requested_reason(self_session_setup):
    service, native, checkpoint = self_session_setup
    native.run_result = (1, "", json.dumps({"error": {"code": "INVALID_THINKING_OPTION", "message": "bad"}}))
    refused = service.handoff(checkpoint, quiesced=True, requested_reason="switch to fresh context")
    assert refused["status"] == "creation-refused"
    assert refused["reason"] == "switch to fresh context"

    native.run_result = None
    native.labelled = []
    replaced = service.handoff(checkpoint, quiesced=True)
    assert replaced["status"] == "awaiting-ack"
    assert replaced["reason"] == "switch to fresh context"


def test_docs_self_session_documents_reason_and_link_redirect():
    doc = (ROOT / "docs" / "self-session.md").read_text(encoding="utf-8")
    assert "[--reason TEXT]" in doc
    assert "ack.next_action" in doc and "predecessor's" in doc
    assert "ade_send_guard" in doc and "redirects sends" in doc
