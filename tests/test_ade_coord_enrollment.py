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

    def test_adversary_regressions_static_policy_owner_checks_inbox_and_mode_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, state = _make_cfg(
                root,
                static_roles={
                    "static_pilot": {
                        "controller": True,
                        "controlled_pilot": True,
                        "resource_free": True,
                        "successors": [{"host": "h1", "server": "s1", "agent": "succ-1"}],
                    },
                },
                static_aliases={"lead-static": "static_pilot"},
                static_claims={"static-c": {"role_id": "static_pilot", "resources": [str(root / "wt-static")]}},
            )
            env = {
                **os.environ,
                "ADE_COORD_CONFIG": str(cfg_file),
                "ADE_COORD_ENROLLMENT_MARKER": str(marker),
                "PASEO_AGENT_ID": "other-agent",
            }
            reg_path = state / "enrolled_registry.json"
            reg_path.write_text(json.dumps({
                "version": 1,
                "generation": "g1",
                "roles": {
                    "static_pilot": {
                        "controller": True,
                        "controlled_pilot": False,
                        "resource_free": False,
                        "successors": [],
                        "owner": {"host": "h1", "server": "s1", "agent": "lead-static"},
                        "state": "active",
                        "ownership_epoch": 2,
                    },
                    "remote_role": {
                        "owner": {"host": "remote-host", "server": "remote-srv", "agent": "rem-1"},
                        "state": "active",
                    },
                },
                "aliases": {},
                "assignments": {},
                "claims": {
                    "remote-claim": {
                        "role_id": "remote_role",
                        "resources": ["/some/shared/path"],
                        "owner": {"host": "remote-host", "server": "remote-srv", "agent": "rem-1"},
                    },
                },
            }))
            with patch.dict(os.environ, env):
                merged = coord.config()
                # Static policy fields preserved over dynamic values (I.1/I.2); runtime fields updated
                self.assertIs(merged["roles"]["static_pilot"]["controlled_pilot"], True)
                self.assertIs(merged["roles"]["static_pilot"]["resource_free"], True)
                self.assertEqual(merged["roles"]["static_pilot"]["ownership_epoch"], 2)
                # Remote host claim filtered out locally (I.6)
                self.assertNotIn("remote-claim", merged["claims"])

                # update_role_policy refuses non-owner (I.2) and refuses mutating static fields
                with patch.object(coord, "snapshot", return_value={
                    "record": {
                        "role_id": "static_pilot",
                        "generation": "g1",
                        "state": "active",
                        "ownership_epoch": 1,
                        "owner": {"host": "h1", "server": "s1", "agent": "lead-static"},
                    },
                    "revision": 1,
                }):
                    with self.assertRaisesRegex(coord.CoordinationError, "CURRENT_OWNER_REQUIRED"):
                        coord.update_role_policy({"role_id": "static_pilot", "wake": True})
                    with patch.dict(os.environ, {**env, "PASEO_AGENT_ID": "lead-static"}):
                        with self.assertRaisesRegex(coord.CoordinationError, "STATIC_POLICY_IMMUTABLE"):
                            coord.update_role_policy({"role_id": "static_pilot", "controlled_pilot": False})

                # inbox_ack with disposition='rejected' works for unassigned report without failing
                with (
                    patch.dict(os.environ, {**env, "PASEO_AGENT_ID": "lead-static"}),
                    patch.object(coord, "snapshot", return_value={
                        "record": {
                            "role_id": "static_pilot",
                            "generation": "g1",
                            "state": "active",
                            "ownership_epoch": 1,
                            "owner": {"host": "h1", "server": "s1", "agent": "lead-static"},
                        },
                        "revision": 1,
                    }),
                    patch.object(coord, "call", side_effect=[
                        {"record": {"report": {"role_id": "static_pilot", "message_id": "bad-msg", "payload": {"sender": "rogue"}}}},
                        {"status": "processed", "role_id": "static_pilot", "message_id": "bad-msg", "disposition": "rejected", "revision": 9},
                    ]),
                ):
                    rej = coord.inbox_ack({"role_id": "static_pilot", "message_id": "bad-msg", "disposition": "rejected"})
                    self.assertEqual(rej["disposition"], "rejected")

                # 0o022 mode check refuses group/world-writable enrolled_registry.json (II.1)
                os.chmod(reg_path, 0o660)
                with self.assertRaisesRegex(coord.CoordinationError, "INVALID_ENROLLMENT_OR_GENERATION"):
                    coord.config()
                os.chmod(reg_path, 0o600)

    def test_ade_claims_bind_role_rolls_back_created_claim_on_bind_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, _state = _make_cfg(root, static_roles={"lead_paseo": {"controller": True}}, static_aliases={"lead-1": "lead_paseo"})
            wt = root / "wt-fail"
            wt.mkdir()
            wt_uncertain = root / "wt-uncertain"
            wt_uncertain.mkdir()
            ade_state = root / "ade_state"
            claims_dir = ade_state / "claims"
            env = {
                **os.environ,
                "ADE_COORD_CONFIG": str(cfg_file),
                "ADE_COORD_ENROLLMENT_MARKER": str(marker),
                "ADE_STATE_DIR": str(ade_state),
                "PASEO_AGENT_ID": "lead-1",
            }
            # 1. Confirmed no remote binding ("claim get" -> None): rolls back local claim cleanly.
            with (
                patch.dict(os.environ, env),
                patch.object(claims, "worktree_defaults", return_value=("feat/x", "a" * 40)),
                patch.object(coord, "bind_resources", side_effect=coord.CoordinationError("CONFLICT")),
                patch.object(coord, "call", return_value=None),
            ):
                rc = claims._cli(["new", "--id", "c-rollback", "--path", str(wt), "--no-pointer", "--bind-role", "lead_paseo", "--owner-agent", "lead-1"])
                self.assertEqual(rc, 2)
                self.assertFalse((claims_dir / "c-rollback.json").exists())

            # 2. Uncertain/committed remote binding where revoke fails: preserves local claim for reconcile-binding.
            with (
                patch.dict(os.environ, env),
                patch.object(claims, "worktree_defaults", return_value=("feat/x", "a" * 40)),
                patch.object(coord, "bind_resources", side_effect=[{"role": {}, "claim": {"record": {"claim_id": "c-uncertain", "revoked": False}}}, coord.CoordinationError("BROKER_DOWN")]),
                patch.object(claims, "write_claim", side_effect=OSError("disk full")),
                patch.object(coord, "call", return_value={"record": {"claim_id": "c-uncertain", "revoked": False}, "revision": 5}),
            ):
                with self.assertRaises(OSError):
                    claims._cli(["new", "--id", "c-uncertain", "--path", str(wt_uncertain), "--no-pointer", "--bind-role", "lead_paseo", "--owner-agent", "lead-1"])
                self.assertTrue((claims_dir / "c-uncertain.json").exists())

    def test_ade_claims_bind_role_rollback_removes_the_workspace_pointer(self):
        # Regression: the rollback called an undefined `pointer_file(...)` inside contextlib.suppress(Exception),
        # so the NameError was swallowed and the `<git-dir>/ade-claim` pointer silently stayed behind.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, _state = _make_cfg(root, static_roles={"lead_paseo": {"controller": True}}, static_aliases={"lead-1": "lead_paseo"})
            wt = root / "wt-pointer"
            wt.mkdir()
            subprocess.run(["git", "init", "-q", str(wt)], check=True, capture_output=True)
            ade_state = root / "ade_state"
            env = {
                **os.environ,
                "ADE_COORD_CONFIG": str(cfg_file),
                "ADE_COORD_ENROLLMENT_MARKER": str(marker),
                "ADE_STATE_DIR": str(ade_state),
                "PASEO_AGENT_ID": "lead-1",
            }
            pointer = wt / ".git" / "ade-claim"
            pointer_seen_at_bind: list[bool] = []

            def fake_bind(*_a, **_k):
                # Observe the pointer at the moment bind fails, i.e. before the rollback runs.
                pointer_seen_at_bind.append(pointer.exists())
                raise coord.CoordinationError("CONFLICT")

            with (
                patch.dict(os.environ, env),
                patch.object(claims, "worktree_defaults", return_value=("feat/x", "a" * 40)),
                patch.object(coord, "bind_resources", side_effect=fake_bind),
                patch.object(coord, "call", return_value=None),
            ):
                rc = claims._cli(["new", "--id", "c-pointer", "--path", str(wt), "--bind-role", "lead_paseo", "--owner-agent", "lead-1"])
            self.assertEqual(pointer_seen_at_bind, [True], "the pointer must exist before the rollback, or the final assert is vacuous")
            self.assertEqual(rc, 2)
            self.assertFalse((ade_state / "claims" / "c-pointer.json").exists())
            self.assertFalse(pointer.exists())

    def test_ade_worker_run_on_behalf_of_lead_and_post_launch_assign_error_still_exits_zero(self):
        import importlib.machinery
        import importlib.util
        from io import StringIO
        spec = importlib.util.spec_from_loader(
            "ade_worker_run_mod",
            importlib.machinery.SourceFileLoader("ade_worker_run_mod", str(ROOT / "bin/ade-worker-run")),
        )
        awr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(awr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file, marker, _state = _make_cfg(
                root,
                static_roles={"lead_paseo": {"controller": True}},
                static_aliases={"lead-uuid-1": "lead_paseo"},
            )
            fake_worker = "99999999-9999-4999-8999-999999999999"
            fake_lead = "11111111-1111-4111-8111-111111111111"
            fake_coord = type("FakeCoord", (), {
                "CoordinationError": coord.CoordinationError,
                "role_for": staticmethod(lambda _lead: "lead_paseo"),
                "snapshot": staticmethod(lambda _role: {
                    "record": {"owner": {"host": "h1", "server": "s1", "agent": fake_lead}, "state": "active"},
                    "revision": 1,
                }),
                "config": staticmethod(lambda: {"identity": {"host": "h1", "server": "s1"}}),
                "assign_worker": staticmethod(lambda *a, **kw: (_ for _ in ()).throw(coord.CoordinationError("POST_LAUNCH_FAIL"))),
            })()
            opts = type("Opts", (), {
                "lead": fake_lead,
                "slice": "w1",
                "on_behalf_of_lead": True,
                "brief_file": None,
                "mcp": [],
                "no_footer": False,
                "placement": "worker",
                "window_middle": "workers",
                "cwd": str(ROOT),
                "repo": "djbclark-ade",
                "worktree": None,
            })()
            fake_win = {"workspaceId": "wks_12345678", "name": "WORKER djbclark-ade (workers)", "cwd": str(ROOT)}
            stdout = StringIO()
            with (
                patch.dict(os.environ, {"ADE_WORKER_RUN_STATE": str(root / "wr")}),
                patch.object(awr, "_coord", return_value=fake_coord),
                patch.object(awr, "check_caller"),
                patch.object(awr, "preflight_mode", side_effect=lambda rest: rest),
                patch.object(awr, "find_window", return_value=awr.Found(fake_win, None, True, "WORKER", "djbclark-ade", "workers")),
                patch.object(awr, "register_window"),
                patch.object(awr, "state_file", return_value=None),
                patch.object(awr, "agent_cwd", return_value=str(ROOT)),
                patch.object(awr, "reserve_report", return_value=(1, 1)),
                patch.object(awr, "paseo", return_value=(0, json.dumps({"agentId": fake_worker, "workspaceId": "wks_12345678"}), "")),
                patch.object(awr, "run_ok"),
                patch.object(awr, "lock_for", return_value=None),
                patch.object(awr, "footer_report_paths", return_value={"report": str(root / "r.md"), "done": str(root / "r.md.done"), "inbox": str(root / "i"), "replies": str(root / "p")}),
                patch("sys.stdout", stdout),
            ):
                rc = awr.launch(opts, ["--provider", "claude/sonnet", "--no-wait", "Work in " + str(ROOT)])
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["agentId"], fake_worker)
            self.assertIn("POST_LAUNCH_FAIL", payload["coordAssignmentError"])

    def test_empty_enrollment_marker_env_falls_back_to_default_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            default_marker = fake_home / ".local/state/ade-coord/enrollment.json"
            default_marker.parent.mkdir(parents=True, exist_ok=True)
            cfg_file, _marker, _state = _make_cfg(
                root,
                static_roles={"r_fallback": {"controller": True}},
            )
            default_marker.write_text(json.dumps({"config": str(cfg_file)}))

            with patch.dict(os.environ, {"HOME": str(fake_home), "ADE_COORD_CONFIG": "", "ADE_COORD_ENROLLMENT_MARKER": ""}):
                loaded = coord.config()
                self.assertEqual(loaded["generation"], "g1")
                res = coord.call("daemon stats", {})
                self.assertEqual(res, {"running": False})

            missing_marker = root / "missing-enrollment.json"
            with patch.dict(os.environ, {"HOME": str(fake_home), "ADE_COORD_CONFIG": str(cfg_file), "ADE_COORD_ENROLLMENT_MARKER": str(missing_marker)}):
                with self.assertRaisesRegex(coord.CoordinationError, "EXPLICIT_ENROLLMENT_CONFIRMATION_REQUIRED"):
                    coord.call("daemon stats", {})


if __name__ == "__main__":
    unittest.main()
