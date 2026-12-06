"""Tests for Phase 0 item-24 signing core (bin/ade_sign.py, lib/ade-sign/, bin/ade-sign-*)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "item24"
SCHEMAS_DIR = REPO_ROOT / "config" / "schemas"

sys.path.insert(0, str(BIN_DIR))
import ade_sign  # noqa: E402


def _make_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["ADE_SIGN_KEYS_TOML"] = str(tmp_path / "sign-keys.toml")
    env["ADE_SIGN_SESSION_KEYS_DB"] = str(tmp_path / "session-keys.sqlite")
    env["ADE_SIGN_REPLAY_DB"] = str(tmp_path / "replay.sqlite")
    env["ADE_SIGN_AUDIT_LOG"] = str(tmp_path / "verify.jsonl")
    if extra:
        env.update(extra)
    return env


def test_jcs_vectors_python_and_node_parity() -> None:
    vectors = json.loads((FIXTURES_DIR / "canonical-jcs-vectors.json").read_text(encoding="utf-8"))
    for case in vectors["valid"]:
        py_val = ade_sign.parse_strict_json(case["raw"])
        py_canon = ade_sign.canonicalize_jcs(py_val)
        assert py_canon == case["canonical"], case["name"]

        node_res = ade_sign._run_node_core("canonicalize", case["raw"])
        assert node_res["canonical"] == case["canonical"], case["name"]
        assert node_res["digest"] == ade_sign.sha256_digest(py_canon), case["name"]

    for case in vectors["invalid"]:
        with pytest.raises(ade_sign.SignError):
            ade_sign.parse_strict_json(case["raw"])
        with pytest.raises(ade_sign.SignError):
            ade_sign._run_node_core("canonicalize", case["raw"])


def test_schemas_and_unsigned_golden_fixtures_are_valid_json() -> None:
    msg_schema = json.loads((SCHEMAS_DIR / "signed-agent-message.v1.schema.json").read_text(encoding="utf-8"))
    appr_schema = json.loads((SCHEMAS_DIR / "operator-approval.v1.schema.json").read_text(encoding="utf-8"))
    assert msg_schema["properties"]["type"]["const"] == "ade-agent-message"
    assert appr_schema["properties"]["type"]["const"] == "ade-operator-approval"

    msg_fix = ade_sign.parse_strict_json((FIXTURES_DIR / "unsigned-message.v1.json").read_text(encoding="utf-8"))
    assert msg_fix["type"] == "ade-agent-message"
    assert msg_fix["v"] == 1
    assert "sig" not in msg_fix

    appr_fix = ade_sign.parse_strict_json((FIXTURES_DIR / "unsigned-approval.v1.json").read_text(encoding="utf-8"))
    assert appr_fix["unsigned_assertion"]["type"] == "ade-operator-approval"
    assert "sig" not in appr_fix["unsigned_assertion"]


def test_message_sign_verify_and_all_failure_classes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1796565600  # 2026-12-06T14:00:00Z
    static_path = tmp_path / "sign-keys.toml"
    session_db = tmp_path / "session-keys.sqlite"
    replay_db = tmp_path / "replay.sqlite"
    audit_log = tmp_path / "verify.jsonl"

    kp = ade_sign.generate_keypair()
    ade_sign.add_key(
        key_id="cloud-sess-1",
        owner_type="agent",
        owner_id="cloud:cursor:sess-1",
        provenance="cloud",
        public_key=kp["public_key_pem"],
        expires=ade_sign.format_utc(now + 86400),
        store="session",
        static_path=static_path,
        session_db=session_db,
        now_epoch=now,
    )
    monkeypatch.setenv("ADE_SIGN_PRIVATE_KEY_PEM", kp["private_key_pem"])

    secret_marker = "TOP-SECRET-PAYLOAD-NEVER-LOGGED-99182"
    raw_in = json.dumps(
        {
            "to": {"id": "lead:djbclark-ade", "inbox": "ade.cloud.in.sess-1.msg"},
            "kind": "report",
            "nonce": "msg-20261206-report-01",
            "payload": {"status": "done", "note": secret_marker},
        }
    )
    signed = ade_sign.sign_message(
        raw_in,
        key_id="cloud-sess-1",
        exp_seconds=43200,  # 12h report window for overnight sleeping Mac
        static_path=static_path,
        session_db=session_db,
        now_epoch=now,
    )

    # 1. version failure (including bool True == 1 Python trap)
    bad_ver = dict(signed, v=True)
    ok, res = ade_sign.verify_message(
        json.dumps(bad_ver), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "version"
    assert secret_marker not in json.dumps(res)

    # 2. alg failure
    bad_alg = dict(signed, alg="none")
    ok, res = ade_sign.verify_message(
        json.dumps(bad_alg), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "alg"

    # 3. provenance forgery failure (FM-5 Step 3b: cloud key claiming operator)
    forged_prov = dict(signed, provenance="operator")
    ok, res = ade_sign.verify_message(
        json.dumps(forged_prov), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "provenance"

    forged_owner = dict(signed, **{"from": {"type": "agent", "id": "other-agent", "key_id": "cloud-sess-1"}})
    ok, res = ade_sign.verify_message(
        json.dumps(forged_owner), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "provenance"

    # 4. expiry failure (live kind > 3600s rejected; expired beyond skew rejected)
    bad_window = dict(signed, kind="live")
    ok, res = ade_sign.verify_message(
        json.dumps(bad_window), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "expiry"

    ok, res = ade_sign.verify_message(
        json.dumps(signed),
        static_path=static_path,
        session_db=session_db,
        replay_db=replay_db,
        audit_log=audit_log,
        now_epoch=now + 43200 + 61,
    )
    assert not ok and res["failure_class"] == "expiry"

    # 5. hash failure (tampered payload)
    bad_hash = dict(signed, payload={"status": "tampered", "note": secret_marker})
    ok, res = ade_sign.verify_message(
        json.dumps(bad_hash), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "hash"
    assert secret_marker not in json.dumps(res)

    # 6. signature failure (tampered target) MUST NOT poison nonce
    bad_sig = dict(signed, to={"id": "lead:other-repo"})
    ok, res = ade_sign.verify_message(
        json.dumps(bad_sig), static_path=static_path, session_db=session_db, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "signature"

    # 7. legitimate envelope succeeds after 7 hours of laptop sleep (12h report window)
    ok, res = ade_sign.verify_message(
        json.dumps(signed),
        static_path=static_path,
        session_db=session_db,
        replay_db=replay_db,
        audit_log=audit_log,
        now_epoch=now + 7 * 3600,
    )
    assert ok is True
    assert res["provenance"] == "cloud"
    assert res["operator_approval"] is False
    assert res["payload"]["note"] == secret_marker

    # 8. replay of identical envelope fails closed
    ok, res = ade_sign.verify_message(
        json.dumps(signed),
        static_path=static_path,
        session_db=session_db,
        replay_db=replay_db,
        audit_log=audit_log,
        now_epoch=now + 7 * 3600 + 5,
    )
    assert not ok and res["failure_class"] == "replay"
    assert secret_marker not in json.dumps(res)

    # 9. key revocation fails closed on a fresh message
    ade_sign.revoke_key("cloud-sess-1", static_path=static_path, session_db=session_db)
    ok, res = ade_sign.verify_message(
        json.dumps(signed),
        receiver_scope="other-scope",
        static_path=static_path,
        session_db=session_db,
        replay_db=replay_db,
        audit_log=audit_log,
        now_epoch=now,
    )
    assert not ok and res["failure_class"] == "key"

    # Audit log must never contain payload text
    audit_text = audit_log.read_text(encoding="utf-8")
    assert secret_marker not in audit_text
    assert len(audit_text.strip().splitlines()) >= 9


def test_session_registry_hard_refuses_operator_keys(tmp_path: Path) -> None:
    now = 1796565600
    kp = ade_sign.generate_keypair()
    with pytest.raises(ade_sign.SignError) as exc_info:
        ade_sign.add_key(
            key_id="op-sneaky",
            owner_type="operator",
            owner_id="djbclark",
            provenance="operator",
            public_key=kp["public_key_pem"],
            expires=ade_sign.format_utc(now + 86400),
            store="session",
            static_path=tmp_path / "sign-keys.toml",
            session_db=tmp_path / "session-keys.sqlite",
            now_epoch=now,
        )
    assert exc_info.value.failure_class == "key"

    # Even if someone tampers with session-keys.sqlite directly, CHECK constraint blocks it
    db = tmp_path / "session-keys.sqlite"
    conn = ade_sign._open_session_keys_db(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO session_keys VALUES (?, ?, 'operator', 'djbclark', 'operator', ?, ?, 0)",
                ("op-raw", kp["public_key_pem"], ade_sign.format_utc(now), ade_sign.format_utc(now + 3600)),
            )
    finally:
        conn.close()


def test_operator_approval_domain_separation_and_concurrent_single_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1796565600
    static_path = tmp_path / "sign-keys.toml"
    replay_db = tmp_path / "replay.sqlite"
    audit_log = tmp_path / "verify.jsonl"

    op_kp = ade_sign.generate_keypair()
    ade_sign.add_key(
        key_id="op-2026",
        owner_type="operator",
        owner_id="djbclark",
        provenance="operator",
        public_key=op_kp["public_key_pem"],
        expires=ade_sign.format_utc(now + 86400 * 30),
        store="static",
        static_path=static_path,
        session_db=tmp_path / "session-keys.sqlite",
        now_epoch=now,
    )
    monkeypatch.setenv("ADE_OPERATOR_APPROVAL_PRIVATE_KEY_PEM", op_kp["private_key_pem"])

    action = {"action_type": "pr-merge", "repo": "djbclark/djbclark-ade", "pr": 1351, "head_sha": "a" * 40}
    raw_action = json.dumps(action)
    assertion = ade_sign.sign_approval(
        raw_action,
        key_id="op-2026",
        exp_seconds=300,
        static_path=static_path,
        now_epoch=now,
    )

    # Wrong action digest fails closed without spending the approval
    tampered_action = json.dumps(dict(action, pr=9999))
    ok, res = ade_sign.check_approval(
        json.dumps(assertion), tampered_action, static_path=static_path, replay_db=replay_db, audit_log=audit_log, now_epoch=now
    )
    assert not ok and res["failure_class"] == "hash"

    # Concurrent check_approval calls: exactly one wins, the other fails with replay
    def _attempt(_: int) -> tuple[bool, dict]:
        return ade_sign.check_approval(
            json.dumps(assertion),
            raw_action,
            static_path=static_path,
            replay_db=replay_db,
            audit_log=audit_log,
            now_epoch=now,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_attempt, range(4)))
    wins = [r for ok_flag, r in results if ok_flag]
    losses = [r for ok_flag, r in results if not ok_flag]
    assert len(wins) == 1
    assert len(losses) == 3
    assert all(r["failure_class"] == "replay" for r in losses)


def test_cli_end_to_end_keyless_refusal_and_roundtrip(tmp_path: Path) -> None:
    env = _make_env(tmp_path)

    # Keyless refusal: cloud profile can install binary with no keys present
    r = subprocess.run(
        [str(BIN_DIR / "ade-sign-message"), "--key-id", "missing-key"],
        input=json.dumps({"to": {"id": "lead"}, "payload": "hi"}),
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 1
    assert json.loads(r.stdout)["failure_class"] == "key"

    # Keygen writes 0600 files without printing private key
    priv = tmp_path / "agent.key.pem"
    pub = tmp_path / "agent.pub.pem"
    r = subprocess.run(
        [str(BIN_DIR / "ade-sign-keys"), "keygen", "--private-out", str(priv), "--public-out", str(pub)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "PRIVATE KEY" not in r.stdout
    assert (priv.stat().st_mode & 0o777) == 0o600

    # Static add refuses without --confirm and refuses private key files
    r_noconf = subprocess.run(
        [
            str(BIN_DIR / "ade-sign-keys"),
            "add",
            "--key-id",
            "op-1",
            "--from-id",
            "djbclark",
            "--provenance",
            "operator",
            "--pubkey-file",
            str(pub),
            "--expires",
            "2027-01-01T00:00:00Z",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_noconf.returncode == 2

    r_priv = subprocess.run(
        [
            str(BIN_DIR / "ade-sign-keys"),
            "add",
            "--key-id",
            "op-1",
            "--from-id",
            "djbclark",
            "--provenance",
            "operator",
            "--pubkey-file",
            str(priv),
            "--expires",
            "2027-01-01T00:00:00Z",
            "--confirm",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_priv.returncode == 1

    # Register cloud session key, sign via --private-key-file, verify, and confirm replay blocks
    r_add = subprocess.run(
        [
            str(BIN_DIR / "ade-sign-keys"),
            "add",
            "--key-id",
            "cloud-cli-1",
            "--from-id",
            "cloud:jules:sess-9",
            "--provenance",
            "cloud",
            "--pubkey-file",
            str(pub),
            "--expires",
            "2027-01-01T00:00:00Z",
            "--store",
            "session",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_add.returncode == 0

    r_sign = subprocess.run(
        [
            str(BIN_DIR / "ade-sign-message"),
            "--key-id",
            "cloud-cli-1",
            "--private-key-file",
            str(priv),
            "--kind",
            "live",
            "--exp",
            "600",
        ],
        input=json.dumps({"to": {"id": "lead:djbclark-ade"}, "payload": {"msg": "ping"}}),
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_sign.returncode == 0
    signed_json = r_sign.stdout

    r_ver1 = subprocess.run(
        [str(BIN_DIR / "ade-verify-message"), "--receiver-scope", "lead:djbclark-ade"],
        input=signed_json,
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_ver1.returncode == 0
    assert json.loads(r_ver1.stdout)["payload"] == {"msg": "ping"}

    r_ver2 = subprocess.run(
        [str(BIN_DIR / "ade-verify-message"), "--receiver-scope", "lead:djbclark-ade"],
        input=signed_json,
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_ver2.returncode == 1
    assert json.loads(r_ver2.stdout)["failure_class"] == "replay"
