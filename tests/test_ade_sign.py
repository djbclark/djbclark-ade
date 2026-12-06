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


def _make_private_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    os.chmod(state, 0o700)
    env = os.environ.copy()
    env["ADE_SIGN_KEYS_TOML"] = str(state / "sign-keys.toml")
    env["ADE_SIGN_SESSION_KEYS_DB"] = str(state / "session-keys.sqlite")
    env["ADE_SIGN_KEYS_LOCK"] = str(state / "registry.lock")
    env["ADE_SIGN_REPLAY_DB"] = str(state / "replay.sqlite")
    env["ADE_SIGN_AUDIT_LOG"] = str(state / "verify.jsonl")
    if extra:
        env.update(extra)
    return env


def _private_dir(tmp_path: Path, name: str = "state") -> Path:
    d = tmp_path / name
    d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def test_jcs_vectors_python_and_node_parity_and_utf8_bom() -> None:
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

    # Byte-level parity: malformed UTF-8 and BOM rejected on both Python and Node
    for bad_bytes in (b"\xff\xfe", b"\xef\xbb\xbf{}"):
        with pytest.raises(ade_sign.SignError):
            ade_sign.decode_strict_utf8(bad_bytes)
        r = subprocess.run(
            [ade_sign.resolve_trusted_node(), str(ade_sign.SIGN_CLI_JS), "canonicalize"],
            input=bad_bytes,
            capture_output=True,
        )
        assert r.returncode == 1
        assert json.loads(r.stdout.decode("utf-8"))["ok"] is False


def test_schemas_and_unsigned_golden_fixtures_are_valid_json() -> None:
    msg_schema = json.loads((SCHEMAS_DIR / "signed-agent-message.v1.schema.json").read_text(encoding="utf-8"))
    appr_schema = json.loads((SCHEMAS_DIR / "operator-approval.v1.schema.json").read_text(encoding="utf-8"))
    assert msg_schema["properties"]["type"]["const"] == "ade-agent-message"
    assert msg_schema["properties"]["sig"]["pattern"] == "^[A-Za-z0-9+/]{86}==$"
    assert appr_schema["properties"]["type"]["const"] == "ade-operator-approval"
    assert appr_schema["properties"]["sig"]["pattern"] == "^[A-Za-z0-9+/]{86}==$"

    msg_fix = ade_sign.parse_strict_json((FIXTURES_DIR / "unsigned-message.v1.json").read_text(encoding="utf-8"))
    assert msg_fix["type"] == "ade-agent-message"
    assert msg_fix["v"] == 1
    assert "sig" not in msg_fix

    appr_fix = ade_sign.parse_strict_json((FIXTURES_DIR / "unsigned-approval.v1.json").read_text(encoding="utf-8"))
    assert appr_fix["unsigned_assertion"]["type"] == "ade-operator-approval"
    assert "action_type" in appr_fix["action_request"]
    assert "sig" not in appr_fix["unsigned_assertion"]


def test_message_verify_endpoint_binding_all_failure_classes_and_no_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1796565600  # 2026-12-06T14:00:00Z
    state = _private_dir(tmp_path)
    static_path = state / "sign-keys.toml"
    session_db = state / "session-keys.sqlite"
    lock_path = state / "registry.lock"
    replay_db = state / "replay.sqlite"
    audit_log = state / "verify.jsonl"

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
        lock_path=lock_path,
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
        exp_seconds=43200,  # 12h report window for sleeping Mac
        static_path=static_path,
        session_db=session_db,
        now_epoch=now,
    )

    def _verify(raw: str, *, to: str = "lead:djbclark-ade", inbox: str | None = "ade.cloud.in.sess-1.msg", t: int = now):
        return ade_sign.verify_message(
            raw,
            expected_to=to,
            expected_inbox=inbox,
            static_path=static_path,
            session_db=session_db,
            replay_db=replay_db,
            audit_log=audit_log,
            now_epoch=t,
        )

    # 1. Parser failure must NOT leak unverified duplicate key / token text
    dup_secret = "SECRET_DUP_FIELD_7741"
    ok, res = _verify(f'{{"{dup_secret}":1,"{dup_secret}":2}}')
    assert not ok and res["failure_class"] == "version"
    assert dup_secret not in json.dumps(res)

    # 2. Trailing newline rejected by fullmatch
    nl_nonce = dict(signed, nonce="msg-20261206-report-01\n")
    ok, res = _verify(json.dumps(nl_nonce))
    assert not ok and res["failure_class"] == "version"

    # 3. version failure (bool True == 1 trap)
    ok, res = _verify(json.dumps(dict(signed, v=True)))
    assert not ok and res["failure_class"] == "version"
    assert secret_marker not in json.dumps(res)

    # 4. alg failure
    ok, res = _verify(json.dumps(dict(signed, alg="none")))
    assert not ok and res["failure_class"] == "alg"

    # 5. provenance & owner forgery (Step 3b)
    ok, res = _verify(json.dumps(dict(signed, provenance="operator")))
    assert not ok and res["failure_class"] == "provenance"
    ok, res = _verify(json.dumps(dict(signed, **{"from": {"type": "agent", "id": "other", "key_id": "cloud-sess-1"}})))
    assert not ok and res["failure_class"] == "provenance"

    # 6. Receiving endpoint & inbox binding (Step 3c — HIGH-1 fix)
    ok, res = _verify(json.dumps(signed), to="lead:wrong-repo", inbox=None)
    assert not ok and res["failure_class"] == "recipient"
    ok, res = _verify(json.dumps(signed), to="lead:djbclark-ade", inbox="ade.cloud.in.wrong.msg")
    assert not ok and res["failure_class"] == "recipient"

    # 7. expiry failure
    ok, res = _verify(json.dumps(dict(signed, kind="live")))
    assert not ok and res["failure_class"] == "expiry"
    ok, res = _verify(json.dumps(signed), t=now + 43200 + 61)
    assert not ok and res["failure_class"] == "expiry"

    # 8. hash failure
    ok, res = _verify(json.dumps(dict(signed, payload={"status": "tampered", "note": secret_marker})))
    assert not ok and res["failure_class"] == "hash"
    assert secret_marker not in json.dumps(res)

    # 9. signature failure (tampered target) MUST NOT poison nonce
    ok, res = _verify(json.dumps(dict(signed, to={"id": "lead:djbclark-ade", "inbox": "tampered"})), inbox="tampered")
    assert not ok and res["failure_class"] == "signature"

    # 10. Legitimate envelope verifies after 7h laptop sleep
    ok, res = _verify(json.dumps(signed), t=now + 7 * 3600)
    assert ok is True
    assert res["provenance"] == "cloud"
    assert res["operator_approval"] is False
    assert res["payload"]["note"] == secret_marker

    # 11. Cross-transport replay to the SAME expected_to (even with expected_inbox=None) fails closed!
    ok, res = _verify(json.dumps(signed), inbox=None, t=now + 7 * 3600 + 5)
    assert not ok and res["failure_class"] == "replay"
    assert secret_marker not in json.dumps(res)

    # 12. Key revocation fails closed
    ade_sign.revoke_key("cloud-sess-1", static_path=static_path, session_db=session_db, lock_path=lock_path)
    ok, res = _verify(json.dumps(signed), t=now)
    assert not ok and res["failure_class"] == "key"

    # Audit log must never contain payload text and separates claimed vs verified fields
    audit_lines = [json.loads(line) for line in audit_log.read_text(encoding="utf-8").splitlines()]
    assert secret_marker not in audit_log.read_text(encoding="utf-8")
    assert any(row["ok"] is True and row["verified_key_id"] == "cloud-sess-1" for row in audit_lines)
    assert any(row["ok"] is False and row["verified_key_id"] is None for row in audit_lines)


def test_concurrent_registry_revoke_and_cross_store_uniqueness(tmp_path: Path) -> None:
    """HIGH-2 regression: flock prevents concurrent static add from undoing a revocation and enforces 1 winner."""
    now = 1796565600
    state = _private_dir(tmp_path)
    static_path = state / "sign-keys.toml"
    session_db = state / "session-keys.sqlite"
    lock_path = state / "registry.lock"

    kp_target = ade_sign.generate_keypair()
    ade_sign.add_key(
        key_id="op-revoke-me",
        owner_type="operator",
        owner_id="djbclark",
        provenance="operator",
        public_key=kp_target["public_key_pem"],
        expires=ade_sign.format_utc(now + 86400),
        store="static",
        static_path=static_path,
        session_db=session_db,
        lock_path=lock_path,
        now_epoch=now,
    )

    kps = [ade_sign.generate_keypair() for _ in range(6)]

    def _add_other(idx: int) -> str:
        ade_sign.add_key(
            key_id=f"bot-{idx}",
            owner_type="agent",
            owner_id=f"bot:{idx}",
            provenance="cloud",
            public_key=kps[idx]["public_key_pem"],
            expires=ade_sign.format_utc(now + 86400),
            store="static",
            static_path=static_path,
            session_db=session_db,
            lock_path=lock_path,
            now_epoch=now,
        )
        return "added"

    def _revoke_target() -> str:
        ade_sign.revoke_key("op-revoke-me", static_path=static_path, session_db=session_db, lock_path=lock_path)
        return "revoked"

    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        futs = [pool.submit(_add_other, i) for i in range(6)]
        futs.append(pool.submit(_revoke_target))
        for fut in futs:
            fut.result()

    # Revocation MUST survive every concurrent addition
    rec = ade_sign.lookup_key("op-revoke-me", static_path=static_path, session_db=session_db)
    assert rec.revoked is True
    for i in range(6):
        assert ade_sign.lookup_key(f"bot-{i}", static_path=static_path, session_db=session_db).revoked is False

    # Concurrent same-ID registration across static and session stores must have exactly 1 winner
    race_kp = ade_sign.generate_keypair()

    def _race(store: str) -> bool:
        try:
            ade_sign.add_key(
                key_id="race-key-1",
                owner_type="agent",
                owner_id="cloud:race",
                provenance="cloud",
                public_key=race_kp["public_key_pem"],
                expires=ade_sign.format_utc(now + 86400),
                store=store,
                static_path=static_path,
                session_db=session_db,
                lock_path=lock_path,
                now_epoch=now,
            )
            return True
        except ade_sign.SignError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_race, ["static", "session"]))
    assert sum(outcomes) == 1


def test_operator_approval_mandatory_action_type_and_concurrent_single_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1796565600
    state = _private_dir(tmp_path)
    static_path = state / "sign-keys.toml"
    session_db = state / "session-keys.sqlite"
    lock_path = state / "registry.lock"
    replay_db = state / "replay.sqlite"
    audit_log = state / "verify.jsonl"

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
        session_db=session_db,
        lock_path=lock_path,
        now_epoch=now,
    )
    monkeypatch.setenv("ADE_OPERATOR_APPROVAL_PRIVATE_KEY_PEM", op_kp["private_key_pem"])

    # Signing without action_type inside canonical action request MUST fail (MEDIUM-3)
    with pytest.raises(ade_sign.SignError):
        ade_sign.sign_approval(
            json.dumps({"repo": "djbclark/djbclark-ade", "pr": 1351}),
            key_id="op-2026",
            action_type="pr-merge",
            static_path=static_path,
            now_epoch=now,
        )

    action = {"action_type": "pr-merge", "repo": "djbclark/djbclark-ade", "pr": 1351, "head_sha": "a" * 40}
    raw_action = json.dumps(action)
    assertion = ade_sign.sign_approval(raw_action, key_id="op-2026", exp_seconds=300, static_path=static_path, now_epoch=now)

    # Mismatched expected_action_type MUST fail without spending the approval
    ok, res = ade_sign.check_approval(
        json.dumps(assertion),
        raw_action,
        expected_action_type="deploy-prod",
        static_path=static_path,
        replay_db=replay_db,
        audit_log=audit_log,
        now_epoch=now,
    )
    assert not ok and res["failure_class"] == "hash"

    # Concurrent check_approval calls: exactly 1 wins, 3 fail with replay
    def _attempt(_: int) -> tuple[bool, dict]:
        return ade_sign.check_approval(
            json.dumps(assertion),
            raw_action,
            expected_action_type="pr-merge",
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


def test_filesystem_security_symlinks_broad_perms_fifo_and_audit_fail_closed(tmp_path: Path) -> None:
    """MEDIUM-4 & LOW-13 regressions: reject symlinks, broad perms, FIFOs, and unavailable audit log."""
    # Broad-permission state directory fails closed
    wide_dir = tmp_path / "wide"
    wide_dir.mkdir(mode=0o755)
    os.chmod(wide_dir, 0o755)
    with pytest.raises(ade_sign.SignError):
        ade_sign._ensure_trusted_dir(wide_dir)

    # Symlink directory fails closed
    real_dir = _private_dir(tmp_path, "real")
    sym_dir = tmp_path / "symdir"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(ade_sign.SignError):
        ade_sign._ensure_trusted_dir(sym_dir)

    # FIFO fails closed without blocking
    fifo = real_dir / "test.fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ade_sign.SignError):
        ade_sign._read_regular_nofollow(fifo)

    # Symlink audit log fails closed
    sym_audit = real_dir / "audit.jsonl"
    sym_audit.symlink_to(real_dir / "target.jsonl")
    with pytest.raises(ade_sign.SignError) as exc_info:
        ade_sign.append_audit(sym_audit, op="verify-message", ok=True, failure_class=None)
    assert exc_info.value.failure_class == "audit"

    # Session registry still hard-refuses operator keys at both Python and SQLite CHECK layers
    kp = ade_sign.generate_keypair()
    db = real_dir / "session-keys.sqlite"
    conn = ade_sign._open_session_keys_db(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO session_keys VALUES (?, ?, 'operator', 'djbclark', 'operator', ?, ?, 0)",
                ("op-raw", kp["public_key_pem"], "2026-12-06T14:00:00Z", "2026-12-07T14:00:00Z"),
            )
    finally:
        conn.close()


def test_cli_end_to_end_noclobber_keygen_and_roundtrip(tmp_path: Path) -> None:
    env = _make_private_env(tmp_path)
    state = tmp_path / "state"

    # Keyless refusal
    r = subprocess.run(
        [str(BIN_DIR / "ade-sign-message"), "--key-id", "missing-key"],
        input=json.dumps({"to": {"id": "lead"}, "payload": "hi"}),
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 1
    assert json.loads(r.stdout)["failure_class"] == "key"

    # Keygen rejects identical private/public paths (LOW-12)
    same = state / "same.pem"
    r_same = subprocess.run(
        [str(BIN_DIR / "ade-sign-keys"), "keygen", "--private-out", str(same), "--public-out", str(same)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_same.returncode == 2
    assert not same.exists()

    # Keygen creates 0600 files cleanly and refuses to overwrite existing files
    priv = state / "agent.key.pem"
    pub = state / "agent.pub.pem"
    r = subprocess.run(
        [str(BIN_DIR / "ade-sign-keys"), "keygen", "--private-out", str(priv), "--public-out", str(pub)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "PRIVATE KEY" not in r.stdout
    assert (priv.stat().st_mode & 0o777) == 0o600

    r_clobber = subprocess.run(
        [str(BIN_DIR / "ade-sign-keys"), "keygen", "--private-out", str(priv), "--public-out", str(state / "p2.pem")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_clobber.returncode == 1

    # Register cloud session key, sign, verify with --expected-to/--expected-inbox, reject wrong recipient & replay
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
        input=json.dumps(
            {"to": {"id": "lead:djbclark-ade", "inbox": "ade.cloud.in.sess-9.msg"}, "payload": {"msg": "ping"}}
        ),
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_sign.returncode == 0
    signed_json = r_sign.stdout

    # Wrong recipient rejected without consuming nonce
    r_wrong = subprocess.run(
        [str(BIN_DIR / "ade-verify-message"), "--expected-to", "lead:other"],
        input=signed_json,
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_wrong.returncode == 1
    assert json.loads(r_wrong.stdout)["failure_class"] == "recipient"

    # Right recipient + inbox succeeds
    r_ok = subprocess.run(
        [
            str(BIN_DIR / "ade-verify-message"),
            "--expected-to",
            "lead:djbclark-ade",
            "--expected-inbox",
            "ade.cloud.in.sess-9.msg",
        ],
        input=signed_json,
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_ok.returncode == 0
    assert json.loads(r_ok.stdout)["payload"] == {"msg": "ping"}

    # Replay rejected
    r_dup = subprocess.run(
        [str(BIN_DIR / "ade-verify-message"), "--expected-to", "lead:djbclark-ade"],
        input=signed_json,
        capture_output=True,
        text=True,
        env=env,
    )
    assert r_dup.returncode == 1
    assert json.loads(r_dup.stdout)["failure_class"] == "replay"
