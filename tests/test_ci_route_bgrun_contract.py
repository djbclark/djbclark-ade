"""Issue #1144: the way `bgrun` consumes `load-watch ci route` must never skip a host-pressure gate.

`bgrun` (site-private-djbclark, not part of this repository) asks `ci route` for a macOS job and, on an accepted
`route:gate` pair, runs it here: gate `16` checks the load alone (no `load-watch admit`), and `bypass` sets the load
wait to 0. So whatever this repository prints must already account for memory pressure. These tests run that caller
code in bash against the real `load-watch` CLI: a copy of it everywhere, and the installed one where it exists.
"""
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LW = REPO / "bin" / "load-watch"
INSTALLED_BGRUN = Path.home() / "ops" / "site-private-djbclark" / "bin" / "bgrun"

# Copied from bgrun's `bg_mac_route` (read 2026-12-01).
MIRRORED_MAC_ROUTE = r"""
bg_mac_route() {
  local answer route gate failures
  [ "$bg_ci_platform" = macos ] && [ "$(uname -s)" = Darwin ] || return 1
  local slow=()
  [ "${BG_CI_SLOW:-0}" = 1 ] && slow=(--slow)
  answer=$("$lw" ci route "$top" --job "$bg_ci_job" --platform macos "${slow[@]}" 2>/dev/null) || return 1
  IFS=$'\t' read -r route gate failures <<< "$answer"
  case "$route:$gate" in local:16|wait:16|local:bypass) bg_mac_gate=$gate; return 0 ;; esac
  return 1
}
"""

# bgrun's two lines that turn the gate into the load wait (`wait_s=0` skips every load and memory check).
CALLER = r"""
lw=$1 top=$2 bg_ci_job=$3 bg_ci_platform=macos bg_mac_gate=
uname() { echo Darwin; }   # the fallback is macOS only; this lets Linux CI exercise the same caller code
%s
if bg_mac_route; then
  wait_s="${BG_LOAD_WAIT:-900}"
  [ "$bg_mac_gate" = 16 ] && wait_s=900
  [ "$bg_mac_gate" = bypass ] && wait_s=0
  echo "local gate=$bg_mac_gate wait_s=$wait_s"
else
  echo ci-first
fi
"""

CALM = {"LW_FAKE_LOAD1": "3", "LW_FAKE_CHURN": "1000", "LW_FAKE_FREE_MB": "8000", "LW_FAKE_PAGEINS": "5",
        "LW_FAKE_SWAPINS": "0"}
PRESSURE = {
    "pageins": {"LW_FAKE_PAGEINS": "9000"},
    "corroborated-pageins": {"LW_FAKE_PAGEINS": "1500", "LW_FAKE_SWAPINS": "50"},
    "swapins": {"LW_FAKE_SWAPINS": "900"},
    "free-memory": {"LW_FAKE_FREE_MB": "100"},
    "compressor": {"LW_FAKE_CHURN": "90000"},
    "high-load": {"LW_FAKE_LOAD1": "40"},
}
HISTORIES = {
    "two-failures": ("failure", "failure"),
    "two-cancelled": ("cancelled", "cancelled"),
    "five-failures": ("failure",) * 5,
    "slow": ("slow",),
}


def installed_mac_route():
    m = re.search(r"^bg_mac_route\(\) \{\n.*?^\}\n", INSTALLED_BGRUN.read_text(), re.M | re.S)
    assert m, "bgrun no longer defines bg_mac_route: re-read its `ci route` contract and update this test"
    return m.group(0)


@pytest.fixture(params=["mirrored", "installed"])
def mac_route(request):
    if request.param == "mirrored":
        return MIRRORED_MAC_ROUTE
    if not INSTALLED_BGRUN.is_file():
        pytest.skip("no installed bgrun on this host")
    return installed_mac_route()


def environment(tmp_path, readings):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LW_", "BG_"))}
    env.update(LW_STATE_DIR=str(tmp_path / "state"), LW_REGISTRY=str(tmp_path / "ci-only.tsv"), **readings)
    return env


def record(tmp_path, results):
    for n, result in enumerate(results):
        r = subprocess.run([str(LW), "ci", "record", str(tmp_path), "--platform", "macos", "--job", "build",
                            "--attempt", f"run-{n}", "--result", result],
                           capture_output=True, text=True, timeout=30, env=environment(tmp_path, {}))
        assert r.returncode == 0, r.stderr


def bgrun_decides(tmp_path, mac_route, readings):
    r = subprocess.run(["bash", "-c", CALLER % mac_route, "bgrun", str(LW), str(tmp_path), "build"],
                       capture_output=True, text=True, timeout=30, env=environment(tmp_path, readings))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.mark.parametrize("history", list(HISTORIES))
def test_a_calm_host_gets_the_load_gated_fallback_and_never_an_ungated_one(tmp_path, mac_route, history):
    record(tmp_path, HISTORIES[history])
    assert bgrun_decides(tmp_path, mac_route, CALM) == "local gate=16 wait_s=900"


@pytest.mark.parametrize("hot", list(PRESSURE))
@pytest.mark.parametrize("history", list(HISTORIES))
def test_host_pressure_wins_over_any_failure_history(tmp_path, mac_route, history, hot):
    record(tmp_path, HISTORIES[history])
    assert bgrun_decides(tmp_path, mac_route, {**CALM, **PRESSURE[hot]}) == "ci-first"


def test_load_wait_zero_cannot_turn_a_pressured_fallback_into_an_ungated_run(tmp_path, mac_route):
    record(tmp_path, HISTORIES["two-failures"])
    hot = {**CALM, **PRESSURE["pageins"], "BG_LOAD_WAIT": "0"}
    assert bgrun_decides(tmp_path, mac_route, hot) == "ci-first"


def test_capacity_results_never_open_the_local_fallback(tmp_path, mac_route):
    record(tmp_path, ("capacity", "capacity", "capacity"))
    assert bgrun_decides(tmp_path, mac_route, CALM) == "ci-first"


def test_the_caller_harness_does_see_a_bypass(tmp_path, mac_route):
    """Guard on the harness itself: an old-style `local bypass` answer is what skips the gate."""
    stub = tmp_path / "old-load-watch"
    stub.write_text("#!/bin/sh\nprintf 'local\\tbypass\\t2\\n'\n")
    stub.chmod(0o755)
    r = subprocess.run(["bash", "-c", CALLER % mac_route, "bgrun", str(stub), str(tmp_path), "build"],
                       capture_output=True, text=True, timeout=30, env=environment(tmp_path, {}))
    if "local:bypass" not in mac_route:
        pytest.skip("this bgrun no longer accepts bypass at all")
    assert r.stdout.strip() == "local gate=bypass wait_s=0"


def test_single_failure_stays_ci_first(tmp_path, mac_route):
    """R3 regression: one hosted failure must never open the local fallback."""
    record(tmp_path, ("failure",))
    assert bgrun_decides(tmp_path, mac_route, CALM) == "ci-first"


def test_unreadable_git_config_fails_closed_for_local_denied(tmp_path, mac_route):
    """B2 regression: git config returning != 0/1 must deny local fallback, not silently allow it."""
    repo_dir = tmp_path / "neutral-worktree"
    repo_dir.mkdir()
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True, text=True)
    (repo_dir / ".git" / "config").write_text("[corrupt\n")
    for idx in (0, 1):
        r_rec = subprocess.run([str(LW), "ci", "record", str(repo_dir), "--platform", "macos", "--job", "lifecycle",
                                "--attempt", f"run-{idx}", "--result", "failure"],
                               capture_output=True, text=True, timeout=30, env=environment(repo_dir, {}), check=False)
        assert r_rec.returncode == 0, r_rec.stderr
    r = subprocess.run([str(LW), "ci", "route", str(repo_dir), "--job", "lifecycle", "--platform", "macos"],
                       capture_output=True, text=True, timeout=30, env=environment(repo_dir, CALM), check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith("wait\tdenied\t")
    r_bg = subprocess.run(["bash", "-c", CALLER % mac_route, "bgrun", str(LW), str(repo_dir), "lifecycle"],
                          capture_output=True, text=True, timeout=30, env=environment(repo_dir, CALM), check=False)
    assert r_bg.returncode == 0, r_bg.stderr
    assert r_bg.stdout.strip() == "ci-first"


def _init_repo(repo_dir: Path, branch: str, remote_url: str, *, track_remote: str = "origin", detach: bool = False):
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(repo_dir)], check=True, capture_output=True, text=True)
    for k, v in (("user.name", "Test"), ("user.email", "t@example.invalid")):
        subprocess.run(["git", "-C", str(repo_dir), "config", k, v], check=True, capture_output=True, text=True)
    (repo_dir / "f").write_text("x\n")
    subprocess.run(["git", "-C", str(repo_dir), "add", "f"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "--no-verify", "-m", "init"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo_dir), "remote", "add", track_remote, remote_url], check=True, capture_output=True, text=True)
    if track_remote:
        subprocess.run(["git", "-C", str(repo_dir), "config", f"branch.{branch}.remote", track_remote], check=True, capture_output=True, text=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", f"branch.{branch}.merge", f"refs/heads/{branch}"], check=True, capture_output=True, text=True)
    if detach:
        sha = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo_dir), "checkout", "--detach", sha], check=True, capture_output=True, text=True)


@pytest.mark.parametrize("branch,remote_url,detach", [
    ("main", "https://github.com/frdminc/sudo-secretspec.git", False),
    ("sudo-main", "https://github.com/frdminc/sudo-secretspec.git", False),
    ("release/v1", "https://github.com/frdminc/sudo-secretspec.git", False),
    ("release-1", "https://github.com/frdminc/sudo-secretspec.git", False),
    ("feat/x", "https://github.com/frdminc/sudo-secretspec.git", True),
    ("feat/x", "https://github.com/stranger/sudo-secretspec.git", False),
], ids=["main", "sudo-main", "release-slash", "release-dash", "detached-head", "fork-remote"])
def test_hosted_only_branch_detached_head_or_fork_remote_denied_locally(tmp_path, mac_route, branch, remote_url, detach):
    """R3 regression: hosted-only branches, detached HEADs/tags, and fork remotes must never go local."""
    repo_dir = tmp_path / "sudo-secretspec"
    _init_repo(repo_dir, branch, remote_url, detach=detach)
    for idx in (0, 1):
        r_rec = subprocess.run([str(LW), "ci", "record", str(repo_dir), "--platform", "macos", "--job", "tests-macos",
                                "--attempt", f"run-{idx}", "--result", "failure"],
                               capture_output=True, text=True, timeout=30, env=environment(repo_dir, {}), check=False)
        assert r_rec.returncode == 0, r_rec.stderr
    r = subprocess.run([str(LW), "ci", "route", str(repo_dir), "--job", "tests-macos", "--platform", "macos"],
                       capture_output=True, text=True, timeout=30, env=environment(repo_dir, CALM), check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith("wait\tdenied\t")
    r_bg = subprocess.run(["bash", "-c", CALLER % mac_route, "bgrun", str(LW), str(repo_dir), "tests-macos"],
                          capture_output=True, text=True, timeout=30, env=environment(repo_dir, CALM), check=False)
    assert r_bg.returncode == 0, r_bg.stderr
    assert r_bg.stdout.strip() == "ci-first"


def test_trusted_same_repo_feature_branch_allowed_after_two_failures(tmp_path, mac_route):
    """Trusted feature branch of an opted-in repo still routes local 16 when calm after >=2 failures."""
    repo_dir = tmp_path / "sudo-secretspec"
    _init_repo(repo_dir, "feat/ok", "https://github.com/frdminc/sudo-secretspec.git")
    for idx in (0, 1):
        r_rec = subprocess.run([str(LW), "ci", "record", str(repo_dir), "--platform", "macos", "--job", "tests-macos",
                                "--attempt", f"run-{idx}", "--result", "failure"],
                               capture_output=True, text=True, timeout=30, env=environment(repo_dir, {}), check=False)
        assert r_rec.returncode == 0, r_rec.stderr
    r = subprocess.run([str(LW), "ci", "route", str(repo_dir), "--job", "tests-macos", "--platform", "macos"],
                       capture_output=True, text=True, timeout=30, env=environment(repo_dir, CALM), check=False)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "local\t16\t2"
