"""Issue #1144: public rates, shared runner-pool cooldown, host signals, app savings and trusted dispatch."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bin"))
import ci_capacity_fallback as cc  # noqa: E402

SHA = "a" * 40
POLICY = cc.load_policy(REPO / "config" / "ci-capacity.toml")


def test_public_rates_and_one_sku_per_os_version():
    skus = {label: s for s in POLICY.skus for label in s.hosted_labels}
    mac = skus["macos-26"]
    assert (mac.sku, mac.vcpus, mac.ram_gb, mac.rate_per_min_usd) == ("warp-macos-26-arm64-6x", 6, 14, 0.08)
    assert skus["macos-15"].sku == "warp-macos-15-arm64-6x"
    assert skus["ubuntu-22.04"].sku == "warp-ubuntu-2204-x64-4x"
    assert skus["ubuntu-latest"].rate_per_min_usd == 0.008
    assert not any("latest" in s.sku for s in POLICY.skus)
    assert all("warpbuild.com/docs/ci/cloud-runners" in s.rate_source for s in POLICY.skus)


def _spec(job, label, **extra):
    return cc.JobSpec(repo="frdminc/x", head_sha=SHA, job=job, runner_label=label, peak_ram_mb=1000.0, peak_cores=1.0,
                      duration_min=5.0, **extra)


def _record(store, job, label, at):
    store.record_attempt(repo="frdminc/x", head_sha=SHA, job=job, attempt_id=f"{job}-1", source="github_hosted",
                         classification="capacity", observed_at=at, runner_label=label)


def _decide(store, job, label, now):
    spec = _spec(job, label)
    return cc.decide_capacity_fallback(spec, store=store, policy=POLICY, now=now, record_dispatch=False)


def test_pool_cooldown_is_shared_between_matrix_jobs_only_within_the_pool(tmp_path):
    store = cc.CapacityStore(tmp_path)
    _record(store, "py311", "macos-26", 1000.0)
    assert store.list_attempts("frdminc/x", SHA, "py311")[0]["runner_label"] == "macos-26"
    held = _decide(store, "py312", "macos-latest", 1100.0)  # macos-latest is mapped to the macos-26 pool
    assert (held["action"], held["cooldown_scope"], held["wait_seconds"], held["next_action"]) == (
        "cooldown_wait", "runner-pool", 200, "retry_hosted")
    assert _decide(store, "linux", "ubuntu-latest", 1100.0)["action"] == "retry_hosted"
    assert _decide(store, "py312", "macos-26", 1301.0)["action"] == "retry_hosted"
    assert _decide(store, "py311", "macos-26", 1100.0)["action"] == "retry_hosted"  # its own immediate retry


def test_a_record_without_a_label_shares_nothing(tmp_path):
    store = cc.CapacityStore(tmp_path)
    _record(store, "py311", None, 1000.0)
    assert _decide(store, "py312", "macos-26", 1001.0)["action"] == "retry_hosted"


def _predict(**signals):
    pressure = cc.HostPressure(cores=10, load1_per_core=0.1, compressor_churn_pages_s=0.0, pageins_s=0.0,
                               available_mb=32000.0, swapins_s=0.0, foreground_stall_ms=1.0, ui_responsive=True, **signals)
    spec = _spec("j", "macos-26", isolated_vm_available=True)
    return cc.predict_local_ui_impact(pressure, spec, POLICY)


@pytest.mark.parametrize("signal,bad", [
    ("event_loop_delay_ms", 500.0), ("swap_used_fraction", 0.99), ("compressor_fraction", 0.8),
    ("cpu_speed_limit_pct", 50.0), ("psi_cpu_some_avg10", 90.0), ("psi_memory_some_avg10", 40.0),
    ("psi_io_some_avg10", 90.0), ("psi_io_some_avg10", "high"), ("swap_used_fraction", float("nan"))])
def test_each_host_signal_refuses_local_admission(signal, bad):
    calm = _predict()
    assert calm.admitted, calm.reasons
    assert not _predict(**{signal: bad}).admitted


def test_collectors_report_only_what_the_host_says(tmp_path):
    (tmp_path / "cpu").write_text("some avg10=12.50 avg60=1.00 avg300=0.10 total=5\n")
    (tmp_path / "memory").write_text("garbage\n")
    linux = cc.collect_host_signals(proc_pressure=tmp_path, platform="linux")
    assert set(linux) == {"event_loop_delay_ms", "psi_cpu_some_avg10"}
    assert linux["psi_cpu_some_avg10"] == 12.5
    answers = {
        "vm.swapusage": "total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)\n",
        "/usr/bin/vm_stat": "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                            "Pages occupied by compressor: 65536.\n",
        "hw.memsize": str(4 * 1024**3) + "\n",
        "therm": "Note: No thermal warning level has been recorded\n",
    }
    mac = cc.collect_host_signals(platform="darwin", run=lambda argv: answers.get(argv[-1]))
    assert (mac["swap_used_fraction"], mac["compressor_fraction"]) == (0.5, 0.25)
    assert "cpu_speed_limit_pct" not in mac
    assert cc.parse_cpu_speed_limit("\tCPU_Speed_Limit \t= 70\n") == 70.0


def test_app_savings_reads_gui_hog_history_for_named_apps_only(tmp_path):
    import gui_hog as gh

    path = gh.events_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({
        "t": "2026-12-01T00:00:00Z", "event": "freeze-result", "bundle_id": "com.example.app", "app": {"name": "Example"},
        "cores_before": c, "rss_mb": 500, "held_s": 600}) + "\n" for c in (1.0, 3.0)))
    path.chmod(0o600)
    got = cc.estimate_app_closure_savings(tmp_path, ["example", "Other"], now=1796083200.0 + 3600)
    assert got["auto_quit"] is False
    assert got["apps"][0] == {"app": "example", "evidence": "freeze-history", "samples": 2,
                              "cores_freed_est": 2.0, "rss_held_mb": 500.0}
    assert got["apps"][1]["evidence"] == "none"
    assert got["apps"][1]["cores_freed_est"] is None


REPO_SS = "frdminc/sudo-secretspec"
GOOD = dict(repo=REPO_SS, head_sha=SHA, branch="feat/x", workflow="test.yml", job="tests-macos",
            runner_label="warp-macos-26-arm64-6x", timeout_minutes=20)
MERGE = "d" * 40


def test_the_shipped_opt_in_rows():
    rows = {(o.workflow, o.fallback_jobs, o.local_allowed) for o in POLICY.opt_ins if o.repo == REPO_SS}
    assert rows == {("test.yml", ("tests-macos",), True), ("sdks.yml", ("swift",), True),
                    ("test-boundary.yml", ("lifecycle",), False)}
    assert all(o.hosted_only_branches == ("main", "sudo-main") and o.runner_labels == ("warp-macos-26-arm64-6x",)
               for o in POLICY.opt_ins)


def test_dispatch_plan_pins_the_sha_and_job_and_runs_nothing():
    plan = cc.plan_trusted_dispatch(POLICY, **GOOD)
    assert (plan["executes"], plan["job"], plan["local_allowed"]) == (False, "tests-macos", True)
    assert (plan["contract"], plan["contract_version"]) == ("ade-ci-fallback-dispatch/v1", 1)
    assert plan["argv"][:8] == ["gh", "workflow", "run", "test.yml", "--repo", REPO_SS, "--ref", "feat/x"]
    assert set(plan["inputs"]) == {"expected_sha", "runner_label", "timeout_minutes", "fallback_job"}
    assert "fallback_job=tests-macos" in plan["argv"] and f"expected_sha={SHA}" in plan["argv"]
    merged = cc.plan_trusted_dispatch(POLICY, **GOOD, source_sha=MERGE)
    assert f"source_sha={MERGE}" in merged["argv"]


@pytest.mark.parametrize("change", [
    {"head_sha": "abc123"}, {"head_sha": "main"}, {"branch": "-x"}, {"branch": "refs/pull/1/head"}, {"branch": "a..b"},
    {"branch": "release/1.0"}, {"branch": "main"}, {"branch": "sudo-main"}, {"workflow": "other.yml"},
    {"repo": "someone/sudo-secretspec"}, {"job": "swift"}, {"job": ""}, {"source_sha": "HEAD"}, {"source_sha": SHA},
    {"runner_label": "warp-macos-15-arm64-6x"}, {"runner_label": "self-hosted"}, {"timeout_minutes": 0},
    {"timeout_minutes": 26}, {"timeout_minutes": True}])
def test_dispatch_plan_refuses(change):
    with pytest.raises(ValueError):
        cc.plan_trusted_dispatch(POLICY, **{**GOOD, **change})


def test_dispatch_plan_cli_refuses_with_a_nonzero_exit():
    r = subprocess.run([str(REPO / "bin" / "ci-capacity-fallback"), "dispatch-plan", "--repo", REPO_SS, "--head", SHA,
                        "--branch", "x", "--workflow", "test.yml", "--job", "swift",
                        "--runner-label", "warp-macos-26-arm64-6x", "--timeout-minutes", "5"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    assert "fallback jobs" in r.stderr + r.stdout


@pytest.mark.parametrize("job,denied", [
    ("lifecycle", True), ("lifecycle (macos-26)", True), ("cargo test --features test-boundary", True),
    ("tests-macos", False), ("swift", False)])
def test_local_denied_jobs(job, denied):
    assert POLICY.local_denied([REPO_SS], job) is denied
    assert POLICY.local_denied(["git@host/someone/sudo-secretspec.git"], job) is denied
    assert POLICY.local_denied(["frdminc/other"], job) is False


def test_decide_never_offers_the_local_vm_for_a_denied_job(tmp_path):
    store = cc.CapacityStore(tmp_path)
    pressure = cc.HostPressure(cores=10, load1_per_core=0.1, compressor_churn_pages_s=0.0, pageins_s=0.0,
                               available_mb=32000.0, swapins_s=0.0, foreground_stall_ms=1.0, ui_responsive=True)
    actions = {}
    for job in ("tests-macos", "lifecycle"):
        for n in ("1", "2"):
            store.record_attempt(repo=REPO_SS, head_sha=SHA, job=job, attempt_id=n, source="github_hosted",
                                 classification="capacity", observed_at=1000.0)
        spec = cc.JobSpec(repo=REPO_SS, head_sha=SHA, job=job, runner_label="macos-26", peak_ram_mb=1000.0,
                          peak_cores=1.0, duration_min=5.0, isolated_vm_available=True,
                          uses_secrets=False, has_environment=False, has_write_permissions=False,
                          from_fork=False, event="pull_request", branch="feat/test")
        got = cc.decide_capacity_fallback(spec, store=store, policy=POLICY, pressure=pressure, now=1001.0,
                                          record_dispatch=False)
        actions[job] = got["action"]
    assert actions == {"tests-macos": "run_local_isolated_vm", "lifecycle": "cooldown_wait"}


def test_ci_route_answers_denied_for_a_local_forbidden_job(tmp_path):
    top = tmp_path / "checkout"
    top.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "feat/test", str(top)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "remote", "add", "origin", "git@github.com:frdminc/sudo-secretspec.git"],
                   check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "config", "branch.feat/test.remote", "origin"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "config", "branch.feat/test.merge", "refs/heads/feat/test"], check=True, timeout=30)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LW_", "BG_"))}
    env.update(LW_STATE_DIR=str(tmp_path / "state"), LW_FAKE_LOAD1="1", LW_FAKE_CHURN="1", LW_FAKE_FREE_MB="9000",
               LW_FAKE_PAGEINS="1", LW_FAKE_SWAPINS="0")
    got = {}
    for job in ("lifecycle", "tests-macos"):
        base = [str(REPO / "bin" / "load-watch"), "ci"]
        tail = [str(top), "--job", job, "--platform", "macos"]
        for n in ("1", "2"):
            subprocess.run(base + ["record"] + tail + ["--attempt", n, "--result", "failure"], check=True, env=env,
                           timeout=30, capture_output=True)
        got[job] = subprocess.run(base + ["route"] + tail, capture_output=True, text=True, env=env,
                                  timeout=30, check=False).stdout.split()[:2]
    assert got == {"lifecycle": ["wait", "denied"], "tests-macos": ["local", "16"]}


def _guard_script():
    doc = (REPO / "docs" / "ci-runners.md").read_text()
    block = re.search(r"        run: \|\n((?:          .*\n)+)", doc).group(1)
    return "".join(line[10:] + "\n" for line in block.splitlines())


NONE = {"EXPECTED_SHA": "", "RUNNER": "", "MINUTES": "", "JOB": "", "SOURCE_SHA": ""}


@pytest.mark.parametrize("change,ok,runner", [
    ({}, True, True), ({"SOURCE_SHA": MERGE}, True, True),
    (NONE, True, False), ({**NONE, "EVENT": "pull_request"}, True, False),
    ({**NONE, "REF_NAME": "main"}, True, False),
    ({"EVENT": "pull_request"}, False, False), ({"RUNNER": ""}, False, False), ({"JOB": ""}, False, False),
    ({"MINUTES": ""}, False, False), ({**NONE, "SOURCE_SHA": MERGE}, False, False),
    ({"JOB": "lifecycle"}, False, False), ({"EXPECTED_SHA": "b" * 40}, False, False),
    ({"EXPECTED_SHA": "main", "RUN_SHA": "main"}, False, False), ({"REF_TYPE": "tag"}, False, False),
    ({"REF_NAME": "release/2"}, False, False), ({"REF_NAME": "main"}, False, False),
    ({"REF_NAME": "sudo-main"}, False, False), ({"RUNNER": "warp-macos-26-arm64-12x"}, False, False),
    ({"MINUTES": "26"}, False, False), ({"MINUTES": "1; id"}, False, False),
    ({"SOURCE_SHA": MERGE, "FAKE_PARENTS": "c" * 40}, False, False),
    ({"SOURCE_SHA": MERGE, "FAKE_PARENTS": f"{SHA} {'c' * 40}"}, False, False),
    ({"SOURCE_SHA": MERGE, "FAKE_FOUND": "0"}, False, False), ({"SOURCE_SHA": "main"}, False, False)])
def test_the_documented_guard_script(tmp_path, change, ok, runner):
    out = tmp_path / "out"
    out.write_text("")
    gh = tmp_path / "fake-gh"
    gh.write_text('#!/bin/sh\ncase "$*" in */git/commits/*) echo "$FAKE_PARENTS" ;; *) echo "$FAKE_FOUND" ;; esac\n')
    gh.chmod(0o755)
    # Inject fake gh via shell function + explicit path env var so PATH (and installed guards) stay untouched.
    script = 'gh() { "$FAKE_GH" "$@"; }\n' + _guard_script()
    env = {"PATH": os.environ["PATH"], "FAKE_GH": str(gh), "GITHUB_OUTPUT": str(out), "EVENT": "workflow_dispatch",
           "REPO": REPO_SS, "REF_TYPE": "branch", "REF_NAME": "feat/x", "RUN_SHA": SHA, "EXPECTED_SHA": SHA,
           "RUNNER": "warp-macos-26-arm64-6x", "MINUTES": "20", "JOB": "tests-macos", "SOURCE_SHA": "",
           "FAKE_PARENTS": f"{'c' * 40} {SHA}", "FAKE_FOUND": "1", **change}
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30, check=False)
    assert (r.returncode == 0) is ok, r.stderr
    written = out.read_text()
    assert ("runner=" in written) is runner
    if runner:
        assert f"checkout={change.get('SOURCE_SHA') or SHA}" in written


@pytest.mark.parametrize("overrides,expected_reason", [
    ({"from_fork": True}, "fork-pr-not-local"),
    ({"from_fork": None}, "unattested-fork-status"),
    ({"event": "pull_request_target"}, "pull-request-target-not-local"),
    ({"uses_secrets": True}, "hosted-only-job"),
    ({"has_environment": True}, "hosted-only-job"),
    ({"has_write_permissions": True}, "hosted-only-job"),
    ({"branch": "sudo-main"}, "hosted-only-branch"),
    ({"branch": "main"}, "hosted-only-branch"),
    ({"branch": "release/v1"}, "hosted-only-branch"),
    ({"branch": "refs/tags/v1.0.0"}, "hosted-only-branch"),
], ids=["fork", "unattested-fork", "pr-target", "secrets", "env", "write-perm",
        "sudo-main", "main", "release-branch", "tag-ref"])
def test_decide_refuses_local_for_untrusted_or_hosted_only_heads(tmp_path, overrides, expected_reason):
    store = cc.CapacityStore(tmp_path / "state")
    for idx in (1, 2):
        store.record_attempt(
            repo=REPO_SS, head_sha=SHA, job="tests-macos", attempt_id=f"a{idx}",
            source="github_hosted", classification="capacity", observed_at=1000.0 + idx,
            runner_label="macos-26",
        )
    base_spec = {
        "repo": REPO_SS, "head_sha": SHA, "job": "tests-macos", "runner_label": "macos-26",
        "isolated_vm_kind": "tart", "isolated_vm_available": True,
        "uses_secrets": False, "has_environment": False, "has_write_permissions": False,
        "from_fork": False, "event": "pull_request", "branch": "feat/ok",
    }
    base_spec.update(overrides)
    spec = cc.JobSpec(**base_spec)
    calm = cc.HostPressure(
        cores=10, load1_per_core=0.5, compressor_churn_pages_s=100.0,
        pageins_s=1.0, available_mb=24000.0, swapins_s=0.0,
        foreground_stall_ms=5.0, ui_responsive=True,
    )
    dec = cc.decide_capacity_fallback(spec, policy=POLICY, store=store, pressure=calm, now=1010.0)
    assert dec["action"] != "run_local_isolated_vm"
    assert expected_reason in dec["local_ui_prediction"]["reasons"]
    if expected_reason == "hosted-only-branch":
        # Hosted-only branches must also stay ineligible for WarpBuild after final hosted retry.
        store.record_attempt(
            repo=REPO_SS, head_sha=SHA, job="tests-macos", attempt_id="a3",
            source="github_hosted", classification="capacity", observed_at=2000.0,
            runner_label="macos-26",
        )
        dec2 = cc.decide_capacity_fallback(spec, policy=POLICY, store=store, pressure=calm, now=2500.0)
        assert not dec2["warpbuild"]["eligible"]
        assert any("hosted-only-branch" in r for r in dec2["warpbuild"]["reasons"])


# --- #1179: PR #1168 R3 follow-ups (N1-N4, pre-claim workflow check, 422 release-dispatch) -----------------


@pytest.mark.parametrize("url,expected", [
    ("https://github.com/frdminc/sudo-secretspec.git", True),
    ("https://github.com/frdminc/sudo-secretspec/", True),
    ("ssh://git@github.com/frdminc/sudo-secretspec.git", True),
    ("git@github.com:frdminc/sudo-secretspec.git", True),
    ("https://evil.example/github.com/frdminc/sudo-secretspec.git", False),
    ("https://notgithub.com/frdminc/sudo-secretspec.git", False),
    ("https://github.com.evil.example/frdminc/sudo-secretspec.git", False),
    ("git@notgithub.com:frdminc/sudo-secretspec.git", False),
    ("file:///tmp/github.com/frdminc/sudo-secretspec", False),
    ("https://github.com/fork-user/sudo-secretspec.git", False),
    ("https://github.com/frdminc/sudo-secretspec/extra", False),
    ("https://github.com/frdminc/sudo-secretspec?foo=1", False),
    ("https://github.com:evil/frdminc/sudo-secretspec", False),
])
def test_n2_trusted_local_remote_is_strictly_host_anchored(url, expected):
    assert POLICY.trusted_local_remote(["frdminc/sudo-secretspec"], url) is expected


def _load_watch_module():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("lw_1179", str(REPO / "bin" / "load-watch"))
    spec = importlib.util.spec_from_loader("lw_1179", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _init_repo_with_commit(top: Path, branch: str, remote_url: str, *, track_remote: str | None = None,
                           track_merge: str | None = None) -> None:
    top.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(top)], check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "config", "user.email", "t@example.invalid"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "config", "user.name", "t"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "remote", "add", "origin", remote_url], check=True, timeout=30)
    (top / "f.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(top), "add", "f.txt"], check=True, timeout=30)
    subprocess.run(["git", "-C", str(top), "commit", "-q", "--no-verify", "-m", "init"], check=True, timeout=30)
    if track_remote is not None:
        subprocess.run(["git", "-C", str(top), "config", f"branch.{branch}.remote", track_remote], check=True, timeout=30)
    if track_merge is not None:
        subprocess.run(["git", "-C", str(top), "config", f"branch.{branch}.merge", track_merge], check=True, timeout=30)


def test_n1_n4_ci_route_local_denied_refs_pull_no_upstream_and_detached_head(tmp_path):
    lw = _load_watch_module()
    origin_ok = "git@github.com:frdminc/sudo-secretspec.git"

    # 1. Opted-in repo with trusted refs/heads/ tracking remote -> allowed.
    ok_dir = tmp_path / "ok"
    _init_repo_with_commit(ok_dir, "feat/ok", origin_ok, track_remote="origin", track_merge="refs/heads/feat/ok")
    assert lw.ci_route_local_denied(ok_dir, "tests-macos") is False

    # 2. N1: gh pr checkout style refs/pull/N/head tracking origin -> denied!
    pr_dir = tmp_path / "pr-checkout"
    _init_repo_with_commit(pr_dir, "pr-42", origin_ok, track_remote="origin", track_merge="refs/pull/42/head")
    assert lw.ci_route_local_denied(pr_dir, "tests-macos") is True

    # 3. N1: non-opted-in repo with refs/pull/N/head -> denied too!
    other_pr = tmp_path / "other-pr"
    _init_repo_with_commit(other_pr, "pr-7", "git@github.com:djbclark/some-other-repo.git",
                           track_remote="origin", track_merge="refs/pull/7/head")
    assert lw.ci_route_local_denied(other_pr, "tests-macos") is True

    # 4. N1: opted-in repo branch with no upstream tracking ref -> denied!
    no_up = tmp_path / "no-upstream"
    _init_repo_with_commit(no_up, "feat/local-only", origin_ok)
    assert lw.ci_route_local_denied(no_up, "tests-macos") is True

    # 5. N1: opted-in repo branch tracking "." (local-only remote) -> denied!
    dot_dir = tmp_path / "dot-remote"
    _init_repo_with_commit(dot_dir, "feat/dot", origin_ok, track_remote=".", track_merge="refs/heads/feat/dot")
    assert lw.ci_route_local_denied(dot_dir, "tests-macos") is True

    # 6. N4: detached HEAD is denied EVEN when caller supplies an explicit non-hosted-only --branch!
    det_dir = tmp_path / "detached"
    _init_repo_with_commit(det_dir, "feat/ok", origin_ok, track_remote="origin", track_merge="refs/heads/feat/ok")
    subprocess.run(["git", "-C", str(det_dir), "checkout", "-q", "--detach", "HEAD"], check=True, timeout=30)
    assert lw.ci_route_local_denied(det_dir, "tests-macos", branch="feat/ok") is True

    # 7. N4: stricter of observed and claimed branch — on main with --branch feat/ok, or on feat/ok with --branch main!
    main_dir = tmp_path / "on-main"
    _init_repo_with_commit(main_dir, "main", origin_ok, track_remote="origin", track_merge="refs/heads/main")
    assert lw.ci_route_local_denied(main_dir, "tests-macos", branch="feat/ok") is True
    assert lw.ci_route_local_denied(ok_dir, "tests-macos", branch="main") is True

    # 8. L4: non-git directory named after an opted-in repo cannot prove upstream trust -> denied!
    plain_dir = tmp_path / "sudo-secretspec"
    plain_dir.mkdir()
    assert lw.ci_route_local_denied(plain_dir, "tests-macos") is True


@pytest.mark.parametrize("overrides,expected_reason", [
    ({"uses_secrets": None}, "unattested-secrets"),
    ({"has_environment": None}, "unattested-environment"),
    ({"has_write_permissions": None}, "unattested-write-permissions"),
    ({"branch": None}, "missing-branch"),
    ({"branch": ""}, "missing-branch"),
    ({"event": ""}, "missing-event"),
    ({"event": "issue_comment"}, "event-not-allowed:issue_comment"),
], ids=["unattested-secrets", "unattested-env", "unattested-write", "branch-none", "branch-empty", "event-empty", "event-issue-comment"])
def test_n3_decide_fails_closed_on_unattested_fields_missing_branch_or_event(tmp_path, overrides, expected_reason):
    store = cc.CapacityStore(tmp_path / "state")
    for idx in (1, 2):
        store.record_attempt(
            repo=REPO_SS, head_sha=SHA, job="tests-macos", attempt_id=f"a{idx}",
            source="github_hosted", classification="capacity", observed_at=1000.0 + idx,
            runner_label="macos-26",
        )
    base_spec = {
        "repo": REPO_SS, "head_sha": SHA, "job": "tests-macos", "runner_label": "macos-26",
        "isolated_vm_kind": "tart", "isolated_vm_available": True,
        "uses_secrets": False, "has_environment": False, "has_write_permissions": False,
        "from_fork": False, "event": "pull_request", "branch": "feat/ok",
    }
    base_spec.update(overrides)
    spec = cc.JobSpec(**base_spec)
    calm = cc.HostPressure(
        cores=10, load1_per_core=0.5, compressor_churn_pages_s=100.0,
        pageins_s=1.0, available_mb=24000.0, swapins_s=0.0,
        foreground_stall_ms=5.0, ui_responsive=True,
    )
    dec = cc.decide_capacity_fallback(spec, policy=POLICY, store=store, pressure=calm, now=1010.0)
    assert dec["action"] != "run_local_isolated_vm"
    assert expected_reason in dec["local_ui_prediction"]["reasons"]
    if expected_reason == "missing-branch":
        q = cc.evaluate_warpbuild_quote(spec, POLICY)
        assert not q.eligible
        assert "ineligible:branch-missing" in q.reasons


def test_1179_dispatch_plan_workflow_file_verification(tmp_path):
    good_wf = tmp_path / "good.yml"
    good_wf.write_text(
        "on:\n"
        "  push:\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      expected_sha: {type: string}\n"
        "      runner_label: {type: string}\n"
        "      timeout_minutes: {type: string}\n"
        "      fallback_job: {type: string}\n"
        "jobs:\n"
        "  test: {}\n"
    )
    bad_wf = tmp_path / "pre-opt-in.yml"
    bad_wf.write_text(
        "on:\n"
        "  push:\n"
        "  # expected_sha runner_label timeout_minutes fallback_job\n"
        "jobs:\n"
        "  test:\n"
        "    env:\n"
        "      expected_sha: fake\n"
    )
    r_ok = subprocess.run(
        [str(REPO / "bin" / "ci-capacity-fallback"), "dispatch-plan",
         "--repo", REPO_SS, "--head", SHA, "--branch", "feat/x", "--workflow", "test.yml",
         "--runner-label", "warp-macos-26-arm64-6x", "--timeout-minutes", "20",
         "--job", "tests-macos", "--workflow-file", str(good_wf)],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert r_ok.returncode == 0, r_ok.stderr
    assert json.loads(r_ok.stdout)["workflow_contract_verified"] is True

    r_bad = subprocess.run(
        [str(REPO / "bin" / "ci-capacity-fallback"), "dispatch-plan",
         "--repo", REPO_SS, "--head", SHA, "--branch", "feat/x", "--workflow", "test.yml",
         "--runner-label", "warp-macos-26-arm64-6x", "--timeout-minutes", "20",
         "--job", "tests-macos", "--workflow-file", str(bad_wf)],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert r_bad.returncode == 2
    assert "ade-ci-fallback-dispatch/v1" in r_bad.stderr

    # Codex P2 / Opus L1: workflow_dispatch inside run: | block scalar, jobs.*.with, or non-on: key must be rejected!
    block_scalar_wf = (
        "on:\n"
        "  push:\n"
        "jobs:\n"
        "  test:\n"
        "    steps:\n"
        "      - run: |\n"
        "          workflow_dispatch:\n"
        "            inputs:\n"
        "              expected_sha: {type: string}\n"
        "              runner_label: {type: string}\n"
        "              timeout_minutes: {type: string}\n"
        "              fallback_job: {type: string}\n"
    )
    ok_bs, missing_bs = cc.verify_workflow_dispatch_contract(block_scalar_wf)
    assert not ok_bs and len(missing_bs) == 4

    split_blocks_wf = (
        "on:\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      expected_sha: {type: string}\n"
        "jobs:\n"
        "  x:\n"
        "    with:\n"
        "      workflow_dispatch:\n"
        "        inputs:\n"
        "          runner_label: a\n"
        "          timeout_minutes: b\n"
        "          fallback_job: c\n"
    )
    ok_sp, missing_sp = cc.verify_workflow_dispatch_contract(split_blocks_wf)
    assert not ok_sp and set(missing_sp) == {"runner_label", "timeout_minutes", "fallback_job"}

    non_on_wf = (
        "true:\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      expected_sha: {type: string}\n"
        "      runner_label: {type: string}\n"
        "      timeout_minutes: {type: string}\n"
        "      fallback_job: {type: string}\n"
    )
    ok_non, _ = cc.verify_workflow_dispatch_contract(non_on_wf)
    assert not ok_non


def test_1179_release_dispatch_unstrands_failed_422_claim_and_restores_budget(tmp_path):
    state_dir = tmp_path / "state"
    store = cc.CapacityStore(state_dir)
    for idx, ts in enumerate((1000.0, 1060.0, 1500.0), 1):
        store.record_attempt(
            repo=REPO_SS, head_sha=SHA, job="tests-macos", attempt_id=f"c{idx}",
            source="github_hosted", classification="capacity", observed_at=ts, runner_label="macos-26",
        )
    spec = cc.JobSpec(
        repo=REPO_SS, head_sha=SHA, job="tests-macos", runner_label="macos-26",
        duration_min=10.0, isolated_vm_available=False,
        uses_secrets=False, has_environment=False, has_write_permissions=False,
        from_fork=False, event="pull_request", branch="feat/x",
    )
    tok = lambda g, t: cc.TokenCheck(True, g, "token-active", ttl_s=600, expires_epoch=int(t) + 600)
    d1 = cc.decide_capacity_fallback(spec, policy=POLICY, store=store, token_checker=tok, now=1600.0)
    assert d1["action"] == "dispatch_warpbuild_auto"
    assert (store.monthly_warpbuild_spend(now=1600.0) or 0.0) > 0.0

    # Stranded claim blocks re-dispatch until released.
    d2 = cc.decide_capacity_fallback(spec, policy=POLICY, store=store, token_checker=tok, now=1610.0)
    assert d2["action"] == "noop_already_dispatched"

    # CLI release-dispatch rolls back the 422 claim cleanly and frees monthly spend.
    r_rel = subprocess.run(
        [str(REPO / "bin" / "ci-capacity-fallback"), "--state-dir", str(state_dir), "release-dispatch",
         "--repo", REPO_SS, "--head", SHA, "--job", "tests-macos", "--reason", "gh-workflow-run-422"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert r_rel.returncode == 0, r_rel.stderr
    rel_out = json.loads(r_rel.stdout)
    assert rel_out["released"] is True
    assert rel_out["status"] == "released"
    assert store.monthly_warpbuild_spend(now=1600.0) == 0.0

    # Second release reports not-found (exit 1).
    r_again = subprocess.run(
        [str(REPO / "bin" / "ci-capacity-fallback"), "--state-dir", str(state_dir), "release-dispatch",
         "--repo", REPO_SS, "--head", SHA, "--job", "tests-macos"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert r_again.returncode == 1
    assert json.loads(r_again.stdout)["status"] == "not-found"

    # Re-running decide after rollback can claim again cleanly.
    d3 = cc.decide_capacity_fallback(spec, policy=POLICY, store=store, token_checker=tok, now=1620.0)
    assert d3["action"] == "dispatch_warpbuild_auto"

