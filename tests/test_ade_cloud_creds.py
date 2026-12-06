"""Tests for bin/ade-cloud-creds and lib/ade-cloud/nkeys.js (S9 Phase 2 Slice 1)."""
from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "bin" / "ade-cloud-creds"
BRIDGE_JS = REPO / "lib" / "ade-cloud" / "creds-cli.js"
NKEYS_TEST = REPO / "lib" / "ade-cloud" / "test" / "nkeys.test.js"
NKEY_SEED_RE = re.compile(r"(?<![A-Z2-7])S[OAU][A-Z2-7]{56}(?![A-Z2-7])")


def _trusted_node() -> str | None:
    for cand in ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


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
    node = _trusted_node()
    if node is None:
        pytest.skip("trusted node binary not found")
    r = subprocess.run([node, "--test", str(NKEYS_TEST)], capture_output=True, text=True, check=False, timeout=30)
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"


def test_direct_bridge_refuses_secret_ops_without_private_fd() -> None:
    node = _trusted_node()
    if node is None:
        pytest.skip("trusted node binary not found")
    r = subprocess.run(
        [node, str(BRIDGE_JS), "init-hierarchy"],
        input="{}",
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert r.returncode == 1
    assert NKEY_SEED_RE.search(r.stdout + r.stderr) is None
    assert "ADE_CLOUD_SECRET_FD" in json.loads(r.stdout)["error"]


def test_init_hierarchy_mint_verify_and_revoke_roundtrip(tmp_path: Path) -> None:
    ceremony_dir = tmp_path / "ceremony"
    r_init = _run("init-hierarchy", "--out-dir", str(ceremony_dir))
    assert r_init.returncode == 0, f"stdout={r_init.stdout} stderr={r_init.stderr}"
    init = json.loads(r_init.stdout)
    assert init["ok"] is True
    assert init["operator_pub"].startswith("O")
    assert init["cloud_account_pub"].startswith("A")
    assert init["bridge_account_pub"].startswith("A")
    assert init["cloud_signing_pub"].startswith("A")

    # Zero private seeds leaked to stdout or stderr (check both pattern and exact generated seed values).
    combined_init = r_init.stdout + r_init.stderr
    assert "BEGIN USER NKEY SEED" not in combined_init
    assert NKEY_SEED_RE.search(combined_init) is None
    priv_dir = ceremony_dir / "private"
    assert stat.S_IMODE(priv_dir.stat().st_mode) == 0o700
    for nk_name in ("operator.nk", "sys-account.nk", "bridge-account.nk", "cloud-account.nk", "cloud-signing.nk"):
        seed_val = (priv_dir / nk_name).read_text(encoding="utf-8").strip()
        assert seed_val not in combined_init
        assert stat.S_IMODE((priv_dir / nk_name).stat().st_mode) == 0o600

    # CLOUD account JWT embeds JetStream limits flat in nats.limits (never nested under jetstream).
    cloud_claims = _decode_jwt_claims((ceremony_dir / "public" / "cloud.jwt").read_text(encoding="utf-8"))
    cloud_limits = cloud_claims["nats"]["limits"]
    assert "jetstream" not in cloud_limits
    assert cloud_limits["mem_storage"] == 64 * 1024 * 1024
    assert cloud_limits["disk_storage"] == 512 * 1024 * 1024
    assert cloud_limits["streams"] == 4
    assert cloud_limits["consumer"] == 128
    assert cloud_limits["max_ack_pending"] == 1024

    # BRIDGE account exports ade.cloud.out.> and imports CLOUD streams/services.
    bridge_claims = _decode_jwt_claims((ceremony_dir / "public" / "bridge.jwt").read_text(encoding="utf-8"))
    assert any(e["subject"] == "ade.cloud.out.>" for e in bridge_claims["nats"]["exports"])
    assert any(i["account"] == init["cloud_account_pub"] for i in bridge_claims["nats"]["imports"])

    # SYS and BRIDGE (mac-intake) users are STANDARD-only with explicit non-zero limits and proper issuers.
    sys_raw = (priv_dir / "sys-admin.creds").read_text(encoding="utf-8")
    sys_claims = _decode_jwt_claims([ln.strip() for ln in sys_raw.splitlines() if ln.count(".") == 2][0])
    assert sys_claims["iss"] == init["sys_account_pub"]
    assert sys_claims["nats"]["allowed_connection_types"] == ["STANDARD"]
    assert sys_claims["nats"]["subs"] == -1 and sys_claims["nats"]["payload"] == -1
    assert sys_claims["nats"]["bearer_token"] is False

    bridge_raw = (priv_dir / "mac-intake.creds").read_text(encoding="utf-8")
    intake_claims = _decode_jwt_claims([ln.strip() for ln in bridge_raw.splitlines() if ln.count(".") == 2][0])
    assert intake_claims["iss"] == init["bridge_account_pub"]
    assert intake_claims["nats"]["allowed_connection_types"] == ["STANDARD"]
    assert intake_claims["nats"]["subs"] == 128 and intake_claims["nats"]["payload"] == 1048576
    assert intake_claims["nats"]["bearer_token"] is False

    # Re-running init-hierarchy into same dir refuses to clobber.
    r_clobber = _run("init-hierarchy", "--out-dir", str(ceremony_dir))
    assert r_clobber.returncode == 2

    # Mint single-session CLOUD user creds using scoped CLOUD signing key.
    signing_seed_file = priv_dir / "cloud-signing.nk"
    op_seed_file = priv_dir / "operator.nk"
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
    )
    assert r_mint.returncode == 0, f"stdout={r_mint.stdout} stderr={r_mint.stderr}"
    mint = json.loads(r_mint.stdout)
    assert mint["ok"] is True
    assert mint["allowed_connection_types"] == ["WEBSOCKET"]
    assert mint["limits"] == {"subs": 8, "data": 10 * 1024 * 1024, "payload": 256 * 1024}
    assert mint["advisory_limits"] == ["data"]
    assert mint["pub_allow"] == [
        "ade.cloud.in.sess_run_001.hello",
        "ade.cloud.in.sess_run_001.msg",
        "$JS.API.CONSUMER.INFO.ADE_CLOUD_OUT_V1.out_sess_run_001",
        "$JS.API.CONSUMER.MSG.NEXT.ADE_CLOUD_OUT_V1.out_sess_run_001",
        "$JS.ACK.ADE_CLOUD_OUT_V1.out_sess_run_001.>",
    ]
    assert mint["sub_allow"] == ["_INBOX.sess_run_001.*"]
    assert NKEY_SEED_RE.search(r_mint.stdout + r_mint.stderr) is None
    assert stat.S_IMODE(creds_out.stat().st_mode) == 0o600
    assert "-----BEGIN NATS USER JWT-----" in creds_out.read_text(encoding="utf-8")

    # Re-minting the SAME active session_id (even to a DIFFERENT output path) MUST be refused!
    creds_dup = tmp_path / "sess" / "run_001_dup.creds"
    r_dup = _run(
        "mint",
        "--session-id",
        "sess_run_001",
        "--account-pub",
        init["cloud_account_pub"],
        "--creds-out",
        str(creds_dup),
        "--seed-file",
        str(signing_seed_file),
        "--state-file",
        str(state_file),
    )
    assert r_dup.returncode == 2
    assert "active credential already exists" in json.loads(r_dup.stdout)["error"]
    assert not creds_dup.exists()

    # Verify passes at iat + 100 and fails once expired (exp) or before nbf - skew or for wrong session_id.
    iat = mint["iat"]
    exp = mint["exp"]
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
        str(iat + 100),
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
        str(exp),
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
        str(iat + 100),
    )
    assert r_wrong_sess.returncode == 1

    # Revoke by session_id updates CLOUD account JWT revocations with cutoff >= iat + 1 and marks state revoked.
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
    )
    assert r_rev.returncode == 0, f"stdout={r_rev.stdout} stderr={r_rev.stderr}"
    rev = json.loads(r_rev.stdout)
    assert rev["revoked_user_pub"] == mint["user_pub"]
    assert rev["revoked_at"] >= iat + 1
    assert rev["revocation_count"] == 1
    assert rev["claims_update_subject"] == "$SYS.REQ.CLAIMS.UPDATE"
    updated_claims = _decode_jwt_claims(cloud_jwt_out.read_text(encoding="utf-8"))
    assert updated_claims["nats"]["revocations"][mint["user_pub"]] == rev["revoked_at"]
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_data["sessions"]["sess_run_001"]["revoked"] is True

    # Stale snapshot revocation against existing authoritative cloud_jwt_out MUST be refused (no dropped revocations!).
    r_stale = _run(
        "revoke",
        "--account-jwt-file",
        str(cloud_jwt_in),
        "--user-pub",
        mint["user_pub"],
        "--out-jwt",
        str(cloud_jwt_out),
        "--operator-pub",
        init["operator_pub"],
        "--seed-file",
        str(op_seed_file),
        "--state-file",
        str(state_file),
    )
    assert r_stale.returncode == 1
    assert "stale" in json.loads(r_stale.stdout)["error"]


def test_policy_refusals_ttl_cap_verify_strictness_and_symlinks(tmp_path: Path) -> None:
    ceremony_dir = tmp_path / "ceremony"
    r_init = _run("init-hierarchy", "--out-dir", str(ceremony_dir))
    assert r_init.returncode == 0
    init = json.loads(r_init.stdout)
    seed_file = ceremony_dir / "private" / "cloud-signing.nk"
    state_file = tmp_path / "sessions.json"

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

    # TTL below 60s or above 43200s rejected.
    for bad_ttl in ("59", "43201"):
        out_p = tmp_path / f"ttl_{bad_ttl}.creds"
        r_ttl = _run(
            "mint",
            "--session-id",
            "sess_valid_0001",
            "--ttl",
            bad_ttl,
            "--account-pub",
            init["cloud_account_pub"],
            "--creds-out",
            str(out_p),
            "--seed-file",
            str(seed_file),
            "--state-file",
            str(state_file),
        )
        assert r_ttl.returncode == 2
        assert not out_p.exists()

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

    # Env-var seed path (sudo-secretspec runtime path) works and sequential revocations preserve earlier entries.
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

    j_auth = tmp_path / "cloud-auth.jwt"
    rv1 = _run(
        "revoke",
        "--account-jwt-file",
        str(ceremony_dir / "public" / "cloud.jwt"),
        "--user-pub",
        u1,
        "--out-jwt",
        str(j_auth),
        "--state-file",
        str(state_file),
        env={"ADE_NATS_CLOUD_OPERATOR_SIGNING_SEED": op_seed},
    )
    rv2 = _run(
        "revoke",
        "--account-jwt-file",
        str(j_auth),
        "--user-pub",
        u2,
        "--out-jwt",
        str(j_auth),
        "--state-file",
        str(state_file),
        env={"ADE_NATS_CLOUD_OPERATOR_SIGNING_SEED": op_seed},
    )
    assert rv1.returncode == 0 and rv2.returncode == 0
    assert json.loads(rv2.stdout)["revocation_count"] == 2
    rev_claims = _decode_jwt_claims(j_auth.read_text(encoding="utf-8"))
    assert u1 in rev_claims["nats"]["revocations"] and u2 in rev_claims["nats"]["revocations"]

    # verify rejects a validly signed JWT carrying dynamic nats.resp or TTL < 60s.
    node = _trusted_node()
    if node is not None:
        for desc, extra_nats, ttl_s in (
            ("resp", {"resp": {"max": 1, "ttl": 1000}}, 300),
            ("short_ttl", {}, 30),
        ):
            code = (
                "import { encodeJwt, generateKeyPair } from './lib/ade-cloud/nkeys.js';"
                "const u = generateKeyPair('user');"
                "const now = 1796565600;"
                "const s = 'sess_resp_0001';"
                f"const extra = {json.dumps(extra_nats)};"
                f"const ttl = {ttl_s};"
                "const res = encodeJwt({"
                "  iat: now, nbf: now, exp: now + ttl, sub: u.publicKey, name: 'cloud-' + s,"
                "  nats: { pub: { allow: [`ade.cloud.in.${s}.hello`, `ade.cloud.in.${s}.msg`,"
                "    `$JS.API.CONSUMER.INFO.ADE_CLOUD_OUT_V1.out_${s}`,"
                "    `$JS.API.CONSUMER.MSG.NEXT.ADE_CLOUD_OUT_V1.out_${s}`,"
                "    `$JS.ACK.ADE_CLOUD_OUT_V1.out_${s}.>`] },"
                "    sub: { allow: [`_INBOX.${s}.*`] }, subs: 8, data: 10485760, payload: 262144,"
                "    bearer_token: false, allowed_connection_types: ['WEBSOCKET'],"
                f"    issuer_account: {json.dumps(init['cloud_account_pub'])},"
                "    type: 'user', version: 2, ...extra }"
                f"}}, {json.dumps(signing_seed)}, 'account');"
                "process.stdout.write(res.jwt);"
            )
            bad_jwt = subprocess.check_output([node, "--input-type=module", "-e", code], cwd=str(REPO), text=True)
            jwt_file = tmp_path / f"bad_{desc}.jwt"
            jwt_file.write_text(bad_jwt, encoding="utf-8")
            r_bad = _run(
                "verify",
                "--jwt-file",
                str(jwt_file),
                "--account-pub",
                init["cloud_account_pub"],
                "--signing-pub",
                init["cloud_signing_pub"],
                "--session-id",
                "sess_resp_0001",
                "--now",
                "1796565610",
            )
            assert r_bad.returncode == 1, f"{desc} should fail verify: {r_bad.stdout}"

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
