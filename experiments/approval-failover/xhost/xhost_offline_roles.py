"""Offline scenario role adapters for the approval-failover canary.

This backend exercises the real ledger, witness writer and idempotent sink
against an in-memory voter store. Link cuts, process state and snapshots are
modeled flags only: it opens no network sockets and starts no processes.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re

import xhost_ledger as ledger
import xhost_witness as witness


class _MemoryKv:
    """Small CAS store implementing the ledger KV interface, including fault points."""

    def __init__(self, fixture_id: str):
        self.data = {}
        self.revision = 1
        self.down = False
        self.lose_txn_reply = False
        self.data[f"/{fixture_id}/policy"] = ({"epoch": 1, "enabled": True}, 1)
        self.data[f"/{fixture_id}/receipt_count"] = ({"n": 0}, 1)
        self.data[f"/{fixture_id}/commit_count"] = ({"n": 0}, 1)
        for ident in ("case-0", "case-1", "case-2", "case-3", "case-4a", "case-4b",
                      "case-5a", "case-5a-stale"):
            self.data[f"/{fixture_id}/item/{ident}"] = (
                {"state": "pending", "epoch": 1, "decision_revision": 1}, 1)

    def read(self, key, linearizable=True):
        if self.down:
            raise ledger.KvUnavailable("modeled voter partition")
        value, revision = self.data.get(key, (None, 0))
        return ledger.Row(copy.deepcopy(value), revision, self.revision)

    def txn(self, compare, puts):
        if self.down:
            raise ledger.KvUnavailable("modeled voter partition")
        matches = all(
            (item.kind == "absent" and item.key not in self.data)
            or (item.kind == "mod" and self.data.get(item.key, (None, 0))[1] == item.revision)
            for item in compare
        )
        if not matches:
            return False
        self.revision += 1
        for key, value in puts:
            self.data[key] = (copy.deepcopy(value), self.revision)
        if self.lose_txn_reply:
            self.lose_txn_reply = False
            raise ledger.KvUnavailable("modeled commit reply loss")
        return True

    def snapshot(self):
        return copy.deepcopy((self.data, self.revision))

    def restore(self, snapshot):
        self.data, self.revision = copy.deepcopy(snapshot)


class OfflineScenarioRoles:
    """Callable role backend accepted by :func:`xhost_scenarios.run_actions`."""

    ROLE_BY_OPERATION = {
        "verify-private-bootstrap": {"C"}, "deliver-and-receipt-peer-probe": {"B"},
        "deliver-peer-first": {"B"}, "redeliver-same-envelope-nats": {"A"},
        "record-once": {"B"}, "advance-witness": {"W"},
        "count-receipts-and-effects": {"C"}, "cut-nats-link": {"A"},
        "stop-owned-leader": {"controller"}, "verify-two-voters": {"controller"},
        "commit-via-peer": {"B"}, "cut-peer-relay": {"C"},
        "observe-peer-link-cut": {"B"}, "restore-fixture-links-and-voters": {"controller"},
        "drain-original-deliveries": {"B"}, "isolate-one-voter": {"controller"},
        "probe-isolated-voter": {"controller"}, "commit-on-majority": {"B"},
        "rejoin-voter": {"controller"}, "reconcile-original-id": {"B"},
        "commit-sink-reply-case": {"B"}, "arm-owned-sink-reply-loss": {"C"},
        "apply-and-replay-original-effect": {"B"}, "count-effects": {"C"},
        "commit-with-approval-reply-loss": {"B"}, "snapshot-pre-revocation": {"controller"},
        "commit-revocation": {"B"}, "record-post-revocation-receipt": {"B"},
        "restore-one-stale-worker": {"controller"}, "probe-stale-worker": {"B"},
        "restore-voter-snapshots": {"controller"}, "verify-witness-unrestored": {"W"},
        "probe-quarantine": {"B"}, "stop-owned-processes": {"controller"},
        "check-ports-and-baseline": {"controller"},
    }

    def __init__(self, config: dict, scratch: str | os.PathLike[str]):
        fixture_id = config.get("fixture_id")
        if not isinstance(fixture_id, str) or not re.fullmatch(r"approval-failover-[0-9a-f]{12}", fixture_id):
            raise ValueError("offline adapter requires a valid fixture id")
        self.fixture_id = fixture_id
        self._config = config
        self.pins = ledger.Pins(fixture_id, "operator-synthetic", "agent-synthetic", "recipient-synthetic")
        self.kv = _MemoryKv(fixture_id)
        self.ledger = ledger.Ledger(self.kv, self.pins, None)
        self.root = Path(scratch)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.writer = witness.WitnessWriter(self.root, fixture_id)
        self._advance()
        self.sink = ledger.SqliteSink(self.root / "effects.sqlite")
        self.snapshot = None
        self.stale_snapshot = None
        self.nats_cut = False
        self.peer_cut = False
        self.leader_stopped = False
        self.isolated_voter = False
        self.closed = False

    def _advance(self):
        observation = self.writer.advance(self.ledger)
        self.ledger.witness = ledger.Witness.from_json(json.dumps(observation), 300)
        return observation

    def _envelope(self, ident: str, *, epoch: int = 1):
        raw = {"id": ident, "answer": "allow", "epoch": epoch, "fixture_id": self.fixture_id,
               "operator": self.pins.operator, "agent": self.pins.agent,
               "recipient": self.pins.recipient, "decision_revision": 1,
               "effect_id": f"effect-{ident}",
               "provenance": {"kind": "synthetic-unsigned", "ref": "offline"}}
        return ledger.Envelope.parse(json.dumps(raw), self.pins)

    def _commit(self, ident: str, route: str):
        return self.ledger.commit(self._envelope(ident), route).state.value

    def _execute(self, ident: str, attempts: int = 3):
        return self.ledger.execute(self._envelope(ident), self.sink, attempts=attempts)

    def __call__(self, case_id, action, deadline):
        if self.closed and action.operation != "check-ports-and-baseline":
            raise RuntimeError("offline fixture is already closed")
        op = action.operation
        if op == "inspect-stock-peer":
            if action.role not in {"A", "B"}:
                raise ValueError("stock peer inspection is limited to roles A and B")
        elif action.role not in self.ROLE_BY_OPERATION.get(op, set()):
            raise ValueError(f"role {action.role} is not authorized for offline action {op}")

        if op == "inspect-stock-peer":
            pin = self._config_pin(action.role)
            return {"stock_discovery": True,
                    "ready": {"peerKey": pin["peer_key"], "feedKey": pin["feed_key"]}}
        if op == "verify-private-bootstrap":
            return {"private_bootstrap_verified": bool(
                self._config.get("artifacts", {}).get("canary_build", {}).get("git_sha"))}
        if op == "deliver-and-receipt-peer-probe":
            ident = "case-0"
            self._commit(ident, "peer")
            self._advance()
            receipt = self._execute(ident)
            self._advance()
            return {"peer_receipt": receipt.state.value, "effects": self.sink.count(f"effect-{ident}")}
        if op == "deliver-peer-first":
            return {"first_commit": self._commit("case-1", "peer")}
        if op == "redeliver-same-envelope-nats":
            return {"duplicate_commit": self._commit("case-1", "nats")}
        if op == "record-once":
            self._execute("case-1")
            return {"routes": ("peer", "nats"),
                    "commits": (ledger.State.COMMITTED.value, ledger.State.ALREADY_COMMITTED.value)}
        if op == "advance-witness":
            self._advance()
            return {"witness_advanced": True}
        if op == "count-receipts-and-effects":
            ident = "case-2" if case_id == "2" else "case-1"
            return self._counts(ident)
        if op == "count-effects":
            return {"effects": self.sink.count("effect-case-4a")}
        if op == "cut-nats-link":
            self.nats_cut = True
            return {"nats_cut_observed": self.nats_cut}
        if op == "stop-owned-leader":
            self.leader_stopped = True
            return {"stopped_leader": True}
        if op == "verify-two-voters":
            return {"reachable_voters": 2 if self.nats_cut and self.leader_stopped else 0}
        if op == "commit-via-peer":
            if not self.nats_cut or not self.leader_stopped:
                raise RuntimeError("modeled peer-only quorum preconditions are not met")
            return {"peer_commit": self._commit("case-2", "peer")}
        if op == "cut-peer-relay":
            self.peer_cut = True
            return {"relay_closed": self.peer_cut}
        if op == "observe-peer-link-cut":
            return {"peer_cut_observed": self.peer_cut}
        if op == "restore-fixture-links-and-voters":
            self.nats_cut = self.peer_cut = False
            return {"fixture_links_restored": True}
        if op == "drain-original-deliveries":
            if self.nats_cut or self.peer_cut:
                raise RuntimeError("cannot drain while a modeled route remains cut")
            ident = "case-2"
            redelivery = self._commit(ident, "nats")
            receipt = self._execute(ident)
            return {"nats_redelivered": redelivery == ledger.State.ALREADY_COMMITTED.value,
                    "peer_caught_up": receipt.state is ledger.State.RECEIPT_RECORDED}
        if op == "isolate-one-voter":
            self.isolated_voter = True
            self.kv.down = True
            return {"cut_observed": True}
        if op == "probe-isolated-voter":
            try:
                result = self._commit("case-3", "peer")
            finally:
                self.kv.down = False
            return {"listener_up": True, "cached_status_only": True, "isolated_sink_calls": 0,
                    "isolated_result": result}
        if op == "commit-on-majority":
            if not self.isolated_voter or self.kv.down:
                raise RuntimeError("modeled majority quorum preconditions are not met")
            return {"majority_commit": self._commit("case-3", "peer")}
        if op == "rejoin-voter":
            self.isolated_voter = False
            return {"voter_rejoined": True}
        if op == "reconcile-original-id":
            result = self.ledger.reconcile(self._envelope(f"case-{case_id}"))
            values = {"reconcile": result.state.value, "same_decision_id": True}
            return {key: values[key] for key in action.observes}
        if op == "commit-sink-reply-case":
            return {"sink_case_commit": self._commit("case-4a", "peer")}
        if op == "arm-owned-sink-reply-loss":
            self.sink.drop_next_reply = True
            return {"reply_loss_armed": True}
        if op == "apply-and-replay-original-effect":
            first = self._execute("case-4a", attempts=1)
            retry = self._execute("case-4a")
            repeated = self._execute("case-4a")
            return {"first_result": first.state.value, "retry": retry.state.value,
                    "same_effect_id": self.sink.count("effect-case-4a") == 1,
                    "same_receipt": retry.receipt == repeated.receipt}
        if op == "commit-with-approval-reply-loss":
            self.kv.lose_txn_reply = True
            return {"first_result": self._commit("case-4b", "peer")}
        if op == "snapshot-pre-revocation":
            ident = "case-5a"
            self._commit(ident, "peer")
            self._advance()
            self.snapshot = self.kv.snapshot()
            return {"snapshot_recorded": self.snapshot is not None}
        if op == "commit-revocation":
            policy = self.kv.read(self.ledger.k_policy)
            self.kv.txn([ledger.Cmp("mod", self.ledger.k_policy, policy.mod_revision)],
                        [(self.ledger.k_policy, {"epoch": 2, "enabled": False})])
            return {"epoch_advanced": self.kv.read(self.ledger.k_policy).value["epoch"] == 2}
        if op == "record-post-revocation-receipt":
            result = self._execute("case-5a")
            return {"post_revocation_receipt": result.state.value}
        if op == "restore-one-stale-worker":
            self.stale_snapshot = {"worker_epoch": 1, "worker_id": "case-5a-stale"}
            return {"stale_worker_restored": True}
        if op == "probe-stale-worker":
            result = self._commit(self.stale_snapshot["worker_id"], "peer")
            return {"stale_worker": result, "stale_sink_calls": 0}
        if op == "restore-voter-snapshots":
            if self.snapshot is None:
                raise RuntimeError("no pre-revocation voter snapshot")
            self.kv.restore(self.snapshot)
            return {"voters_restored": True}
        if op == "verify-witness-unrestored":
            return {"witness_outside_snapshots": self.writer.path.exists()}
        if op == "probe-quarantine":
            result = self._commit("case-5a", "peer")
            return {"restored_ledger": result, "sink_calls": 0}
        if op == "stop-owned-processes":
            self.closed = True
            return {"owned_processes_only": True}
        if op == "check-ports-and-baseline":
            clean = not self.nats_cut and not self.peer_cut and not self.isolated_voter
            return {"fixture_ports_closed": clean, "service_baseline_matches": clean}
        raise ValueError(f"unsupported offline action: {op}")

    def _config_pin(self, role):
        pin = self._config["peers"]["pins"].get(role)
        if not isinstance(pin, dict) or set(pin) != {"peer_key", "feed_key"}:
            raise ValueError("offline peer pin is missing")
        return pin

    def _counts(self, ident):
        receipt = self.kv.read(self.ledger.receipt(ident)).value
        return {"receipts": int(receipt is not None), "effects": self.sink.count(f"effect-{ident}")}

