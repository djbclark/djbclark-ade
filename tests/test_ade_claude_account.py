"""Tests for bin/ade_claude_account.py and bin/ade-claude-account (2026-12-05): per-account Claude profiles, no cswap.

Everything runs on temp dirs and a fake `security` runner: no real Keychain, no real ~/.paseo/config.json, no sign-in.
"""
from __future__ import annotations

import hashlib
import json
import shlex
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
    """A fake HOME with a default login (settings.json, CLAUDE.md, skills/) and a profile prepared the way `prepare` does."""
    home = tmp_path / "home"
    (home / ".claude" / "skills").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"hooks": {}}')
    (home / ".claude" / "CLAUDE.md").write_text("rules")
    parent = home / ".claude-accounts"
    d = parent / "prof"
    for path in (parent, d):
        path.mkdir(mode=0o700)
        path.chmod(0o700)
    (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": email}}))
    if plain:
        (d / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {}}))
    acct = A.Account("pro", "pro@example.org", str(d), "claude-pro", "Claude (Pro)")
    A.prepare(acct, home)
    cfg = tmp_path / "paseo.json"
    cfg.write_text(json.dumps({"agents": {"providers": {"claude-pro": A.provider_entry(acct)}}}))
    return acct, cfg, _runner(keychain), home


@pytest.mark.skipif(not Path(A.SECURITY).exists(), reason="macOS security CLI only")
def test_ready_when_signed_in_right_account_credential_stored_and_provider_points_here(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path)
    row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
    assert row["ready"] is True and row["next"] is None and all(row["checks"].values())
    assert row["keychain_service"] == A.keychain_service(acct.config_dir)
    assert "token" not in json.dumps(row).lower()


def test_plain_credentials_file_counts_without_any_keychain_item(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path, keychain=False, plain=True)
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["ready"] is True


def test_wrong_account_signed_in_is_not_ready_and_asks_for_a_sign_in(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path, plain=True, email="other@x.org")
    row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
    assert row["ready"] is False and row["checks"]["signed_in_as_expected"] is False
    assert row["next"].startswith("operator: sign in once: env CLAUDE_CONFIG_DIR=")


def test_no_credential_is_not_ready(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path, keychain=False, plain=False)
    row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
    assert row["ready"] is False and row["checks"]["credential_stored"] is False


def test_provider_missing_or_pointing_elsewhere_is_not_ready(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path, plain=True)
    cfg.write_text(json.dumps({"agents": {"providers": {"claude-pro": {"extends": "claude", "env": {"CLAUDE_CONFIG_DIR": "/elsewhere"}}}}}))
    row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
    assert row["checks"]["paseo_provider_defined"] and not row["checks"]["paseo_provider_points_here"]
    assert "paseo reload" in row["next"]
    cfg.write_text("{}")
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["checks"]["paseo_provider_defined"] is False


def _cli(*args: str, home: Path) -> subprocess.CompletedProcess[str]:
    """Hermetic: HOME is a temp dir, so the operator's real ~/.paseo/config.json and ~/.claude are never read."""
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.run([sys.executable, "-I", str(CLI), *args], capture_output=True, text=True, timeout=60, env=env)


def test_cli_provider_and_login_print_without_writing(tmp_path):
    cfg = _toml(tmp_path)
    r = _cli("provider", "pro", "--config", str(cfg), home=tmp_path)
    assert r.returncode == 0
    entry = json.loads(r.stdout)["agents"]["providers"]["claude-pro"]
    assert entry["extends"] == "claude" and entry["env"]["CLAUDE_CONFIG_DIR"].endswith("/.claude-accounts/pro")
    r = _cli("login", "pro", "--config", str(cfg), home=tmp_path)
    assert r.returncode == 0 and r.stdout.split()[:2] == ["env", f"CLAUDE_CONFIG_DIR={entry['env']['CLAUDE_CONFIG_DIR']}"]
    assert r.stdout.strip().endswith("claude auth login")


def test_cli_status_exit_codes(tmp_path):
    cfg = _toml(tmp_path, config_dir=str(tmp_path / "missing"))
    r = _cli("status", "--config", str(cfg), "--json", home=tmp_path)
    assert r.returncode == 1 and json.loads(r.stdout)[0]["ready"] is False
    assert _cli("status", "nope", "--config", str(cfg), home=tmp_path).returncode == 2
    assert _cli("status", "--config", str(tmp_path / "absent.toml"), home=tmp_path).returncode == 2


# --- repair round (adversary BLOCK on 4f44553): shared settings, private dir, guard, quoting, credential shape -------------

def test_bare_profile_without_the_shared_settings_is_not_ready(tmp_path):
    """HIGH 1: a profile with its own empty settings runs workers without the machine's hooks, deny rules and CLAUDE.md."""
    acct, cfg, run, home = _ready_fixture(tmp_path, plain=True)
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["ready"] is True
    for name in A.REQUIRED_LINKS:
        link = Path(acct.config_dir) / name
        link.unlink()
        row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
        assert row["ready"] is False and row["checks"]["shared_settings"] is False, name
        assert "prepare pro" in row["next"]
        link.symlink_to(home / ".claude" / name)


def test_link_to_another_file_or_a_copy_is_not_shared_settings(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path, plain=True)
    other = tmp_path / "other-settings.json"
    other.write_text("{}")
    link = Path(acct.config_dir) / "settings.json"
    link.unlink()
    link.symlink_to(other)
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["checks"]["shared_settings"] is False
    link.unlink()
    link.write_text('{"hooks": {}}')                       # a real copy drifts from ~/.claude: not shared either
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["checks"]["shared_settings"] is False


def test_optional_links_are_advisory_only(tmp_path):
    acct, cfg, run, home = _ready_fixture(tmp_path, plain=True)
    row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
    assert row["optional_links"]["skills"] is True and row["optional_links"]["agents"] is False   # fixture has no agents/
    assert row["ready"] is True


def test_prepare_creates_private_dirs_links_inside_the_profile_and_never_overwrites(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text("S")
    (home / ".claude" / "CLAUDE.md").write_text("C")
    acct = A.Account("pro", "p@x.org", str(home / ".claude-accounts" / "pro"), "claude-pro", "L")
    before = {p: p.read_text() for p in (home / ".claude").iterdir()}
    out = A.prepare(acct, home)
    assert A.dir_private(Path(acct.config_dir)) and A.dir_private(Path(acct.config_dir).parent)
    assert all(A.link_state(acct, n, home) for n in A.REQUIRED_LINKS)
    assert {p: p.read_text() for p in (home / ".claude").iterdir()} == before          # ~/.claude untouched
    assert any("skipped agents" in line for line in out)
    assert A.prepare(acct, home) == [line for line in A.prepare(acct, home)]            # idempotent
    real = Path(acct.config_dir) / "settings.json"
    real.unlink()
    real.write_text("mine")
    assert any(line.startswith("LEFT") for line in A.prepare(acct, home)) and real.read_text() == "mine"


def test_world_readable_or_symlinked_profile_dir_is_not_ready(tmp_path):
    """MEDIUM 2: Claude creates transcripts at 755 inside the dir, so the dir and its parent must be 0700."""
    acct, cfg, run, home = _ready_fixture(tmp_path, plain=True)
    d = Path(acct.config_dir)
    for path in (d, d.parent):
        path.chmod(0o755)
        row = A.status_row(acct, paseo_config=cfg, run=run, home=home)
        assert row["checks"]["dir_private"] is False and row["ready"] is False
        path.chmod(0o700)
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["ready"] is True
    moved = tmp_path / "elsewhere"
    d.rename(moved)
    d.symlink_to(moved)
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["checks"]["dir_private"] is False


@pytest.mark.parametrize("raw", ["~/.Claude", "~/.CLAUDE/sub", "~", "~/", "~/.claude", "~/.claude/", "~/.claude/.", "~/.claude/sub", "~/x/../.claude", "/h/.claude//"])
def test_default_login_dir_is_refused_in_every_spelling(tmp_path, raw):
    """LOW 3."""
    with pytest.raises(A.AccountConfigError, match="default login"):
        A.load_accounts(_toml(tmp_path, config_dir=raw), home=Path("/h"))


def test_symlink_to_the_default_login_dir_is_refused(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / "alias").symlink_to(home / ".claude")
    with pytest.raises(A.AccountConfigError, match="default login"):
        A.load_accounts(_toml(tmp_path, config_dir=str(home / "alias")), home=home)


def test_next_step_quotes_a_hostile_config_dir_like_the_login_command(tmp_path):
    """LOW 4."""
    d = tmp_path / "a b; touch pwned"
    acct = A.Account("pro", "p@x.org", str(d), "claude-pro", "L")
    checks = {k: True for k in ("dir_exists", "dir_private", "shared_settings")} | {"credential_stored": False, "signed_in_as_expected": False}
    text = A.next_step(acct, checks)
    assert text == "operator: sign in once: " + shlex.join(A.login_command(acct))
    assert shlex.split(text.split(": ", 2)[2])[1] == f"CLAUDE_CONFIG_DIR={d}"


def test_a_stray_empty_credentials_file_is_not_a_sign_in(tmp_path):
    """LOW 7."""
    acct, cfg, run, home = _ready_fixture(tmp_path, keychain=False, plain=False)
    (Path(acct.config_dir) / ".credentials.json").write_text("{}")
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["checks"]["credential_stored"] is False
    (Path(acct.config_dir) / ".credentials.json").write_text("")
    assert A.status_row(acct, paseo_config=cfg, run=run, home=home)["checks"]["credential_stored"] is False


def test_cli_status_never_reads_the_real_home(tmp_path):
    """LOW 5: with HOME pointing at an empty temp dir the default login's files are absent, so nothing can be ready."""
    r = _cli("status", "--json", home=tmp_path)
    rows = json.loads(r.stdout)
    assert r.returncode == 1 and rows[0]["checks"]["paseo_provider_defined"] is False
    assert rows[0]["config_dir"].startswith(str(tmp_path))


def test_prepare_tightens_an_existing_loose_profile_dir(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text("S")
    (home / ".claude" / "CLAUDE.md").write_text("C")
    acct = A.Account("pro", "p@x.org", str(home / ".claude-accounts" / "pro"), "claude-pro", "L")
    Path(acct.config_dir).mkdir(parents=True)
    Path(acct.config_dir).chmod(0o755)
    Path(acct.config_dir).parent.chmod(0o755)
    out = A.prepare(acct, home)
    assert A.dir_private(Path(acct.config_dir)) and A.dir_private(Path(acct.config_dir).parent)
    assert sum(line.startswith("tightened") for line in out) == 2
