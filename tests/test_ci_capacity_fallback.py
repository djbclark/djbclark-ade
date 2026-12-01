"""Fixture tests for shared CI runner capacity fallback (bin/ci_capacity_fallback.py & load-watch ci fallback)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bin"))

import ci_capacity_fallback as ccf  # noqa: E402

HEAD_A = "3a37b5ad0123456789abcdef0123456789abcdef"
HEAD_B = "999999990123456789abcdef0123456789abcdef"


def _make_pressure(**overrides) -> ccf.HostPressure:
    base = dict(
        cores=10,
        load1_per_core=1.2,
        compressor_churn_pages_s=5000.0,
        pageins_s=10.0,
        available_mb=12000.0,
        swapins_s=0.0,
        foreground_stall_ms=20.0,
        ui_responsive=True,
        tart_running=False,
        container_running=False,
    )
    base.update(overrides)
    return ccf.HostPressure(**base)


def _make_spec(**overrides) -> ccf.JobSpec:
    base = dict(
        repo="frdminc/sudo-secretspec",
        head_sha=HEAD_A,
        job="macos-install-purge",
        runner_label="macos-26",
        peak_ram_mb=4096.0,
        peak_cores=2.0,
        duration_min=9.2,  # rounds up to 10 billable minutes
        isolated_vm_kind="tart",
        isolated_vm_available=True,
        uses_secrets=False,
        has_environment=False,
        has_write_permissions=False,
        event="pull_request",
    )
    base.update(overrides)
    return ccf.JobSpec(**base)


def _write_fake_approval_gate(tmp_path: Path, script_body: str) -> Path:
    p = tmp_path / "approval-gate"
    p.write_text("#!/usr/bin/env python3\n" + script_body, encoding="utf-8")
    p.chmod(0o755)
    return p


# ------------------------------------------------------------------ 1. classification & config


def test_shipped_policy_loads_and_validates():
    pol = ccf.load_policy()
    assert pol.initial_hosted_attempts == 2
    assert pol.cooldown_seconds == 300
    assert pol.post_cooldown_hosted_attempts == 1
    assert pol.approval_gate_name == "load-watch-ci-warpbuild-fallback"
    assert "frdminc" in pol.allowed_orgs
    assert any(s.sku == "warp-macos-26-arm64-6x" for s in pol.skus)
    assert any(s.sku == "warp-ubuntu-2404-x64-4x" for s in pol.skus)


def test_classify_capacity_vs_test_failure_vs_running_success():
    """Evidence fixture mirroring frdminc/sudo-secretspec PR 19 run 46606736210 attempts 1-7 vs attempt 8."""
    # Attempts 1-7: zero steps + no-hosted-runner annotation -> capacity (even when conclusion is cancelled or failure).
    cap_cancelled = ccf.classify_ci_attempt({
        "status": "completed",
        "conclusion": "cancelled",
        "steps": [],
        "annotations": [{"message": "The job was not acquired by runner; no hosted runner available for macos-26."}],
    })
    assert cap_cancelled.classification == "capacity"
    assert cap_cancelled.steps_executed == 0
    assert cap_cancelled.capacity_signal is True

    cap_failure = ccf.classify_ci_attempt({
        "status": "completed",
        "conclusion": "failure",
        "steps_count": 0,
        "annotation": "Unable to acquire a runner due to runner capacity exhaustion.",
    })
    assert cap_failure.classification == "capacity"

    # Real test failure (steps executed > 0): NEVER classified as capacity even if logs mention "capacity".
    real_fail = ccf.classify_ci_attempt({
        "status": "completed",
        "conclusion": "failure",
        "steps": [{"name": "Run pytest", "status": "completed", "started_at": "2026-12-01T10:00:00Z"}],
        "annotation": "test_runner_capacity failed with AssertionError",
    })
    assert real_fail.classification == "test_failure"
    assert real_fail.steps_executed == 1

    # Failure with 0 steps but NO capacity annotation fails closed to test_failure.
    zero_step_non_cap = ccf.classify_ci_attempt({
        "status": "completed",
        "conclusion": "failure",
        "steps": [],
        "annotation": "Invalid workflow YAML syntax",
    })
    assert zero_step_non_cap.classification == "test_failure"

    # Attempt 8 acquiring/running -> running (never replayed).
    running = ccf.classify_ci_attempt({"status": "in_progress", "conclusion": None, "steps": []})
    assert running.classification == "running"

    # Completed success -> success (never replayed).
    ok = ccf.classify_ci_attempt({
        "status": "completed",
        "conclusion": "success",
        "steps": [{"name": "Test", "status": "completed", "started_at": "2026-12-01T10:01:00Z"}],
    })
    assert ok.classification == "success"

    # Ordinary cancellation without capacity signal -> cancelled (not capacity).
    plain_cancel = ccf.classify_ci_attempt({
        "status": "completed",
        "conclusion": "cancelled",
        "steps": [],
        "annotation": "Superseded by newer commit push",
    })
    assert plain_cancel.classification == "cancelled"


# ------------------------------------------------------------------ 2. exact-head provenance & no replay


def test_exact_head_isolation_and_never_replay_running_or_success(tmp_path):
    pol = ccf.load_policy()
    store = ccf.CapacityStore(tmp_path / "state")
    spec = _make_spec(head_sha=HEAD_A)

    # Attempts on an OLDER head (HEAD_B) must never affect HEAD_A.
    for i in range(1, 4):
        store.record_attempt(
            repo=spec.repo, head_sha=HEAD_B, job=spec.job,
            attempt_id=f"old-{i}", source="github_hosted", classification="capacity", observed_at=1000.0 + i,
        )
    d0 = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=_make_pressure(), now=2000.0)
    assert d0["action"] == "retry_hosted"
    assert d0["attempt_number"] == 1
    assert d0["hosted_capacity_attempts"] == 0

    # Running attempt on exact HEAD_A -> noop_running (never replay).
    store.record_attempt(
        repo=spec.repo, head_sha=HEAD_A, job=spec.job,
        attempt_id="att-running", source="github_hosted", classification="running", observed_at=2010.0,
    )
    d_run = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=_make_pressure(), now=2020.0)
    assert d_run["action"] == "noop_running"
    assert d_run["running_attempt_id"] == "att-running"

    # Transition same attempt_id to success -> noop_already_passed (never replay).
    store.record_attempt(
        repo=spec.repo, head_sha=HEAD_A, job=spec.job,
        attempt_id="att-running", source="github_hosted", classification="success", observed_at=2050.0,
    )
    d_ok = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=_make_pressure(), now=2060.0)
    assert d_ok["action"] == "noop_already_passed"

    # Real test failure on HEAD_B -> report_test_failure (never triggers capacity fallback).
    store.record_attempt(
        repo=spec.repo, head_sha=HEAD_B, job=spec.job,
        attempt_id="att-fail", source="github_hosted", classification="test_failure", observed_at=2100.0,
    )
    d_tf = ccf.decide_capacity_fallback(_make_spec(head_sha=HEAD_B), policy=pol, store=store, now=2110.0)
    assert d_tf["action"] == "report_test_failure"

    # Short/invalid SHA rejected fail-closed.
    with pytest.raises(ValueError, match="40-hex"):
        ccf.decide_capacity_fallback(_make_spec(head_sha="3a37b5ad"), policy=pol, store=store, now=2110.0)


# ------------------------------------------------------------------ 3. 2 initial attempts -> local VM vs cooldown + final hosted


def test_two_initial_attempts_then_admitted_local_isolated_vm(tmp_path):
    pol = ccf.load_policy()
    store = ccf.CapacityStore(tmp_path / "state")
    spec = _make_spec(isolated_vm_kind="tart", isolated_vm_available=True)

    # Attempt 1 -> retry_hosted (2 of 2).
    store.record_attempt(
        repo=spec.repo, head_sha=HEAD_A, job=spec.job,
        attempt_id="a1", source="github_hosted", classification="capacity", observed_at=1000.0,
    )
    d1 = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=_make_pressure(), now=1010.0)
    assert d1["action"] == "retry_hosted"
    assert d1["attempt_number"] == 2

    # Attempt 2 -> local isolated VM admitted with low UI impact & labeled local evidence.
    store.record_attempt(
        repo=spec.repo, head_sha=HEAD_A, job=spec.job,
        attempt_id="a2", source="github_hosted", classification="capacity", observed_at=1050.0,
    )
    d2 = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=_make_pressure(), now=1060.0)
    assert d2["action"] == "run_local_isolated_vm"
    assert d2["vm_kind"] == "tart"
    assert d2["evidence_label"] == "local-isolated-vm"
    assert d2["local_ui_prediction"]["admitted"] is True
    assert d2["local_ui_prediction"]["ui_impact"] == "low"
    assert d2["auto_quit"] is False


def test_local_ui_refusal_reasons_and_5min_cooldown_to_final_hosted(tmp_path):
    pol = ccf.load_policy()
    store = ccf.CapacityStore(tmp_path / "state")
    spec = _make_spec(isolated_vm_kind="tart", isolated_vm_available=True, peak_ram_mb=6000.0)

    for i, ts in enumerate((1000.0, 1060.0), 1):
        store.record_attempt(
            repo=spec.repo, head_sha=HEAD_A, job=spec.job,
            attempt_id=f"a{i}", source="github_hosted", classification="capacity", observed_at=ts,
        )

    # Case A: foreground unresponsive + tight RAM + container conflict -> NOT admitted -> cooldown_wait.
    hot = _make_pressure(available_mb=5000.0, foreground_stall_ms=420.0, container_running=True)
    d_wait = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=hot, now=1180.0)
    assert d_wait["action"] == "cooldown_wait"
    assert d_wait["wait_seconds"] == 180  # 300 - (1180 - 1060)
    assert d_wait["next_action"] == "retry_hosted_final"
    reasons = d_wait["local_ui_prediction"]["reasons"]
    assert any(r.startswith("vm-conflict:container-running") for r in reasons)
    assert any(r.startswith("foreground-unresponsive:") for r in reasons)
    assert any(r.startswith("predicted-ram:") for r in reasons)

    # Case B: after 5-minute cooldown (1060 + 300 = 1360) -> one last hosted attempt (attempt 3).
    d_final = ccf.decide_capacity_fallback(spec, policy=pol, store=store, pressure=hot, now=1360.0)
    assert d_final["action"] == "retry_hosted_final"
    assert d_final["attempt_number"] == 3


# ------------------------------------------------------------------ 4. post-cooldown WarpBuild options & token auto-dispatch


def test_post_cooldown_present_options_with_optional_closures_and_no_auto_quit(tmp_path):
    pol = ccf.load_policy()
    store = ccf.CapacityStore(tmp_path / "state")
    spec = _make_spec(peak_ram_mb=6000.0, duration_min=9.2)

    for i, ts in enumerate((1000.0, 1060.0, 1400.0), 1):
        store.record_attempt(
            repo=spec.repo, head_sha=HEAD_A, job=spec.job,
            attempt_id=f"a{i}", source="github_hosted", classification="capacity", observed_at=ts,
        )

    tight = _make_pressure(available_mb=5500.0)  # predicted_avail = -500 MB (deficit 1500 MB)
    apps = [
        ccf.AppClosureCandidate(app="Paseo", bundle_id="sh.paseo.app", rss_mb=3200.0, protected=True),
        ccf.AppClosureCandidate(app="Orion", bundle_id="com.kagi.kagimacOS", rss_mb=2400.0, cpu_pct=12.5, protected=False),
        ccf.AppClosureCandidate(app="Slack", bundle_id="com.tinyspeck.slackmacgap", rss_mb=900.0, cpu_pct=3.0, protected=False),
    ]
    closed_token = lambda gate, now: ccf.TokenCheck(False, gate, "token-closed-or-denied")

    dec = ccf.decide_capacity_fallback(
        spec, policy=pol, store=store, pressure=tight, app_candidates=apps,
        token_checker=closed_token, now=1500.0,
    )
    assert dec["action"] == "present_options"
    assert dec["auto_dispatch_blocked_by"] == "token-closed-or-denied"
    assert dec["auto_quit"] is False
    by_opt = {o["id"]: o for o in dec["options"]}
    assert set(by_opt) == {"warpbuild", "local_isolated_vm", "defer"}

    wb = by_opt["warpbuild"]
    assert wb["eligible"] is True
    assert wb["sku"] == "warp-macos-26-arm64-6x"
    assert wb["billed_minutes"] == 10  # ceil(9.2)
    assert wb["estimated_cost_usd"] == 0.8

    loc = by_opt["local_isolated_vm"]
    assert loc["admitted"] is False
    assert loc["auto_quit"] is False
    assert loc["evidence_label"] == "local-isolated-vm"
    # Protected app (Paseo) excluded; Orion clears 1500 MB RAM deficit; auto_quit strictly False.
    closures = loc["optional_app_closures"]
    assert [c["app"] for c in closures] == ["Orion", "Slack"]
    assert closures[0]["would_clear_ram_deficit"] is True
    assert closures[1]["would_clear_ram_deficit"] is False
    assert all(c["auto_quit"] is False for c in closures)


def test_active_token_defaults_to_warpbuild_with_scope_expiry_budget_and_dedup(tmp_path):
    pol = ccf.load_policy()
    store = ccf.CapacityStore(tmp_path / "state")
    spec = _make_spec(duration_min=10.0)  # 10 min * $0.08 = $0.80

    for i, ts in enumerate((1000.0, 1060.0, 1400.0), 1):
        store.record_attempt(
            repo=spec.repo, head_sha=HEAD_A, job=spec.job,
            attempt_id=f"a{i}", source="github_hosted", classification="capacity", observed_at=ts,
        )

    # Real subprocess check against a fixture approval-gate binary (no live root grant touched!).
    # Deliberately emits an extra secret-looking noise field to prove it is never logged or echoed.
    fake_gate = _write_fake_approval_gate(
        tmp_path,
        """
import sys
assert sys.argv[1:] == ["check", "--gate", "load-watch-ci-warpbuild-fallback"]
print("ttl=1800")
print("expires_epoch=5000")
print("nonce=deadbeef0123456789abcdef01234567")
""",
    )
    checker = lambda g, t: ccf.check_approval_gate_token(g, now=t, gate_bin=fake_gate, home=tmp_path)

    # First dispatch -> auto-dispatches to compatible WarpBuild SKU.
    d_auto = ccf.decide_capacity_fallback(
        spec, policy=pol, store=store, pressure=_make_pressure(available_mb=2000.0),
        token_checker=checker, now=1500.0,
    )
    assert d_auto["action"] == "dispatch_warpbuild_auto"
    assert d_auto["sku"] == "warp-macos-26-arm64-6x"
    assert d_auto["estimated_cost_usd"] == 0.8
    assert d_auto["dispatch_detail"]["budget_remaining_after_usd"] == 9.2
    # Token hygiene: raw nonce must NEVER appear in output or persisted dispatch ledger!
    assert "deadbeef0123456789abcdef01234567" not in json.dumps(d_auto)
    assert "deadbeef0123456789abcdef01234567" not in store.dispatches_path.read_text(encoding="utf-8")

    # Second call on the exact same (repo, head_sha, job) -> dedup hit, never double-dispatches!
    d_dup = ccf.decide_capacity_fallback(
        spec, policy=pol, store=store, pressure=_make_pressure(available_mb=2000.0),
        token_checker=checker, now=1510.0,
    )
    assert d_dup["action"] == "noop_already_dispatched"

    # Expired token fails closed to present_options (even on a fresh head_sha).
    spec_b = _make_spec(head_sha=HEAD_B, duration_min=10.0)
    for i, ts in enumerate((1000.0, 1060.0, 1400.0), 1):
        store.record_attempt(
            repo=spec_b.repo, head_sha=HEAD_B, job=spec_b.job,
            attempt_id=f"b{i}", source="github_hosted", classification="capacity", observed_at=ts,
        )
    d_exp = ccf.decide_capacity_fallback(
        spec_b, policy=pol, store=store, pressure=_make_pressure(available_mb=2000.0),
        token_checker=checker, now=5000.0,  # expires_epoch == now -> expired
    )
    assert d_exp["action"] == "present_options"
    assert d_exp["auto_dispatch_blocked_by"] == "token-expired"


@pytest.mark.parametrize(("overrides", "expected_block"), [
    ({"repo": "djbclark/djbclark-ade"}, "ineligible:owner-not-allowed-org:djbclark"),
    ({"uses_secrets": True}, "ineligible:job-uses-secrets"),
    ({"has_environment": True}, "ineligible:job-uses-environment"),
    ({"has_write_permissions": True}, "ineligible:job-has-write-permissions"),
    ({"event": "pull_request_target"}, "ineligible:disallowed-event:pull_request_target"),
    ({"runner_label": "windows-latest"}, "ineligible:no-compatible-sku:windows-latest"),
    ({"duration_min": 30.0}, "over-single-job-budget"),  # 30 * 0.08 = $2.40 > $2.00 cap
])
def test_scope_and_budget_guards_block_auto_dispatch(tmp_path, overrides, expected_block):
    pol = ccf.load_policy()
    store = ccf.CapacityStore(tmp_path / "state")
    spec = _make_spec(**overrides)
    for i, ts in enumerate((1000.0, 1060.0, 1400.0), 1):
        store.record_attempt(
            repo=spec.repo, head_sha=spec.head_sha, job=spec.job,
            attempt_id=f"c{i}", source="github_hosted", classification="capacity", observed_at=ts,
        )
    open_token = lambda g, t: ccf.TokenCheck(True, g, "token-active", ttl_s=600, expires_epoch=int(t) + 600)
    dec = ccf.decide_capacity_fallback(
        spec, policy=pol, store=store, pressure=_make_pressure(available_mb=2000.0),
        token_checker=open_token, now=1500.0,
    )
    assert dec["action"] == "present_options"
    assert dec["auto_dispatch_blocked_by"] == expected_block


def test_monthly_budget_cap_blocks_when_exhausted(tmp_path):
    pol = ccf.CapacityPolicy(**{**ccf.load_policy().__dict__, "monthly_budget_usd": 1.0, "max_single_job_usd": 1.0})
    store = ccf.CapacityStore(tmp_path / "state")
    open_token = lambda g, t: ccf.TokenCheck(True, g, "token-active", ttl_s=600, expires_epoch=int(t) + 600)

    # First job spends $0.80 (within $1.00 monthly cap).
    spec1 = _make_spec(head_sha=HEAD_A, duration_min=10.0)
    for i, ts in enumerate((1000.0, 1060.0, 1400.0), 1):
        store.record_attempt(repo=spec1.repo, head_sha=HEAD_A, job=spec1.job, attempt_id=f"m1-{i}",
                             source="github_hosted", classification="capacity", observed_at=ts)
    d1 = ccf.decide_capacity_fallback(spec1, policy=pol, store=store, pressure=_make_pressure(available_mb=2000.0),
                                      token_checker=open_token, now=1500.0)
    assert d1["action"] == "dispatch_warpbuild_auto"

    # Second job ($0.80) would push monthly total to $1.60 > $1.00 -> blocked!
    spec2 = _make_spec(head_sha=HEAD_B, duration_min=10.0)
    for i, ts in enumerate((1000.0, 1060.0, 1400.0), 1):
        store.record_attempt(repo=spec2.repo, head_sha=HEAD_B, job=spec2.job, attempt_id=f"m2-{i}",
                             source="github_hosted", classification="capacity", observed_at=ts)
    d2 = ccf.decide_capacity_fallback(spec2, policy=pol, store=store, pressure=_make_pressure(available_mb=2000.0),
                                      token_checker=open_token, now=1510.0)
    assert d2["action"] == "present_options"
    assert d2["auto_dispatch_blocked_by"] == "over-monthly-budget"


# ------------------------------------------------------------------ 5. CLI & load-watch integration


def test_load_watch_ci_record_and_fallback_cli_end_to_end(tmp_path):
    state_dir = tmp_path / "lw-state"
    pressure_file = tmp_path / "pressure.json"
    pressure_file.write_text(json.dumps({
        "pressure": {
            "cores": 10,
            "load1_per_core": 1.0,
            "compressor_churn_pages_s": 1000.0,
            "pageins_s": 2.0,
            "available_mb": 14000.0,
            "swapins_s": 0.0,
            "foreground_stall_ms": 15.0,
            "ui_responsive": True,
        }
    }), encoding="utf-8")

    env = {
        **os.environ,
        "LW_STATE_DIR": str(state_dir),
        "ADE_APPROVAL_GATE_BIN": str(tmp_path / "nonexistent-gate"),
    }
    lw = str(REPO / "bin" / "load-watch")
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    # Record 2 hosted capacity attempts through `load-watch ci record --result capacity --head ...`.
    for idx, ts in enumerate((1000.0, 1060.0), 1):
        r = subprocess.run(
            [lw, "ci", "record", str(repo_dir), "--platform", "macos", "--job", "macos-install-purge",
             "--attempt", f"run-{idx}", "--result", "capacity",
             "--repo", "frdminc/sudo-secretspec", "--head", HEAD_A, "--now", str(ts)],
            capture_output=True, text=True, env=env, timeout=20,
        )
        assert r.returncode == 0, r.stderr

    # Legacy `load-watch ci route` does NOT treat `capacity` as a test failure count!
    r_route = subprocess.run(
        [lw, "ci", "route", str(repo_dir), "--platform", "macos", "--job", "macos-install-purge"],
        capture_output=True, text=True, env=env, timeout=20,
    )
    assert r_route.returncode == 0
    assert r_route.stdout.strip() == "ci\t-\t0"

    # `load-watch ci fallback` reads those 2 exact-head capacity attempts and admits isolated local VM!
    r_fb = subprocess.run(
        [lw, "ci", "fallback", "--repo", "frdminc/sudo-secretspec", "--head", HEAD_A,
         "--job", "macos-install-purge", "--runner-label", "macos-26",
         "--vm-kind", "tart", "--vm-available", "--pressure-json", str(pressure_file),
         "--now", "1070.0"],
        capture_output=True, text=True, env=env, timeout=20,
    )
    assert r_fb.returncode == 0, r_fb.stderr
    out = json.loads(r_fb.stdout)
    assert out["action"] == "run_local_isolated_vm"
    assert out["evidence_label"] == "local-isolated-vm"
    assert out["hosted_capacity_attempts"] == 2
    assert stat.S_IMODE((state_dir / "ci-capacity-attempts.json").stat().st_mode) == 0o600
