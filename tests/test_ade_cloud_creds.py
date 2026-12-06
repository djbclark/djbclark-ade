"""Tests for bin/ade-cloud-creds and lib/ade-cloud/nkeys.js (S9 Phase 2 Slice 1)."""
from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "bin" / "ade-cloud-creds"
NKEYS_TEST = REPO / "lib" / "ade-cloud" / "test" / "nkeys.test.js"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=merged,
        check=False,
        timeout=60,
    )


def _decode_jwt_claims(jwt_str: str) -> dict:
    seg = jwt_str.strip().split(".")[1]
    seg += "=" * ((4 - len(seg) % 4) % 4)
    return json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))


def test_node_nkeys_unit_suite_passes() -> None:
    node = None
    for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            node = cand
            break
    if node is None:
        pytest.skip("trusted node binary not found")
    r = subprocess.run([node, "--test", str(NKEYS_TEST)], capture_output=True, text=True, check=False, timeout=30)
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"


def test_init_hierarchy_mint_verify_and_revoke_roundtrip(tmp_path: Path) -> None:
    now = 1796565600
    ceremony_dir = tmp_path / "ceremony"
    r_init = _run("init-hierarchy", "--out-dir", str(ceremony_dir), "--now", str(now))
    assert r_init.returncode == 0, f"stdout={r_init.stdout} stderr={r_init.stderr}"
    init = json.loads(r_init.stdout)
    assert init["ok"] is True
    assert init["operator_pub"].startswith("O")
    assert init["cloud_account_pub"].startswith("A")
    assert init["cloud_signing_pub"].startswith("A")
    # Zero private seeds leaked to stdout!
    assert "BEGIN USER NKEY SEED" not in r_init.stdout
    assert "SO" not in r_init.stdout and "SA" not in r_init.stdout and "SU" not in r_init.stdout

    # Private files are 0600 inside 0700 private/ dir.
    priv_dir = ceremony_dir / "private"
    assert stat.S_IMODE(priv_dir.stat().st_mode) == 0o700
    signing_seed_file = priv_dir / "cloud-signing.nk"
    op_seed_file = priv_dir / "operator.nk"
    assert stat.S_IMODE(signing_seed_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(op_seed_file.stat().st_mode) == 0o600

    # SYS and BRIDGE creds must be locked strictly to STANDARD (never WEBSOCKET).
    for name in ("sys-admin.creds", "mac-intake.creds"):
        raw = (priv_dir / name).read_text(encoding="utf-8")
        jwt_line = [ln.strip() for ln in raw.splitlines() if ln.count(".") == 2][0]
        claims = _decode_jwt_claims(jwt_line)
        assert claims["nats"]["allowed_connection_types"] == ["STANDARD"]
        assert claims["nats"]["bearer_token"] is False

    # Re-running init-hierarchy into same dir must refuse to clobber.
    r_clobber = _run("init-hierarchy", "--out-dir", str(ceremony_dir), "--now", str(now))
    assert r_clobber.returncode == 2

    # Mint single-session CLOUD user creds using scoped CLOUD signing key.
    creds_out = tmp_path / "sess" / "run_001.creds"
    state_file = tmp_path / "state" / "sessions.json"
    r_mint = _run(
        "mint",
        "--session-id",
        "sess_run_001",
        "--account-pub",
        init["cloud_account_pub"],
        "--ttl",
        "14400",
        "--creds-out",
        str(creds_out),
        "--seed-file",
        str(signing_seed_file),
        "--state-file",
        str(state_file),
        "--now",
        str(now),
    )
    assert r_mint.returncode == 0, f"stdout={r_mint.stdout} stderr={r_mint.stderr}"
    mint = json.loads(r_mint.stdout)
    assert mint["ok"] is True
    assert mint["allowed_connection_types"] == ["WEBSOCKET"]
    assert mint["limits"] == {"subs": 8, "data": 10 * 1024 * 1024, "payload": 256 * 1024}
    assert mint["pub_allow"] == [
        "ade.cloud.in.sess_run_001.hello",
        "ade.cloud.in.sess_run_001.msg",
        "$JS.API.CONSUMER.INFO.ADE_CLOUD_OUT_V1.out_sess_run_001",
        "$JS.API.CONSUMER.MSG.NEXT.ADE_CLOUD_OUT_V1.out_sess_run_001",
        "$JS.ACK.ADE_CLOUD_OUT_V1.out_sess_run_001.>",
    ]
    assert mint["sub_allow"] == ["_INBOX.sess_run_001.*"]
    assert "BEGIN USER NKEY SEED" not in r_mint.stdout
    assert stat.S_IMODE(creds_out.stat().st_mode) == 0o600
    assert "-----BEGIN NATS USER JWT-----" in creds_out.read_text(encoding="utf-8")

    # No-clobber on creds_out.
    r_mint_again = _run(
        "mint",
        "--session-id",
        "sess_run_001",
        "--account-pub",
        init["cloud_account_pub"],
        "--creds-out",
        str(creds_out),
        "--seed-file",
        str(signing_seed_file),
        "--state-file",
        str(state_file),
        "--now",
        str(now),
    )
    assert r_mint_again.returncode == 2

    # Verify passes at now + 100 and fails once expired (now + 14400) or for wrong session_id.
    r_ver = _run(
        "verify",
        "--jwt-file",
        str(creds_out),
        "--account-pub",
        init["cloud_account_pub"],
        "--signing-pub",
        init["cloud_signing_pub"],
        "--session-id",
        "sess_run_001",
        "--now",
        str(now + 100),
    )
    assert r_ver.returncode == 0, r_ver.stdout
    assert json.loads(r_ver.stdout)["user_pub"] == mint["user_pub"]

    r_exp = _run(
        "verify",
        "--jwt-file",
        str(creds_out),
        "--account-pub",
        init["cloud_account_pub"],
        "--signing-pub",
        init["cloud_signing_pub"],
        "--session-id",
        "sess_run_001",
        "--now",
        str(now + 14400),
    )
    assert r_exp.returncode == 1
    assert "expired" in json.loads(r_exp.stdout)["error"]

    r_wrong_sess = _run(
        "verify",
        "--jwt-file",
        str(creds_out),
        "--account-pub",
        init["cloud_account_pub"],
        "--signing-pub",
        init["cloud_signing_pub"],
        "--session-id",
        "sess_run_999",
        "--now",
        str(now + 100),
    )
    assert r_wrong_sess.returncode == 1

    # Revoke by session_id updates CLOUD account JWT revocations and marks state revoked.
    cloud_jwt_in = ceremony_dir / "public" / "cloud.jwt"
    cloud_jwt_out = tmp_path / "cloud-revoked.jwt"
    r_rev = _run(
        "revoke",
        "--account-jwt-file",
        str(cloud_jwt_in),
        "--session-id",
        "sess_run_001",
        "--out-jwt",
        str(cloud_jwt_out),
        "--operator-pub",
        init["operator_pub"],
        "--seed-file",
        str(op_seed_file),
        "--state-file",
        str(state_file),
        "--now",
        str(now + 300),
    )
    assert r_rev.returncode == 0, f"stdout={r_rev.stdout} stderr={r_rev.stderr}"
    rev = json.loads(r_rev.stdout)
    assert rev["revoked_user_pub"] == mint["user_pub"]
    assert rev["revocation_count"] == 1
    assert rev["claims_update_subject"] == "$SYS.REQ.CLAIMS.UPDATE"
    updated_claims = _decode_jwt_claims(cloud_jwt_out.read_text(encoding="utf-8"))
    assert updated_claims["nats"]["revocations"][mint["user_pub"]] == now + 300
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_data["sessions"]["sess_run_001"]["revoked"] is True


def test_policy_refusals_ttl_cap_bad_session_id_and_loose_seed_permissions(tmp_path: Path) -> None:
    ceremony_dir = tmp_path / "ceremony"
    r_init = _run("init-hierarchy", "--out-dir", str(ceremony_dir))
    assert r_init.returncode == 0
    init = json.loads(r_init.stdout)
    seed_file = ceremony_dir / "private" / "cloud-signing.nk"
    state_file = tmp_path / "sessions.json"

    # Wildcard or dot in session_id rejected.
    for bad_sess in ("short", "sess.with.dot", "sess*wild", "sess>wild"):
        r = _run(
            "mint",
            "--session-id",
            bad_sess,
            "--creds-out",
            str(tmp_path / f"{abs(hash(bad_sess))}.creds"),
            "--seed-file",
            str(seed_file),
            "--state-file",
            str(state_file),
        )
        assert r.returncode == 2

    # TTL > 12h (43200s) rejected.
    r_ttl = _run(
        "mint",
        "--session-id",
        "sess_valid_0001",
        "--ttl",
        "43201",
        "--account-pub",
        init["cloud_account_pub"],
        "--creds-out",
        str(tmp_path / "ttl.creds"),
        "--seed-file",
        str(seed_file),
        "--state-file",
        str(state_file),
    )
    assert r_ttl.returncode == 2
    assert not (tmp_path / "ttl.creds").exists()

    # Group/world readable seed file refused.
    loose_seed = tmp_path / "loose.nk"
    loose_seed.write_text(seed_file.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(loose_seed, 0o644)
    r_loose = _run(
        "mint",
        "--session-id",
        "sess_valid_0002",
        "--creds-out",
        str(tmp_path / "loose.creds"),
        "--seed-file",
        str(loose_seed),
        "--state-file",
        str(state_file),
    )
    assert r_loose.returncode == 2
    assert "0600" in json.loads(r_loose.stdout)["error"]

    # Env-var seed path (sudo-secretspec runtime path) works and consecutive revocations preserve earlier ones.
    signing_seed = seed_file.read_text(encoding="utf-8").strip()
    op_seed = (ceremony_dir / "private" / "operator.nk").read_text(encoding="utf-8").strip()
    c1 = tmp_path / "env1.creds"
    c2 = tmp_path / "env2.creds"
    r1 = _run(
        "mint",
        "--session-id",
        "sess_env_0001",
        "--account-pub",
        init["cloud_account_pub"],
        "--creds-out",
        str(c1),
        "--state-file",
        str(state_file),
        env={"ADE_NATS_CLOUD_ACCOUNT_SIGNING_SEED": signing_seed},
    )
    r2 = _run(
        "mint",
        "--session-id",
        "sess_env_0002",
        "--account-pub",
        init["cloud_account_pub"],
        "--creds-out",
        str(c2),
        "--state-file",
        str(state_file),
        env={"ADE_NATS_CLOUD_ACCOUNT_SIGNING_SEED": signing_seed},
    )
    assert r1.returncode == 0 and r2.returncode == 0
    u1, u2 = json.loads(r1.stdout)["user_pub"], json.loads(r2.stdout)["user_pub"]

    j1 = tmp_path / "rev1.jwt"
    j2 = tmp_path / "rev2.jwt"
    rv1 = _run(
        "revoke",
        "--account-jwt-file",
        str(ceremony_dir / "public" / "cloud.jwt"),
        "--user-pub",
        u1,
        "--out-jwt",
        str(j1),
        "--state-file",
        str(state_file),
        env={"ADE_NATS_CLOUD_OPERATOR_SIGNING_SEED": op_seed},
    )
    rv2 = _run(
        "revoke",
        "--account-jwt-file",
        str(j1),
        "--user-pub",
        u2,
        "--out-jwt",
        str(j2),
        "--state-file",
        str(state_file),
        env={"ADE_NATS_CLOUD_OPERATOR_SIGNING_SEED": op_seed},
    )
    assert rv1.returncode == 0 and rv2.returncode == 0
    assert json.loads(rv2.stdout)["revocation_count"] == 2
    rev_claims = _decode_jwt_claims(j2.read_text(encoding="utf-8"))
    assert u1 in rev_claims["nats"]["revocations"] and u2 in rev_claims["nats"]["revocations"]

    # Symlink seed-file and symlink creds-out refused.
    sym_seed = tmp_path / "sym.nk"
    sym_seed.symlink_to(seed_file)
    r_sym = _run(
        "mint",
        "--session-id",
        "sess_valid_0003",
        "--creds-out",
        str(tmp_path / "sym.creds"),
        "--seed-file",
        str(sym_seed),
        "--state-file",
        str(state_file),
    )
    assert r_sym.returncode == 2

    sym_out = tmp_path / "sym_out.creds"
    sym_out.symlink_to(tmp_path / "target_does_not_exist")
    r_sym_out = _run(
        "mint",
        "--session-id",
        "sess_valid_0004",
        "--creds-out",
        str(sym_out),
        "--seed-file",
        str(seed_file),
        "--state-file",
        str(state_file),
    )
    assert r_sym_out.returncode == 2
