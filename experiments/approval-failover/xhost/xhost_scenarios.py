"""Ordered fixture scenarios. The CLI renders a plan and never connects to a host."""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, dataclass

import xhost_manifest as manifest
from xhost_ledger import State, pair_pairs


@dataclass(frozen=True)
class Step:
    name: str
    roles: tuple[str, ...]
    action: str
    expected: tuple[tuple[str, object], ...] = ()


@dataclass(frozen=True)
class Action:
    role: str
    operation: str


def step(name, roles, action, **expected):
    return Step(name, tuple(roles), action, tuple(expected.items()))


# Each backend action operates only on the named fixture roles and uses a fresh
# decision ID per case. A retry or reconciliation reuses that case's original ID.
SCENARIOS = (
    step("0", "ABC", "qualify-stock-discovery", stock_discovery=True,
         peer_receipt=State.RECEIPT_RECORDED.value, effects=1),
    step("1", "ABC", "deliver-duplicates-in-reverse-order",
         routes=("peer", "nats"), commits=(State.COMMITTED.value, State.ALREADY_COMMITTED.value),
         receipts=1, effects=1),
    step("2a", "ABC", "cut-jetstream-and-stop-leader",
         nats_cut_observed=True, stopped_leader=True, reachable_voters=2,
         peer_commit=State.COMMITTED.value),
    step("2b", "ABC", "cut-peer-restore-and-drain",
         peer_cut_observed=True, nats_redelivered=True, peer_caught_up=True,
         receipts=1, effects=1),
    step("3", "ABC", "isolate-voter-and-rejoin",
         cut_observed=True, listener_up=True, cached_status_only=True, isolated_sink_calls=0,
         majority_commit=State.COMMITTED.value, reconcile=State.ALREADY_COMMITTED.value),
    step("4a", "BC", "lose-sink-reply-after-apply",
         first_result=State.SINK_REPLY_LOST.value, retry=State.RECEIPT_RECORDED.value,
         same_effect_id=True, same_receipt=True, effects=1),
    step("4b", "AB", "lose-approval-reply-after-commit",
         first_result=State.COMMIT_UNKNOWN.value, reconcile=State.ALREADY_COMMITTED.value,
         same_decision_id=True),
    step("5a", "ABC", "revoke-and-restore-stale-worker",
         witness_advanced=True, stale_worker=State.STALE.value, stale_sink_calls=0),
    step("5b", "ABC", "restore-all-voters",
         witness_outside_snapshots=True, restored_ledger=State.QUARANTINED.value, sink_calls=0),
)
CLEANUP = step("6", "ABC", "cleanup",
               owned_processes_only=True, fixture_ports_closed=True, service_baseline_matches=True)

# W is the independent witness. The calling fixture controller binds the role
# names to owned process handles, never to unrestricted host commands.
ACTIONS = {
    "0": (Action("A", "inspect-stock-peer"), Action("B", "inspect-stock-peer"),
          Action("C", "verify-private-bootstrap"), Action("B", "deliver-and-receipt-peer-probe"),
          Action("W", "advance-witness")),
    "1": (Action("B", "deliver-peer-first"), Action("W", "advance-witness"),
          Action("A", "redeliver-same-envelope-nats"), Action("B", "record-once"),
          Action("W", "advance-witness"), Action("C", "count-receipts-and-effects")),
    "2a": (Action("A", "cut-nats-link"), Action("controller", "stop-owned-leader"),
           Action("controller", "verify-two-voters"), Action("B", "commit-via-peer"),
           Action("W", "advance-witness")),
    "2b": (Action("C", "cut-peer-relay"), Action("B", "observe-peer-link-cut"),
           Action("controller", "restore-fixture-links-and-voters"), Action("B", "drain-original-deliveries"),
           Action("W", "advance-witness"), Action("C", "count-receipts-and-effects")),
    "3": (Action("controller", "isolate-one-voter"), Action("controller", "probe-isolated-voter"),
          Action("B", "commit-on-majority"), Action("W", "advance-witness"),
          Action("controller", "rejoin-voter"), Action("B", "reconcile-original-id")),
    "4a": (Action("B", "commit-sink-reply-case"), Action("W", "advance-witness"),
           Action("C", "arm-owned-sink-reply-loss"), Action("B", "apply-and-replay-original-effect"),
           Action("W", "advance-witness"), Action("C", "count-effects")),
    "4b": (Action("B", "commit-with-approval-reply-loss"), Action("W", "advance-witness"),
           Action("B", "reconcile-original-id")),
    "5a": (Action("controller", "snapshot-pre-revocation"), Action("B", "commit-revocation"),
           Action("W", "advance-witness"), Action("B", "record-post-revocation-receipt"),
           Action("W", "advance-witness"), Action("controller", "restore-one-stale-worker"),
           Action("B", "probe-stale-worker")),
    "5b": (Action("controller", "restore-voter-snapshots"), Action("W", "verify-witness-unrestored"),
           Action("B", "probe-quarantine")),
    "6": (Action("controller", "stop-owned-processes"), Action("controller", "check-ports-and-baseline")),
}


def plan(config):
    findings = [f for f in manifest.validate(config) if f.severity == "error"]
    if findings:
        raise ValueError("\n".join(f.line() for f in findings))
    return {"fixture_id": config["fixture_id"], "status": "planned",
            "steps": [{**asdict(case), "expected": dict(case.expected),
                       "actions": [asdict(action) for action in ACTIONS[case.name]]}
                      for case in (*SCENARIOS, CLEANUP)]}


def run_actions(config, invoke, *, timeout_seconds, clock=time.monotonic):
    """Sequence fixture commands via an injected controller and check its observations.

    invoke(case_id, action, deadline) returns the observations added by that
    action. It must keep decision/effect IDs stable within the case and honor
    the absolute deadline. Output is classified as synthetic.
    """
    def execute(case, end):
        evidence = {}
        readies = {}
        for action in ACTIONS[case.name]:
            if case is not CLEANUP and clock() >= end:
                raise _EvidenceError("deadline exceeded")
            result = invoke(case.name, action, end)
            if not isinstance(result, dict):
                raise _EvidenceError("action evidence must be an object")
            if action.operation == "inspect-stock-peer":
                if result.get("stock_discovery") is not True:
                    raise _EvidenceError("native stock discovery did not qualify")
                readies[action.role] = result.get("ready", {})
                if action.role == "B":
                    pair_pairs(readies, config["peers"]["pins"])
                    evidence["readies"] = readies
                    evidence["stock_discovery"] = True
                continue
            if any(evidence[k] != result[k] for k in evidence.keys() & result.keys()):
                raise _EvidenceError("conflicting action evidence")
            evidence.update(result)
            for key, value in case.expected:
                if key in result and (type(result[key]) is not type(value) or result[key] != value):
                    raise _EvidenceError(f"required observation different: {key}")
        return evidence

    return run_synthetic(config, execute, timeout_seconds=timeout_seconds, clock=clock)


def run_synthetic(config, execute, *, timeout_seconds, clock=time.monotonic):
    """Drive the cases against an injected synthetic backend.

    The backend receives (step, absolute monotonic deadline) and must honor the
    deadline, including on cleanup. It returns observations derived from the
    fixture. A caller cannot use this function's result as cross-host evidence.
    """
    plan(config)
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 240 * 60:
        raise ValueError("timeout_seconds must be between 1 and 14400")
    deadline = clock() + timeout_seconds
    exercise_end = deadline - min(30, timeout_seconds / 10)
    results = []

    def perform(case):
        started = clock()
        end = deadline if case is CLEANUP else exercise_end
        if case is not CLEANUP and started >= end:
            results.append({"step": case.name, "status": "failed", "reason": "deadline exceeded"})
            return False
        try:
            evidence = execute(case, end)
            if not isinstance(evidence, dict):
                raise _EvidenceError("backend evidence must be an object")
            for key, value in case.expected:
                seen = evidence.get(key)
                if type(seen) is not type(value) or seen != value:
                    raise _EvidenceError(f"required observation missing or different: {key}")
            if case.name == "0":
                pair_pairs(evidence["readies"], config["peers"]["pins"])
            if case.name == "3" and evidence.get("isolated_result") not in {
                State.NO_QUORUM.value, State.COMMIT_UNKNOWN.value,
            }:
                raise _EvidenceError("an isolated voter cannot confirm approval")
            if clock() > end:
                raise _EvidenceError("deadline exceeded")
        except (LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            # Backend exceptions can carry host addresses or process argv.
            reason = str(exc) if type(exc) is _EvidenceError else type(exc).__name__
            results.append({"step": case.name, "status": "failed", "reason": reason})
            return False
        results.append({"step": case.name, "status": "verified-synthetic",
                        "elapsed_seconds": round(clock() - started, 3)})
        return True

    completed = False
    try:
        completed = all(perform(case) for case in SCENARIOS)
    finally:
        cleaned = perform(CLEANUP)
    return {"fixture_id": config["fixture_id"],
            "status": "verified-synthetic" if completed and cleaned else "failed", "steps": results}


class _EvidenceError(ValueError):
    """A local validation message safe to include in the report."""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    try:
        result = plan(manifest.load(args.manifest))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
