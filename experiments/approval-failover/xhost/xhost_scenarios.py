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
    observes: tuple[str, ...]


def step(name, roles, action, **expected):
    return Step(name, tuple(roles), action, tuple(expected.items()))


def action(role, operation, *observes):
    return Action(role, operation, observes)


# Each backend action operates only on the named fixture roles and uses a fresh
# decision ID per case. A retry or reconciliation reuses that case's original ID.
SCENARIOS = (
    step("0", "ABC", "qualify-stock-discovery", stock_discovery=True, private_bootstrap_verified=True,
         peer_receipt=State.RECEIPT_RECORDED.value, effects=1),
    step("1", "ABC", "deliver-duplicates-in-reverse-order",
         routes=("peer", "nats"), commits=(State.COMMITTED.value, State.ALREADY_COMMITTED.value),
         receipts=1, effects=1),
    step("2a", "ABC", "cut-jetstream-and-stop-leader",
         nats_cut_observed=True, stopped_leader=True, reachable_voters=2,
         peer_commit=State.COMMITTED.value),
    step("2b", "ABC", "cut-peer-restore-and-drain",
         relay_closed=True, peer_cut_observed=True, fixture_links_restored=True,
         nats_redelivered=True, peer_caught_up=True,
         receipts=1, effects=1),
    step("3", "ABC", "isolate-voter-and-rejoin",
         cut_observed=True, listener_up=True, cached_status_only=True, isolated_sink_calls=0,
         majority_commit=State.COMMITTED.value, reconcile=State.ALREADY_COMMITTED.value),
    step("4a", "BC", "lose-sink-reply-after-apply",
         sink_case_commit=State.COMMITTED.value, reply_loss_armed=True,
         first_result=State.SINK_REPLY_LOST.value, retry=State.RECEIPT_RECORDED.value,
         same_effect_id=True, same_receipt=True, effects=1),
    step("4b", "AB", "lose-approval-reply-after-commit",
         first_result=State.COMMIT_UNKNOWN.value, reconcile=State.ALREADY_COMMITTED.value,
         same_decision_id=True),
    step("5a", "ABC", "revoke-and-restore-stale-worker",
         snapshot_recorded=True, epoch_advanced=True, post_revocation_receipt=State.RECEIPT_RECORDED.value,
         stale_worker_restored=True, stale_worker=State.STALE.value, stale_sink_calls=0),
    step("5b", "ABC", "restore-all-voters",
         voters_restored=True, witness_outside_snapshots=True,
         restored_ledger=State.QUARANTINED.value, sink_calls=0),
)
CLEANUP = step("6", "ABC", "cleanup",
               owned_processes_only=True, fixture_ports_closed=True, service_baseline_matches=True)

# W is the independent witness. The calling fixture controller binds the role
# names to owned process handles, never to unrestricted host commands.
ADVANCE = action("W", "advance-witness", "witness_advanced")
COUNTS = action("C", "count-receipts-and-effects", "receipts", "effects")
ACTIONS = {
    "0": (action("A", "inspect-stock-peer", "stock_discovery", "ready"),
          action("B", "inspect-stock-peer", "stock_discovery", "ready"),
          action("C", "verify-private-bootstrap", "private_bootstrap_verified"),
          action("B", "deliver-and-receipt-peer-probe", "peer_receipt", "effects"), ADVANCE),
    "1": (action("B", "deliver-peer-first", "first_commit"), ADVANCE,
          action("A", "redeliver-same-envelope-nats", "duplicate_commit"),
          action("B", "record-once", "routes", "commits"), ADVANCE, COUNTS),
    "2a": (action("A", "cut-nats-link", "nats_cut_observed"),
           action("controller", "stop-owned-leader", "stopped_leader"),
           action("controller", "verify-two-voters", "reachable_voters"),
           action("B", "commit-via-peer", "peer_commit"), ADVANCE),
    "2b": (action("C", "cut-peer-relay", "relay_closed"),
           action("B", "observe-peer-link-cut", "peer_cut_observed"),
           action("controller", "restore-fixture-links-and-voters", "fixture_links_restored"),
           action("B", "drain-original-deliveries", "nats_redelivered", "peer_caught_up"), ADVANCE, COUNTS),
    "3": (action("controller", "isolate-one-voter", "cut_observed"),
          action("controller", "probe-isolated-voter", "listener_up", "cached_status_only",
                 "isolated_sink_calls", "isolated_result"),
          action("B", "commit-on-majority", "majority_commit"), ADVANCE,
          action("controller", "rejoin-voter", "voter_rejoined"), action("B", "reconcile-original-id", "reconcile")),
    "4a": (action("B", "commit-sink-reply-case", "sink_case_commit"), ADVANCE,
           action("C", "arm-owned-sink-reply-loss", "reply_loss_armed"),
           action("B", "apply-and-replay-original-effect", "first_result", "retry", "same_effect_id", "same_receipt"),
           ADVANCE, action("C", "count-effects", "effects")),
    "4b": (action("B", "commit-with-approval-reply-loss", "first_result"), ADVANCE,
           action("B", "reconcile-original-id", "reconcile", "same_decision_id")),
    "5a": (action("controller", "snapshot-pre-revocation", "snapshot_recorded"),
           action("B", "commit-revocation", "epoch_advanced"), ADVANCE,
           action("B", "record-post-revocation-receipt", "post_revocation_receipt"), ADVANCE,
           action("controller", "restore-one-stale-worker", "stale_worker_restored"),
           action("B", "probe-stale-worker", "stale_worker", "stale_sink_calls")),
    "5b": (action("controller", "restore-voter-snapshots", "voters_restored"),
           action("W", "verify-witness-unrestored", "witness_outside_snapshots"),
           action("B", "probe-quarantine", "restored_ledger", "sink_calls")),
    "6": (action("controller", "stop-owned-processes", "owned_processes_only"),
          action("controller", "check-ports-and-baseline", "fixture_ports_closed", "service_baseline_matches")),
}
ACTION_EXPECTED = {
    "witness_advanced": True, "first_commit": State.COMMITTED.value,
    "duplicate_commit": State.ALREADY_COMMITTED.value, "voter_rejoined": True,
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

    invoke(case_id, action, deadline) returns the exact observations named by
    the action. Steps 2a/2b and steps 5a/5b share their respective case IDs.
    IDs are stable across each case and the callback must honor the deadline.
    Output is synthetic.
    """
    def execute(case, end):
        evidence = {}
        readies = {}
        expected = {**ACTION_EXPECTED, **dict(case.expected)}
        case_id = case.name[0] if case.name in ("2a", "2b", "5a", "5b") else case.name
        for action in ACTIONS[case.name]:
            if case is not CLEANUP and clock() >= end:
                raise _EvidenceError("deadline exceeded")
            result = invoke(case_id, action, end)
            if not isinstance(result, dict) or set(result) != set(action.observes):
                raise _EvidenceError(f"missing or unexpected observations for {action.operation}")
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
            for key, value in expected.items():
                if key in result and (type(result[key]) is not type(value) or result[key] != value):
                    raise _EvidenceError(f"required observation different: {key}")
            if "isolated_result" in result and result["isolated_result"] not in {
                State.NO_QUORUM.value, State.COMMIT_UNKNOWN.value,
            }:
                raise _EvidenceError("an isolated voter cannot confirm approval")
            evidence.update(result)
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
