"""Tests for bin/ade_claude_account.py and bin/ade-claude-account (2026-12-05): per-account Claude profiles, no cswap.

Everything runs on temp dirs and a fake `security` runner: no real Keychain, no real ~/.paseo/config.json, no sign-in.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bin"))
import ade_claude_account as A  # noqa: E402

CLI = REPO / "bin" / "ade-claude-account"


def _toml(tmp_path: Path, **over: str) -> Path:
    f = {"id": "pro", "email": "Pro@Example.org", "config_dir": "~/.claude-accounts/pro", "paseo_provider": "claude-pro",
         "label": "Claude (Pro)", "plan": "Pro"}
    f.update(over)
    path = tmp_path / "accounts.toml"
    path.write_text("[[account]]\n" + "".join(f'{k} = "{v}"\n' for k, v in f.items()))
    return path


def _runner(exists: bool, seen: list[list[str]] | None = None):
    def run(argv, **_kw):
        if seen is not None:
            seen.append(list(argv))
        return SimpleNamespace(returncode=0 if exists else 44, stdout="", stderr="")
    return run


def test_default_config_loads_and_is_not_the_default_login():
    accounts = A.load_accounts(A.DEFAULT_CONFIG, home=Path("/h"))
    assert [a.id for a in accounts] == ["pro"]
    assert accounts[0].email == "djbclark@mit.edu" and accounts[0].paseo_provider == "claude-pro"
    assert accounts[0].config_dir == "/h/.claude-accounts/pro"


def test_tilde_expands_under_home_and_nothing_else_is_rewritten(tmp_path):
    (acct,) = A.load_accounts(_toml(tmp_path, config_dir="~/x/../y/"), home=Path("/home/u"))
    assert acct.config_dir == "/home/u/x/../y/"          # raw string: Claude hashes it verbatim, so no normalisation
    assert acct.email == "pro@example.org"


@pytest.mark.parametrize("over", [{"config_dir": "relative/dir"}, {"paseo_provider": "Claude_Pro"}, {"paseo_provider": "claude"},
                                  {"id": "9x"}, {"config_dir": "~/.claude"}, {"email": " "}])
def test_bad_entries_are_refused(tmp_path, over):
    with pytest.raises(A.AccountConfigError):
        A.load_accounts(_toml(tmp_path, **over), home=Path("/h"))


def test_duplicate_dirs_are_refused(tmp_path):
    path = _toml(tmp_path)
    path.write_text(path.read_text() * 2)
    with pytest.raises(A.AccountConfigError, match="duplicate"):
        A.load_accounts(path, home=Path("/h"))


def test_keychain_service_is_the_documented_hash():
    raw = "/Users/x/.claude-accounts/pro"
    want = "Claude Code-credentials-" + hashlib.sha256(raw.encode()).hexdigest()[:8]
    assert A.keychain_service(raw) == want
    assert len(want.rsplit("-", 1)[1]) == 8
    # NFC-normalised, not resolved: a decomposed path hashes like its composed form, a trailing slash differs
    assert A.keychain_service("/u/é") == A.keychain_service(unicodedata.normalize("NFC", "/u/é"))
    assert A.keychain_service("/u/a/") != A.keychain_service("/u/a")


def test_provider_entry_shape_matches_paseos_profile_format():
    acct = A.Account("pro", "p@x.org", "/d", "claude-pro", "Claude (Pro)")
    assert A.provider_entry(acct) == {"extends": "claude", "label": "Claude (Pro)", "env": {"CLAUDE_CONFIG_DIR": "/d"}}
    assert A.login_command(acct) == ["env", "CLAUDE_CONFIG_DIR=/d", "claude", "auth", "login"]


def test_profile_identity_reads_only_the_email_and_survives_junk(tmp_path):
    assert A.profile_identity(str(tmp_path)) is None
    (tmp_path / ".claude.json").write_text("{not json")
    assert A.profile_identity(str(tmp_path)) is None
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": " Me@X.org "}, "secret": "no"}))
    assert A.profile_identity(str(tmp_path)) == "me@x.org"
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": 5}}))
    assert A.profile_identity(str(tmp_path)) is None


def test_keychain_lookup_is_attribute_only_never_dash_w():
    seen: list[list[str]] = []
    assert A.keychain_item_exists("svc", run=_runner(True, seen)) is (Path(A.SECURITY).exists())
    if Path(A.SECURITY).exists():
        assert seen == [[A.SECURITY, "find-generic-password", "-s", "svc"]] and "-w" not in seen[0]
    assert A.keychain_item_exists("svc", run=_runner(False)) is False


def _ready_fixture(tmp_path: Path, *, keychain: bool = True, plain: bool = False, email: str = "pro@example.org"):
    d = tmp_path / "prof"
    d.mkdir()
    (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": email}}))
    if plain:
        (d / ".credentials.json").write_text("{}")
    acct = A.Account("pro", "pro@example.org", str(d), "claude-pro", "Claude (Pro)")
    cfg = tmp_path / "paseo.json"
    cfg.write_text(json.dumps({"agents": {"providers": {"claude-pro": A.provider_entry(acct)}}}))
    return acct, cfg, _runner(keychain)


@pytest.mark.skipif(not Path(A.SECURITY).exists(), reason="macOS security CLI only")
def test_ready_when_signed_in_right_account_credential_stored_and_provider_points_here(tmp_path):
    acct, cfg, run = _ready_fixture(tmp_path)
    row = A.status_row(acct, paseo_config=cfg, run=run)
    assert row["ready"] is True and row["next"] is None and all(row["checks"].values())
    assert row["keychain_service"] == A.keychain_service(acct.config_dir)
    assert "token" not in json.dumps(row).lower()


def test_plain_credentials_file_counts_without_any_keychain_item(tmp_path):
    acct, cfg, run = _ready_fixture(tmp_path, keychain=False, plain=True)
    assert A.status_row(acct, paseo_config=cfg, run=run)["ready"] is True


def test_wrong_account_signed_in_is_not_ready_and_asks_for_a_sign_in(tmp_path):
    acct, cfg, run = _ready_fixture(tmp_path, plain=True, email="other@x.org")
    row = A.status_row(acct, paseo_config=cfg, run=run)
    assert row["ready"] is False and row["checks"]["signed_in_as_expected"] is False
    assert row["next"].startswith("operator: sign in once: env CLAUDE_CONFIG_DIR=")


def test_no_credential_is_not_ready(tmp_path):
    acct, cfg, run = _ready_fixture(tmp_path, keychain=False, plain=False)
    row = A.status_row(acct, paseo_config=cfg, run=run)
    assert row["ready"] is False and row["checks"]["credential_stored"] is False


def test_provider_missing_or_pointing_elsewhere_is_not_ready(tmp_path):
    acct, cfg, run = _ready_fixture(tmp_path, plain=True)
    cfg.write_text(json.dumps({"agents": {"providers": {"claude-pro": {"extends": "claude", "env": {"CLAUDE_CONFIG_DIR": "/elsewhere"}}}}}))
    row = A.status_row(acct, paseo_config=cfg, run=run)
    assert row["checks"]["paseo_provider_defined"] and not row["checks"]["paseo_provider_points_here"]
    assert "paseo reload" in row["next"]
    cfg.write_text("{}")
    assert A.status_row(acct, paseo_config=cfg, run=run)["checks"]["paseo_provider_defined"] is False


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", str(CLI), *args], capture_output=True, text=True, timeout=60)


def test_cli_provider_and_login_print_without_writing(tmp_path):
    cfg = _toml(tmp_path)
    r = _cli("provider", "pro", "--config", str(cfg))
    assert r.returncode == 0
    entry = json.loads(r.stdout)["agents"]["providers"]["claude-pro"]
    assert entry["extends"] == "claude" and entry["env"]["CLAUDE_CONFIG_DIR"].endswith("/.claude-accounts/pro")
    r = _cli("login", "pro", "--config", str(cfg))
    assert r.returncode == 0 and r.stdout.split()[:2] == ["env", f"CLAUDE_CONFIG_DIR={entry['env']['CLAUDE_CONFIG_DIR']}"]
    assert r.stdout.strip().endswith("claude auth login")


def test_cli_status_exit_codes(tmp_path):
    cfg = _toml(tmp_path, config_dir=str(tmp_path / "missing"))
    r = _cli("status", "--config", str(cfg), "--json")
    assert r.returncode == 1 and json.loads(r.stdout)[0]["ready"] is False
    assert _cli("status", "nope", "--config", str(cfg)).returncode == 2
    assert _cli("status", "--config", str(tmp_path / "absent.toml")).returncode == 2
