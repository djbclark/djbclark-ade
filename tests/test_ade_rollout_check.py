"""Offline coverage of bin/ade-rollout-check, the read-only validator for `.ade/rollout.toml` (docs/rollout.md)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import ade_rollout_check as rc  # noqa: E402

EXAMPLE = ROOT / "skills/rollout/examples/paseo.rollout.toml"

MINIMAL = """
schema = 1
project = "demo"
repo = "frdminc/demo"
runbook = "docs/RUNBOOK.md"

[hold]
auto_lift = true
[[hold.conditions]]
id = "ci"
describe = "CI green on the exact SHA"

[run]
base = "~/.local/state/demo-rollout"

[quiet]
max_age_minutes = 15
listing = ["paseo", "ls", "-g", "--background", "--json"]
pass_line = "QUIET PASS"
override_line = "QUIET OVERRIDE"
override = "dialog"

[approvals]
apply = "fresh-dialog"
console_confirmation = "offline-hosts"
secrets = ["DEMO_DEPLOY_TOKEN"]

[[hosts]]
name = "vps"
platform = "linux"
role = "remote"
order = 1
data_root = "/var/lib/demo"
rollback_copy = "previous deploy ref"
readiness = { log = "journalctl -u demo.service", log_pattern = "ready", timeout_s = 120 }

[[hosts]]
name = "bigmac"
platform = "macos"
role = "operator-mac"
order = 2
data_root = "~/.demo"
rollback_copy = "~/.local/state/demo-rollback/app"
readiness = { run = "demo status --ready", timeout_s = 120 }
offline_window = true
offline_recovery = "keep the app open and ask the lead"

[[checks]]
id = "base"
phase = "baseline"
platforms = ["linux", "macos"]
run = "demo baseline"
on_fail = "hold"

[[checks]]
id = "drain"
phase = "drain"
platforms = ["linux", "macos"]
run = "demo drain"
on_fail = "hold"

[[checks]]
id = "verify"
phase = "verify"
platforms = ["linux", "macos"]
run = "demo verify"
on_fail = "rollback"

[[checks]]
id = "rollback"
phase = "rollback"
platforms = ["linux", "macos"]
mutates = true
approval = "fresh-dialog"
describe = "restore the snapshot"
on_fail = "stop"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".ade" / "rollout.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def run_json(*argv: str) -> tuple[int, dict]:
    proc = subprocess.run([sys.executable, str(ROOT / "bin/ade-rollout-check"), *argv, "--json"],
                          capture_output=True, text=True, check=False)
    return proc.returncode, json.loads(proc.stdout)


def errors_for(tmp_path: Path, text: str) -> list[str]:
    code, result = run_json("--repo", str(write(tmp_path, text).parent.parent))
    assert code == (0 if not result["errors"] else 1), result
    return result["errors"]


def test_minimal_hook_is_valid_and_orders_remote_first(tmp_path):
    code, result = run_json("--repo", str(write(tmp_path, MINIMAL).parent.parent))
    assert code == 0, result
    assert result["ok"] is True
    assert result["order"] == ["vps", "bigmac"]


def test_paseo_example_is_valid_with_the_operator_mac_last():
    code, result = run_json("--file", str(EXAMPLE))
    assert code == 0, result
    assert result["order"][-1] == "bigmac"
    assert result["order"][:3] == ["vps-hub", "dann", "vps-primary"]
    assert "defeat" not in result["order"]


def test_missing_hook_file_refuses_to_guess(tmp_path):
    code, result = run_json("--repo", str(tmp_path))
    assert code == 2
    assert "refuses to guess" in result["errors"][0]


def test_unparsable_toml_is_exit_2(tmp_path):
    code, result = run_json("--repo", str(write(tmp_path, "schema = [").parent.parent))
    assert code == 2
    assert "TOML" in result["errors"][0]


def test_usage_error_is_exit_2():
    proc = subprocess.run([sys.executable, str(ROOT / "bin/ade-rollout-check"), "--bogus"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 2


def test_operator_mac_before_a_remote_host_is_refused(tmp_path):
    text = MINIMAL.replace('order = 2\ndata_root = "~/.demo"', 'order = 0\ndata_root = "~/.demo"')
    errors = errors_for(tmp_path, text)
    assert any("operator's own Mac last" in e for e in errors)


def test_order_exception_downgrades_to_a_warning(tmp_path):
    text = MINIMAL.replace('order = 2\ndata_root = "~/.demo"', 'order = 0\ndata_root = "~/.demo"')
    text += '\n[order]\nexception = "the remote host depends on the Mac build"\n'
    code, result = run_json("--repo", str(write(tmp_path, text).parent.parent))
    assert code == 0, result
    assert any("exception" in w for w in result["warnings"])


def test_a_host_without_a_rollback_check_is_refused(tmp_path):
    text = MINIMAL.replace('platforms = ["linux", "macos"]\nmutates = true', 'platforms = ["macos"]\nmutates = true')
    errors = errors_for(tmp_path, text)
    assert any("'vps'" in e and "rollback" in e and "refuses to guess" in e for e in errors)


def test_listing_without_background_is_refused(tmp_path):
    errors = errors_for(tmp_path, MINIMAL.replace('"-g", "--background", "--json"', '"-g", "--json"'))
    assert any("--background" in e for e in errors)


def test_override_line_containing_the_pass_line_is_refused(tmp_path):
    text = MINIMAL.replace('override_line = "QUIET OVERRIDE"', 'override_line = "QUIET OVERRIDE. QUIET PASS."')
    errors = errors_for(tmp_path, text)
    assert any("never a pass" in e for e in errors)


def test_offline_window_requires_a_recovery_path(tmp_path):
    errors = errors_for(tmp_path, MINIMAL.replace('offline_recovery = "keep the app open and ask the lead"\n', ""))
    assert any("offline_recovery" in e for e in errors)


def test_offline_window_requires_console_confirmation(tmp_path):
    errors = errors_for(tmp_path, MINIMAL.replace('console_confirmation = "offline-hosts"',
                                                  'console_confirmation = "none"'))
    assert any("console confirmation" in e for e in errors)


def test_offline_only_step_on_an_online_host_is_refused(tmp_path):
    text = MINIMAL + '\n[[checks]]\nid = "quit"\nphase = "apply"\nhosts = ["vps"]\nmutates = true\n' \
        'offline_only = true\napproval = "fresh-dialog"\ndescribe = "quit offline"\non_fail = "hold"\n'
    errors = errors_for(tmp_path, text)
    assert any("offline_only" in e and "'vps'" in e for e in errors)


def test_mutating_step_needs_an_approval_and_read_phases_stay_read_only(tmp_path):
    no_approval = MINIMAL.replace('mutates = true\napproval = "fresh-dialog"\n', "mutates = true\n")
    assert any("`approval`" in e for e in errors_for(tmp_path, no_approval))
    mutating_baseline = MINIMAL.replace('run = "demo baseline"', 'run = "demo baseline"\nmutates = true\n'
                                        'approval = "fresh-dialog"')
    assert any("must be read-only" in e for e in errors_for(tmp_path, mutating_baseline))


def test_unknown_host_or_platform_in_a_check_is_refused(tmp_path):
    errors = errors_for(tmp_path, MINIMAL.replace('run = "demo drain"', 'run = "demo drain"\nhosts = ["vps"]'))
    assert any("not both" in e for e in errors)
    errors = errors_for(tmp_path, MINIMAL.replace('platforms = ["linux", "macos"]\nrun = "demo verify"',
                                                  'platforms = ["windows"]\nrun = "demo verify"'))
    assert any("no host has platform 'windows'" in e for e in errors)


@pytest.mark.parametrize("value", [
    "ghp_" + "A" * 36,
    "sk-" + "b" * 40,
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "AKIA" + "ABCDEFGHIJKLMNOP",
])
def test_credential_shaped_values_are_refused_and_never_echoed(tmp_path, value):
    text = MINIMAL.replace('run = "demo verify"', f'run = "demo verify --token {value}"')
    code, result = run_json("--repo", str(write(tmp_path, text).parent.parent))
    assert code == 1
    assert any("looks like a credential" in e for e in result["errors"])
    assert value not in json.dumps(result)


def test_secret_names_must_be_key_names(tmp_path):
    errors = errors_for(tmp_path, MINIMAL.replace('secrets = ["DEMO_DEPLOY_TOKEN"]', 'secrets = ["my token"]'))
    assert any("key names only" in e for e in errors)


def test_quiet_budget_and_schema_and_duplicates(tmp_path):
    assert any("max_age_minutes" in e for e in errors_for(tmp_path, MINIMAL.replace("max_age_minutes = 15",
                                                                                    "max_age_minutes = 0")))
    assert any("`schema`" in e for e in errors_for(tmp_path, MINIMAL.replace("schema = 1", "schema = 2")))
    dup = MINIMAL.replace('name = "bigmac"', 'name = "vps"')
    assert any("duplicate host name" in e for e in errors_for(tmp_path, dup))
    two_macs = MINIMAL.replace('role = "remote"', 'role = "operator-mac"')
    assert any("at most one" in e for e in errors_for(tmp_path, two_macs))


def test_skipped_host_needs_no_checks_and_is_left_out_of_the_order(tmp_path):
    text = MINIMAL + '\n[[hosts]]\nname = "old"\nplatform = "solaris"\nrole = "local"\norder = 9\n' \
        'skip = "no supported runtime"\n'
    code, result = run_json("--repo", str(write(tmp_path, text).parent.parent))
    assert code == 0, result
    assert result["order"] == ["vps", "bigmac"]


SERVICE = 'rollback_copy = "previous deploy ref"\n'
WITH_SERVICE = MINIMAL.replace(SERVICE, SERVICE + 'service = "demo.service"\nkill_mode = "control-group"\n', 1)
ALLOW = """
[[quiet.allow]]
id = "plugin-helper"
hosts = ["vps"]
process = "codex app-server"
parent = "plugin-process.js"
unit = "demo.service"
conditions = ["idle", "no agent id"]
terminated_by_restart = true
ruling = "operator 2026-12-05T22:21:26Z, question card"
"""


def with_allow(text: str, allow: str = ALLOW) -> str:
    return text.replace("\n[approvals]", allow + "\n[approvals]", 1)


def test_exact_quiet_allow_is_valid(tmp_path):
    assert errors_for(tmp_path, with_allow(WITH_SERVICE)) == []


@pytest.mark.parametrize("change, expected", [
    (('hosts = ["vps"]', 'hosts = ["*"]'), "wildcards"),
    (('process = "codex app-server"', 'process = "codex*"'), "wildcards"),
    (('hosts = ["vps"]', 'platforms = ["linux"]\nhosts = ["vps"]'), "blanket exemption"),
    (('hosts = ["vps"]', 'hosts = ["nowhere"]'), "no host named"),
    (('hosts = ["vps"]', 'hosts = ["bigmac"]'), "has no service"),
    (('terminated_by_restart = true\n', ''), "terminated_by_restart"),
    (('ruling = "operator 2026-12-05T22:21:26Z, question card"\n', ''), "`ruling`"),
    (('conditions = ["idle", "no agent id"]', 'conditions = []'), "`conditions`"),
])
def test_quiet_allow_must_be_narrow(tmp_path, change, expected):
    errors = errors_for(tmp_path, with_allow(WITH_SERVICE, ALLOW.replace(*change)))
    assert any(expected in e for e in errors), errors


READY = 'readiness = { run = "demo status --ready", timeout_s = 120 }'


@pytest.mark.parametrize("replacement, expected", [
    ("", "`readiness` is required"),
    ('readiness = { run = "demo status --ready" }', "timeout_s"),
    ('readiness = { run = "demo status --ready", timeout_s = 0 }', "timeout_s"),
    ('readiness = { timeout_s = 60 }', "needs `run`"),
    ('readiness = { log = "demo.log", timeout_s = 60 }', "go together"),
    ('readiness = { run = "sleep 60", timeout_s = 60 }', "not a port probe or sleep"),
    ('readiness = { run = "nc -z localhost 6767", timeout_s = 60 }', "not a port probe or sleep"),
    ('readiness = { run = "lsof -i :6767", timeout_s = 60 }', "not a port probe or sleep"),
])
def test_readiness_is_the_service_own_signal_with_a_bound(tmp_path, replacement, expected):
    errors = errors_for(tmp_path, MINIMAL.replace(READY, replacement))
    assert any(expected in e for e in errors), errors


def test_paseo_example_waits_for_worker_ready_on_linux():
    hosts = {h["name"]: h for h in rc.load(EXAMPLE)["hosts"]}
    assert hosts["vps-hub"]["readiness"]["log_pattern"] == "Worker ready"
    assert all("timeout_s" in hosts[n]["readiness"] for n in ("vps-hub", "dann", "vps-primary", "mac", "bigmac"))


def test_service_without_kill_mode_is_refused(tmp_path):
    errors = errors_for(tmp_path, WITH_SERVICE.replace('kill_mode = "control-group"\n', ""))
    assert any("kill_mode" in e for e in errors)


def test_paseo_example_allow_is_linux_only():
    data = rc.load(EXAMPLE)
    (allow,) = data["quiet"]["allow"]
    assert allow["hosts"] == ["vps-hub", "dann", "vps-primary"]
    assert allow["unit"] == "paseo.service" and allow["parent"] == "plugin-process.js"


def test_docs_full_example_is_valid(tmp_path):
    doc = (ROOT / "docs/rollout.md").read_text()
    blocks = doc.split("```toml\n")
    assert len(blocks) == 2, "docs/rollout.md has exactly one toml example"
    code, result = run_json("--repo", str(write(tmp_path, blocks[1].split("```", 1)[0]).parent.parent))
    assert code == 0, result
    assert result["order"] == ["vps", "bigmac"]


def test_validate_never_runs_a_check_command(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the validator must not run commands")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    report, order = rc.validate(rc.load(EXAMPLE))
    assert not report.errors and order[-1] == "bigmac"


def test_text_output_names_the_order(tmp_path, capsys):
    assert rc.main(["--repo", str(write(tmp_path, MINIMAL).parent.parent)]) == 0
    assert "vps -> bigmac" in capsys.readouterr().out
