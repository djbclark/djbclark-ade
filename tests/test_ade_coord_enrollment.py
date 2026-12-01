"""Slice 2 (#1124) tests: dynamic stream-backed enrollment, registry merge/conflict, pending_assignments, inbox pull/ack, ade-worker-run, ade_claims."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))

import ade_coord as coord  # noqa: E402
import ade_claims as claims  # noqa: E402


def _make_cfg(root: Path, *, static_roles=None, static_aliases=None, static_assignments=None, static_claims=None):
    manifest = root / "gen.json"
    manifest.write_text(json.dumps({"generation": "g1", "reconciled": True}))
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o700)
    marker = root / "enrollment.json"
    cfg_file = root / "config.json"
    cfg_data = {
        "generation": "g1",
        "generation_manifest": str(manifest),
        "state_dir": str(state),
        "identity": {"host": "h1", "server": "s1"},
        "roles": static_roles if static_roles is not None else {},
        "claims": static_claims if static_claims is not None else {},
        "aliases": static_aliases if static_aliases is not None else {},
        "assignments": static_assignments if static_assignments is not None else {},
        "broker_url": "nats://127.0.0.1:4222",
    }
    cfg_file.write_text(json.dumps(cfg_data))
    marker.write_text(json.dumps({"config": str(cfg_file)}))
    return cfg_file, marker, state


class DynamicRegistryTests(unittest.TestCase):
    def test_config_merges_enrolled_registry_and_fails_closed_on_corrupt_symlink_or_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, state = _make_cfg(root, static_aliases={"static_agent": "r_static"}, static_roles={"r_static": {"controller": True}})
            reg_path = state / "enrolled_registry.json"
            reg_path.write_text(json.dumps({
                "version": 1,
                "generation": "g1",
                "roles": {"lead_paseo": {"controller": True, "wake": True, "controlled_pilot": True}},
                "aliases": {"dyn_agent": "lead_paseo"},
                "assignments": {"w1": {"recipient_role": "lead_paseo", "message_id": "m1", "assignment_revision": 4}},
                "claims": {"c1": {"role_id": "lead_paseo", "resources": ["/tmp/wt"]}},
            }))
            with patch.dict(os.environ, {"ADE_COORD_CONFIG": str(cfg_file), "ADE_COORD_ENROLLMENT_MARKER": str(marker)}):
                merged = coord.config()
                self.assertIn("lead_paseo", merged["roles"])
                self.assertEqual(coord.role_for("dyn_agent", cfg=merged), "lead_paseo")
                self.assertEqual(coord.role_for("static_agent", cfg=merged), "r_static")
                self.assertEqual(merged["claims"]["c1"]["role_id"], "lead_paseo")

                # Generation mismatch fails closed
                reg_path.write_text(json.dumps({"version": 1, "generation": "wrong", "roles": {}, "aliases": {}, "assignments": {}, "claims": {}}))
                with self.assertRaisesRegex(coord.CoordinationError, "INVALID_ENROLLMENT_OR_GENERATION"):
                    coord.config()

                # Conflict with static alias fails closed
                reg_path.write_text(json.dumps({
                    "version": 1,
                    "generation": "g1",
                    "roles": {"lead_paseo": {}},
                    "aliases": {"static_agent": "lead_paseo"},
                    "assignments": {},
                    "claims": {},
                }))
                with self.assertRaisesRegex(coord.CoordinationError, "INVALID_ENROLLMENT_OR_GENERATION"):
                    coord.config()

                # Symlink fails closed
                other = root / "other.json"
                other.write_text("{}")
                reg_path.unlink()
                reg_path.symlink_to(other)
                with self.assertRaisesRegex(coord.CoordinationError, "INVALID_ENROLLMENT_OR_GENERATION"):
                    coord.config()

    def test_validate_assignment_handles_dynamic_revision_metadata_without_weakening_mismatch(self):
        report_dyn = {
            "role_id": "lead_paseo",
            "message_id": "m1",
            "producer_assignment": {"recipient_role": "lead_paseo", "message_id": "m1"},
            "payload": {"sender": "w1"},
        }
        cfg_with_rev = {
            "assignments": {
                "w1": {"recipient_role": "lead_paseo", "message_id": "m1", "assignment_revision": 7, "ownership_epoch": 1},
            },
        }
        coord.validate_assignment(report_dyn, cfg_with_rev)

        bad_rev = {
            **report_dyn,
            "producer_assignment": {"recipient_role": "lead_paseo", "message_id": "m1", "assignment_revision": 999},
        }
        with self.assertRaisesRegex(coord.CoordinationError, "REPORT_ASSIGNMENT_MISMATCH"):
            coord.validate_assignment(bad_rev, cfg_with_rev)

        bad_msg = {
            **report_dyn,
            "producer_assignment": {"recipient_role": "lead_paseo", "message_id": "other-msg"},
        }
        with self.assertRaisesRegex(coord.CoordinationError, "REPORT_ASSIGNMENT_MISMATCH"):
            coord.validate_assignment(bad_msg, cfg_with_rev)

    def test_assign_worker_offline_queue_and_flush_with_ade_coord_inbox_pull_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, state = _make_cfg(
                root,
                static_roles={"lead_paseo": {"controller": True, "wake": True}},
                static_aliases={"lead-1": "lead_paseo"},
            )
            env = {
                **os.environ,
                "ADE_COORD_CONFIG": str(cfg_file),
                "ADE_COORD_ENROLLMENT_MARKER": str(marker),
                "PASEO_AGENT_ID": "lead-1",
            }
            with patch.dict(os.environ, env):
                cfg = coord.config()
                with patch.object(coord, "snapshot", side_effect=coord.CoordinationError("UNKNOWN")):
                    queued = coord.assign_worker("lead_paseo", "worker-1", "msg-1", cfg=cfg, allow_queue=True)
                self.assertEqual(queued["status"], "queued")
                self.assertTrue((state / "pending_assignments.json").is_file())

                # Flush clears queued item once broker snapshot & call succeed
                calls = []

                def fake_call(cmd, req, *, cfg=None, **_kw):
                    calls.append((cmd, req))
                    if cmd == "role get":
                        return {
                            "record": {
                                "role_id": "lead_paseo",
                                "generation": "g1",
                                "ownership_epoch": 1,
                                "state": "active",
                                "owner": {"host": "h1", "server": "s1", "agent": "lead-1"},
                                "bindings": [],
                            },
                            "revision": 3,
                        }
                    if cmd == "role assign-worker":
                        return {"record": {"sender": req["worker_id"], "recipient_role": "lead_paseo", "message_id": req["message_id"]}, "revision": 4}
                    if cmd == "inbox pull":
                        return {
                            "role_id": "lead_paseo",
                            "count": 1,
                            "messages": [{
                                "revision": 10,
                                "record": {
                                    "report": {
                                        "role_id": "lead_paseo",
                                        "message_id": "msg-1",
                                        "producer_assignment": {"recipient_role": "lead_paseo", "message_id": "msg-1"},
                                        "payload": {"sender": "worker-1", "title": "t"},
                                    },
                                },
                            }],
                        }
                    if cmd == "assignment get":
                        return {"record": {"recipient_role": "lead_paseo", "message_id": "msg-1", "ownership_epoch": 1, "revoked": False}, "revision": 4}
                    if cmd == "report status":
                        return {
                            "record": {
                                "report": {
                                    "role_id": "lead_paseo",
                                    "message_id": "msg-1",
                                    "producer_assignment": {"recipient_role": "lead_paseo", "message_id": "msg-1"},
                                    "payload": {"sender": "worker-1", "title": "t"},
                                },
                            },
                        }
                    if cmd == "inbox ack":
                        return {"status": "processed", "role_id": "lead_paseo", "message_id": req["message_id"], "disposition": req["disposition"], "revision": 11}
                    raise AssertionError(f"unexpected cmd {cmd}")

                with patch.object(coord, "call", side_effect=fake_call):
                    flushed = coord.flush_pending_assignments(cfg)
                    self.assertEqual(flushed, 1)
                    self.assertEqual(json.loads((state / "pending_assignments.json").read_text()), [])
                    pulled = coord.inbox_pull({}, cfg=cfg)
                    self.assertEqual(pulled["count"], 1)
                    acked = coord.inbox_ack({"message_id": "msg-1", "disposition": "done"}, cfg=cfg)
                    self.assertEqual(acked["status"], "processed")

    def test_ade_claims_bind_role_and_reconcile_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, state = _make_cfg(
                root,
                static_roles={"lead_paseo": {"controller": True, "wake": True}},
                static_aliases={"lead-1": "lead_paseo"},
            )
            wt = root / "worktree"
            wt.mkdir()
            ade_state = root / "ade_state"
            claims_dir = ade_state / "claims"
            env = {
                **os.environ,
                "ADE_COORD_CONFIG": str(cfg_file),
                "ADE_COORD_ENROLLMENT_MARKER": str(marker),
                "ADE_STATE_DIR": str(ade_state),
                "PASEO_AGENT_ID": "lead-1",
            }
            bound_records = {}

            def fake_bind(role_id, claim_id, resources, *, cfg=None, revoked=False):
                bound_records[claim_id] = {"role_id": role_id, "resources": resources}
                (state / "enrolled_registry.json").write_text(json.dumps({
                    "version": 1,
                    "generation": "g1",
                    "roles": {"lead_paseo": {"controller": True, "wake": True, "bindings": resources}},
                    "aliases": {"lead-1": "lead_paseo"},
                    "assignments": {},
                    "claims": bound_records,
                }))
                return {"claim": {"record": bound_records[claim_id], "revision": 9}}

            with patch.dict(os.environ, env):
                with (
                    patch.object(claims, "worktree_defaults", return_value=("feat/x", "a" * 40)),
                    patch.object(coord, "bind_resources", side_effect=fake_bind),
                    patch.object(coord, "snapshot", side_effect=lambda *a, **kw: {
                        "record": {
                            "role_id": "lead_paseo",
                            "generation": "g1",
                            "ownership_epoch": 1,
                            "state": "active",
                            "owner": {"host": "h1", "server": "s1", "agent": "lead-1"},
                            "bindings": sorted({r for rec in bound_records.values() for r in rec["resources"]}),
                        },
                        "revision": 2,
                    }),
                ):
                    rc = claims._cli([
                        "new",
                        "--id", "c-dyn",
                        "--path", str(wt),
                        "--no-pointer",
                        "--bind-role", "lead_paseo",
                        "--owner-agent", "lead-1",
                    ])
                    self.assertEqual(rc, 0)
                    claim_data = json.loads((claims_dir / "c-dyn.json").read_text())
                    self.assertEqual(claim_data["coordination"], {"role_id": "lead_paseo", "generation": "g1"})

                    # Also test reconcile-binding on an existing unbound claim
                    c_plain = claims_dir / "c-plain.json"
                    rc2 = claims._cli([
                        "new",
                        "--id", "c-plain",
                        "--path", str(root / "other-legacy"),
                        "--no-pointer",
                        "--owner-agent", "lead-1",
                    ])
                    # Reset path/coordination only works if non-overlapping; simulate legacy claim at wt2
                    wt2 = root / "wt2"
                    wt2.mkdir()
                    c_plain_data = json.loads(c_plain.read_text())
                    c_plain_data["path"] = str(wt2.resolve())
                    c_plain.write_text(json.dumps(c_plain_data))
                    self.assertEqual(rc2, 0)
                    rc3 = claims._cli(["reconcile-binding", "--id", "c-plain", "--role", "lead_paseo"])
                    self.assertEqual(rc3, 0)
                    self.assertEqual(json.loads(c_plain.read_text())["coordination"], {"role_id": "lead_paseo", "generation": "g1"})


if __name__ == "__main__":
    unittest.main()
