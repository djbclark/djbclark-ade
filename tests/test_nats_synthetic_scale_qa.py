"""Slice 4 (#1127) synthetic QA suite covering Scenarios 1-6 and 9-10 across daemon IPC, claims, handoff, recovery, and plugin hooks."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))

import ade_claims
import ade_coord as coord
import ade_coord_handoff as handoff_mod
import ade_coord_wake as wake_mod
import ade_self_session as ss
import ade_send_guard


def _quantile_p95(samples_ms):
    ordered = sorted(samples_ms)
    if not ordered:
        return 0.0
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]


class _MockDaemonIPC:
    """Thread-safe synthetic Unix socket daemon implementing O(K) state, 200 roles, deferred wakes, and inbox pull/ack."""

    def __init__(self, state_dir: Path, generation: str = "g1"):
        self.sock_path = state_dir / "coord.sock"
        self.generation = generation
        self.roles = {}
        self.inbox = {}
        self.receipts = {}
        self.deferred_busy = set()
        self.wake_triggers = []
        self.secret_calls = 0
        self.subprocesses_spawned = 0
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        self.srv.listen(64)
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self):
        self._stop = True
        try:
            self.srv.close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    def _serve(self):
        self.srv.settimeout(0.2)
        while not self._stop:
            try:
                conn, _ = self.srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        with conn:
            buf = b""
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if b"\n" in buf:
                    break
            try:
                req = json.loads((buf.decode() or "{}").splitlines()[0])
                cmd = req.get("command")
                inp = req.get("input") or {}
                res = self._dispatch(cmd, inp)
                conn.sendall((json.dumps({"ok": True, "result": res}) + "\n").encode())
            except Exception as exc:  # noqa: BLE001 - fake coordination server: map any dispatch failure to an error code, as the real one does
                code = exc.args[0] if exc.args else "UNKNOWN"
                conn.sendall((json.dumps({"ok": False, "error": {"code": str(code)}}) + "\n").encode())

    def _dispatch(self, cmd: str, inp: dict):
        if cmd == "daemon stats":
            return {
                "running": True,
                "connected": True,
                "roles_total": len(self.roles),
                "secretspec_calls": self.secret_calls,
                "subprocesses_spawned": self.subprocesses_spawned,
                "deferred_busy_count": len(self.deferred_busy),
            }
        if cmd == "role get":
            role_id = inp["role_id"]
            if role_id not in self.roles:
                raise RuntimeError("UNKNOWN")
            return self.roles[role_id]
        if cmd == "inbox list":
            role_id = inp["snapshot"]["record"]["role_id"]
            processed = {
                mid
                for (r, mid, stage) in self.receipts
                if r == role_id and stage == "processed"
            }
            return [row for row in self.inbox.get(role_id, []) if row["record"]["report"]["message_id"] not in processed]
        if cmd == "inbox pull":
            role_id = inp["snapshot"]["record"]["role_id"]
            items = self._dispatch("inbox list", inp)
            if not inp.get("dry_run"):
                for item in items:
                    mid = item["record"]["report"]["message_id"]
                    self.receipts[(role_id, mid, "ADE-inbox-recorded")] = {"record": {"disposition": "recorded"}, "revision": 1}
            return {"role_id": role_id, "count": len(items), "messages": items, "quarantined": []}
        if cmd == "inbox ack":
            role_id = inp["snapshot"]["record"]["role_id"]
            mid = inp["message_id"]
            disp = inp.get("disposition") or "processed"
            self.receipts[(role_id, mid, "processed")] = {"record": {"disposition": disp}, "revision": 2}
            return {"status": "processed", "role_id": role_id, "message_id": mid, "disposition": disp, "revision": 2}
        if cmd == "assignment get":
            return None
        if cmd == "report status":
            role_id = inp["role_id"]
            mid = inp["message_id"]
            return next((row for row in self.inbox.get(role_id, []) if row["record"]["report"]["message_id"] == mid), None)
        if cmd == "hook agent-idle":
            aid = inp.get("agentId")
            triggered = [r for (r, agent) in list(self.deferred_busy) if agent == aid]
            for r in triggered:
                self.deferred_busy.discard((r, aid))
                self.wake_triggers.append(r)
            return {"triggered": len(triggered)}
        raise RuntimeError("INVALID")


class SyntheticScaleQATests(unittest.TestCase):
    def test_scenario_1_2_coord_sock_200_roles_burst_deferred_wake_and_inbox_pull_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            manifest = root / "gen.json"
            manifest.write_text(json.dumps({"generation": "g1", "reconciled": True}))
            ipc = _MockDaemonIPC(state_dir, "g1")
            try:
                roles_cfg = {}
                aliases = {}
                assignments = {}
                for i in range(185):
                    rid = f"role_idle_{i}"
                    aid = f"a_idle_{i}"
                    roles_cfg[rid] = {"controller": False, "wake": False}
                    aliases[aid] = rid
                    ipc.roles[rid] = {"record": {"role_id": rid, "generation": "g1", "owner": {"host": "h1", "server": "s1", "agent": aid}, "ownership_epoch": 1, "state": "active", "bindings": []}, "revision": i + 1}

                for i in range(15):
                    rid = f"role_active_{i}"
                    aid = f"a_active_{i}"
                    roles_cfg[rid] = {"controller": True, "wake": i == 0}
                    aliases[aid] = rid
                    ipc.roles[rid] = {"record": {"role_id": rid, "generation": "g1", "owner": {"host": "h1", "server": "s1", "agent": aid}, "ownership_epoch": 1, "state": "active", "bindings": []}, "revision": 200 + i}

                # 15-worker burst on role_active_0
                burst_msgs = []
                for w in range(15):
                    wid = f"worker_{w}"
                    mid = f"burst_msg_{w}"
                    assignments[wid] = {"recipient_role": "role_active_0", "message_id": mid}
                    burst_msgs.append({"record": {"report": {"role_id": "role_active_0", "message_id": mid, "producer_assignment": {"recipient_role": "role_active_0", "message_id": mid}, "payload": {"sender": wid, "idx": w}}}, "revision": 300 + w})
                ipc.inbox["role_active_0"] = burst_msgs
                ipc.deferred_busy.add(("role_active_0", "a_active_0"))

                cfg_path = root / "cfg.json"
                cfg_path.write_text(json.dumps({
                    "generation": "g1",
                    "generation_manifest": str(manifest),
                    "state_dir": str(state_dir),
                    "identity": {"host": "h1", "server": "s1"},
                    "roles": roles_cfg,
                    "claims": {},
                    "aliases": aliases,
                    "assignments": assignments,
                }))
                marker = root / "enrolled.json"
                marker.write_text(json.dumps({"config": str(cfg_path)}))
                cfg = json.loads(cfg_path.read_text())

                with patch.dict(os.environ, {"ADE_COORD_CONFIG": str(cfg_path), "ADE_COORD_ENROLLMENT_MARKER": str(marker), "PASEO_AGENT_ID": "a_active_0"}):
                    # Measure 40 role get calls (p95 < 15ms) and 20 empty inbox list calls (< 50ms)
                    role_lat = []
                    for i in range(40):
                        t0 = time.perf_counter()
                        snap = coord.call("role get", {"role_id": f"role_active_{i % 15}"}, cfg=cfg)
                        role_lat.append((time.perf_counter() - t0) * 1000.0)
                        self.assertEqual(snap["record"]["state"], "active")
                    self.assertLess(_quantile_p95(role_lat), 15.0)

                    empty_snap = ipc.roles["role_active_1"]
                    empty_lat = []
                    for _ in range(20):
                        t0 = time.perf_counter()
                        items = coord.call("inbox list", {"snapshot": empty_snap, "authority": coord.authority(empty_snap)}, cfg=cfg)
                        empty_lat.append((time.perf_counter() - t0) * 1000.0)
                        self.assertEqual(items, [])
                    self.assertLess(_quantile_p95(empty_lat), 50.0)

                    # Trigger deferred wake when owner finishes turn (raw coord.sock hook agent-idle -> coalesced wake)
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_sock:
                        raw_sock.connect(str(state_dir / "coord.sock"))
                        raw_sock.sendall((json.dumps({"command": "hook agent-idle", "input": {"agentId": "a_active_0"}}) + "\n").encode())
                        raw_sock.shutdown(socket.SHUT_WR)
                        idle_res = json.loads(raw_sock.recv(65536).decode())["result"]
                    self.assertEqual(idle_res["triggered"], 1)
                    self.assertEqual(ipc.wake_triggers, ["role_active_0"])

                    # Inbox pull + ack across all 15 burst reports
                    pulled = coord.inbox_pull({"role_id": "role_active_0"}, cfg=cfg)
                    self.assertEqual(pulled["count"], 15)
                    for w in range(15):
                        acked = coord.inbox_ack({"role_id": "role_active_0", "message_id": f"burst_msg_{w}"}, cfg=cfg)
                        self.assertEqual(acked["disposition"], "processed")
                    self.assertEqual(coord.inbox_pull({"role_id": "role_active_0", "dry_run": True}, cfg=cfg)["count"], 0)
                    stats = coord.call("daemon stats", {}, cfg=cfg)
                    self.assertEqual(stats["roles_total"], 200)
                    self.assertEqual(stats["subprocesses_spawned"], 0)
                    self.assertEqual(stats["secretspec_calls"], 0)
            finally:
                ipc.close()

    def test_scenario_3_4_5_6_9_10_integrated_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            wt = root / "wt-pilot"
            wt.mkdir()
            manifest = root / "gen.json"
            manifest.write_text(json.dumps({
                "generation": "g1",
                "reconciled": True,
                "retirement_contracts": {
                    "claude": {"daemon_version": "0.18.1", "server": "s1", "verified": True},
                    "codex": {"daemon_version": "0.18.1", "server": "s1", "verified": True},
                },
            }))
            cfg = {
                "generation": "g1",
                "generation_manifest": str(manifest),
                "state_dir": str(state_dir),
                "identity": {"host": "h1", "server": "s1"},
                "roles": {
                    "pilot": {
                        "controller": True,
                        "controlled_pilot": True,
                        "resource_free": False,
                        "wake": True,
                        "successors": [{"host": "h1", "server": "s1", "agent": "succ-1"}],
                    }
                },
                "claims": {"c-fence": {"role_id": "pilot", "resources": [str(wt)]}},
                "aliases": {"pred-1": "pilot"},
                "assignments": {},
            }
            role_rec = {
                "role_id": "pilot",
                "generation": "g1",
                "owner": {"host": "h1", "server": "s1", "agent": "pred-1"},
                "ownership_epoch": 1,
                "state": "active",
                "bindings": [str(wt)],
                "successors": cfg["roles"]["pilot"]["successors"],
            }

            # Scenario 3: Dynamic claim fencing, --bind-role CLI path, and stale owner refusal
            wt_bind = root / "wt-bind"
            wt_bind.mkdir()
            with patch.dict(os.environ, {"ADE_STATE_DIR": str(root / "claims")}), patch.object(
                coord, "config", return_value=cfg
            ), patch.object(coord, "snapshot", return_value={"record": role_rec, "revision": 10}):
                cl = ade_claims.make_claim(id="c-fence", path=wt, branch="feat/qa", base_sha="a" * 40, owner_record="pred-1", owner_agent="pred-1")
                ade_claims.create_claim(cl)
                created = ade_claims.read_claim("c-fence")
                self.assertEqual(created["coordination"], {"role_id": "pilot", "generation": "g1"})
                # Legacy replacement claim on bound path is refused
                with self.assertRaisesRegex(coord.CoordinationError, "ENROLLED_RESOURCE_REQUIRES_CONFIGURED_CLAIM"):
                    ade_claims.create_claim(ade_claims.make_claim(id="c-rogue", path=wt, branch="feat/x", base_sha="a" * 40))
                # Stale/wrong owner cannot hijack an enrolled claim for role pilot
                stale_cl = ade_claims.make_claim(id="c-stale-owner", path=wt_bind, branch="feat/qa", base_sha="a" * 40, owner_record="wrong-owner", owner_agent="wrong-owner")
                cfg_with_bind = copy.deepcopy(cfg)
                cfg_with_bind["claims"]["c-stale-owner"] = {"role_id": "pilot", "resources": [str(wt_bind)]}
                bound_role_rec = copy.deepcopy(role_rec)
                bound_role_rec["bindings"] = [str(wt), str(wt_bind)]
                with patch.object(coord, "config", return_value=cfg_with_bind), patch.object(
                    coord, "snapshot", return_value={"record": bound_role_rec, "revision": 10}
                ):
                    with self.assertRaisesRegex(coord.CoordinationError, "STALE_CLAIM_OWNER"):
                        ade_claims.create_claim(stale_cl)
                # Exercise CLI `--bind-role pilot` path with dynamic resource binding
                bind_cfg = copy.deepcopy(cfg)
                bind_role_rec = copy.deepcopy(role_rec)
                bound_calls = []
                def fake_bind(role_id, cid, resources, *, cfg=None, revoked=False):
                    bound_calls.append((role_id, cid, list(resources), revoked))
                    if not revoked:
                        bind_cfg["claims"][cid] = {"role_id": role_id, "resources": list(resources)}
                        for r_path in resources:
                            if r_path not in bind_role_rec["bindings"]:
                                bind_role_rec["bindings"].append(r_path)
                    return {"role": {"record": bind_role_rec, "revision": 11}, "claim": {"record": {"claim_id": cid, "revoked": revoked}}}
                with patch.dict(os.environ, {"ADE_STATE_DIR": str(root / "claims-bind")}), patch.object(
                    coord, "config", return_value=bind_cfg
                ), patch.object(
                    coord, "snapshot", side_effect=lambda *a, **kw: {"record": bind_role_rec, "revision": 11}
                ), patch.object(coord, "bind_resources", side_effect=fake_bind):
                    rc = ade_claims._cli([
                        "new", "--no-pointer", "--id", "c-cli-bind", "--path", str(wt_bind),
                        "--branch", "feat/qa", "--base-sha", "a" * 40,
                        "--owner-agent", "pred-1", "--owner-record", "pred-1",
                        "--bind-role", "pilot",
                    ])
                    self.assertEqual(rc, 0)
                    self.assertEqual(bound_calls, [("pilot", "c-cli-bind", [str(wt_bind)], False)])
                    self.assertEqual(ade_claims.read_claim("c-cli-bind")["coordination"], {"role_id": "pilot", "generation": "g1"})

            # Scenario 5: draining owner reachability
            drain_snap = {"record": {**role_rec, "state": "draining"}, "revision": 11}
            with patch.object(coord, "config", return_value=cfg), patch.object(coord, "call", return_value=drain_snap):
                self.assertEqual(coord.message_owner("pilot"), "pred-1")
                with self.assertRaisesRegex(coord.CoordinationError, "ROLE_NOT_ACTIVE"):
                    coord.current_role("pilot")
            retired_snap = {"record": {**role_rec, "state": "retired"}, "revision": 12}
            with patch.object(coord, "config", return_value=cfg), patch.object(coord, "call", return_value=retired_snap):
                with self.assertRaisesRegex(coord.CoordinationError, "ROLE_RETIRED"):
                    coord.message_owner("pilot")

            # Scenario 6: role recover on Status:error owner, already-Archived:True owner, and --retire
            state_box = {"rev": 20, "rec": copy.deepcopy(role_rec), "ops": [{"record": {"id": "w-err", "state": "UNKNOWN"}}], "archived": False, "status": "error", "inbox": [{"record": {"report": {"message_id": "unproc-1"}}}]}
            wdb = wake_mod.database(cfg)
            with wdb:
                wdb.execute(
                    "INSERT INTO wakes VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("w-err", "pilot", "g1", 1, json.dumps(role_rec["owner"], sort_keys=True, separators=(",", ":")), 1, 0, "UNKNOWN", "{}", '{"replied": true}'),
                )
            wdb.close()

            def rec_proto(command, args=None, *, cfg=None, _retirement_proof=False):
                args = args or {}
                if command == "role get":
                    return {"record": copy.deepcopy(state_box["rec"]), "revision": state_box["rev"]}
                if command == "role transition":
                    state_box["rev"] += 1
                    state_box["rec"]["state"] = args["state"]
                    return {"record": copy.deepcopy(state_box["rec"]), "revision": state_box["rev"]}
                if command == "shared-operation list":
                    return copy.deepcopy(state_box["ops"])
                if command == "shared-operation inspect":
                    return next((copy.deepcopy(o) for o in state_box["ops"] if o["record"]["id"] == args["id"]), None)
                if command == "shared-operation reconcile":
                    for o in state_box["ops"]:
                        if o["record"]["id"] == args["id"]:
                            o["record"]["state"] = args["state"]
                            o["record"]["resolution"] = {"result": args.get("result"), "evidence": args.get("evidence")}
                            return copy.deepcopy(o)
                if command == "role recover-transfer":
                    self.assertTrue(_retirement_proof)
                    state_box["rev"] += 1
                    state_box["rec"]["owner"] = args["nextOwner"]
                    state_box["rec"]["ownership_epoch"] = args["priorEpoch"] + 1
                    state_box["rec"]["state"] = "active"
                    return {"record": copy.deepcopy(state_box["rec"]), "revision": state_box["rev"]}
                if command == "role retire":
                    self.assertTrue(_retirement_proof)
                    if state_box["inbox"] and args.get("abandon_unprocessed") is not True:
                        raise coord.CoordinationError("UNPROCESSED_INBOX_BLOCKS_RETIRE", "Unprocessed inbox items require abandon_unprocessed: true")
                    state_box["rev"] += 1
                    state_box["rec"]["state"] = "retired"
                    state_box["rec"]["controller"] = False
                    state_box["rec"]["wake"] = False
                    state_box["rec"]["retirement"] = {"attempt_id": args["retirement_evidence"]["attempt_id"], "abandoned_inbox_count": len(state_box["inbox"])}
                    return {"record": copy.deepcopy(state_box["rec"]), "revision": state_box["rev"]}
                raise AssertionError(command)

            def fake_native(*args):
                if args == ("daemon-status",):
                    return {"daemonVersion": "0.18.1", "serverId": "s1"}
                if args[0] == "inspect":
                    return {"Provider": "claude", "Status": "closed" if state_box["archived"] else state_box["status"], "Archived": state_box["archived"], "PendingPermissions": []}
                if args[0] == "archive":
                    state_box["archived"] = True
                    return {"status": "archived"}
                raise AssertionError(args)

            with patch.dict(os.environ, {"ADE_STATE_DIR": str(root / "claims")}), patch.object(
                coord, "config", return_value=cfg
            ), patch.object(coord, "snapshot", side_effect=lambda *a, **kw: {"record": copy.deepcopy(state_box["rec"]), "revision": state_box["rev"]}):
                recovered = handoff_mod.recover(
                    {"role_id": "pilot", "next_owner": {"host": "h1", "server": "s1", "agent": "succ-1"}, "attempt_id": "sc6-rec"},
                    cfg=cfg,
                    native_call=fake_native,
                    users=lambda _p: [],
                    protocol=rec_proto,
                )
                self.assertEqual(recovered["status"], "recovered")
                self.assertEqual(recovered["role"]["record"]["owner"]["agent"], "succ-1")
                self.assertEqual(ade_claims.read_claim("c-fence")["owner"]["agent"], "succ-1")

                # Already-Archived: True owner recovery into succ-2 (epoch 3)
                cfg_ep2 = copy.deepcopy(cfg)
                cfg_ep2["aliases"] = {"succ-1": "pilot", "succ-2": "pilot"}
                cfg_ep2["roles"]["pilot"]["successors"] = [{"host": "h1", "server": "s1", "agent": "succ-2"}]
                with patch.object(coord, "config", return_value=cfg_ep2):
                    rec_arch = handoff_mod.recover(
                        {"role_id": "pilot", "next_owner": {"host": "h1", "server": "s1", "agent": "succ-2"}, "attempt_id": "sc6-arch"},
                        cfg=cfg_ep2,
                        native_call=fake_native,
                        users=lambda _p: [],
                        protocol=rec_proto,
                    )
                    self.assertEqual(rec_arch["status"], "recovered")
                    self.assertEqual(rec_arch["role"]["record"]["ownership_epoch"], 3)

                    # --retire refuses a resource-bound role, refuses resource-free role with unprocessed inbox unless abandon_unprocessed=True, then retires cleanly
                    with self.assertRaisesRegex(coord.CoordinationError, "BOUND_RESOURCES_BLOCK_RETIRE"):
                        handoff_mod.recover(
                            {"role_id": "pilot", "retire": True, "attempt_id": "sc6-retire-bound"},
                            cfg=cfg_ep2,
                            native_call=fake_native,
                            users=lambda _p: [],
                            protocol=rec_proto,
                        )
                    state_box["rec"] = {
                        "role_id": "pilot_rf",
                        "generation": "g1",
                        "owner": {"host": "h1", "server": "s1", "agent": "succ-2"},
                        "ownership_epoch": 1,
                        "state": "active",
                        "bindings": [],
                    }
                    cfg_rf = copy.deepcopy(cfg_ep2)
                    cfg_rf["roles"]["pilot_rf"] = {"controller": True, "controlled_pilot": True, "resource_free": True, "wake": True}
                    cfg_rf["claims"] = {}
                    cfg_rf["aliases"] = {"succ-2": "pilot_rf"}
                    with patch.object(coord, "config", return_value=cfg_rf):
                        with self.assertRaisesRegex(coord.CoordinationError, "UNPROCESSED_INBOX_BLOCKS_RETIRE"):
                            handoff_mod.recover(
                                {"role_id": "pilot_rf", "retire": True, "attempt_id": "sc6-retire-blk"},
                                cfg=cfg_rf,
                                native_call=fake_native,
                                users=lambda _p: [],
                                protocol=rec_proto,
                            )
                        retired = handoff_mod.recover(
                            {"role_id": "pilot_rf", "retire": True, "abandon_unprocessed": True, "attempt_id": "sc6-retire-ok"},
                            cfg=cfg_rf,
                            native_call=fake_native,
                            users=lambda _p: [],
                            protocol=rec_proto,
                        )
                        self.assertEqual(retired["status"], "retired")
                        self.assertEqual(retired["role"]["record"]["state"], "retired")
                        self.assertFalse(retired["role"]["record"]["controller"])

            # Scenario 4: Enrolled ade-self-session full lifecycle (handoff --quiesced -> accept -> finish -> ade_send_guard redirect)
            p1 = "11111111-1111-4111-8111-111111111111"
            p2 = "22222222-2222-4222-8222-222222222222"
            ss_state = root / "ss-state"
            ss_home = root / "ss-home"
            ss_state.mkdir(mode=0o700)
            ss_home.mkdir(mode=0o700)
            ss_wt = root / "ss-wt"
            ss_wt.mkdir()
            chk = root / "ss-chk.md"
            chk.write_text("---\nrepo: p\ngoal: Verify Scenario 4 lifecycle.\n---\nCheckpoint.\n")
            ack_path = root / "ss-ack.json"
            ss_rows = {
                p1: {"Id": p1, "Provider": "claude", "Model": "sonnet", "Status": "idle", "Archived": False, "PendingPermissions": [], "Cwd": str(ss_wt), "Mode": "bypassPermissions", "AvailableModes": [{"id": "bypassPermissions", "label": "Bypass"}]},
            }
            ss_labels = {}

            def ss_runner(argv, **kwargs):
                if argv[:2] == ["git", "-C"]:
                    if "rev-parse" in argv:
                        return subprocess.CompletedProcess(argv, 0, ("a" * 40) + "\n", "")
                    if "merge-base" in argv:
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    if "log" in argv:
                        return subprocess.CompletedProcess(argv, 0, "", "")
                args = argv[4:] if argv[:2] == ["paseo", "--home"] else argv
                if args == ["provider", "ls"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{"provider": "claude", "enabled": "Enabled", "status": "available", "modes": "display labels only"}]), "")
                if args == ["workspace", "ls"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{"workspaceId": "wks_1111222233334444", "project": "p", "name": "LEAD p (main)", "cwd": str(ss_wt)}]), "")
                if args == ["daemon", "status"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"daemonVersion": "0.18.1", "serverId": "s1"}), "")
                if args[:2] == ["agent", "inspect"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(copy.deepcopy(ss_rows[args[2]])), "")
                if args[:2] == ["agent", "run"]:
                    ss_rows[p2] = {**ss_rows[p1], "Id": p2, "Status": "idle"}
                    for i, tok in enumerate(args):
                        if tok == "--label" and args[i + 1].startswith("ade.handoff="):
                            ss_labels.setdefault(args[i + 1], []).append({"id": p2})
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"agentId": p2, "status": "running"}), "")
                if args[:2] == ["agent", "ls"]:
                    for i, tok in enumerate(args):
                        if tok == "--label" and args[i + 1].startswith("ade.handoff="):
                            return subprocess.CompletedProcess(argv, 0, json.dumps(ss_labels.get(args[i + 1], [])), "")
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{"id": k} for k in ss_rows]), "")
                if args[:2] == ["agent", "archive"]:
                    ss_rows[args[2]]["Archived"] = True
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"agentId": args[2], "status": "archived"}), "")
                if args[:2] == ["agent", "update"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"agentId": args[2]}), "")
                raise AssertionError(argv)

            ss_clk = {"now": 0.0}
            ss_env = {
                "PASEO_AGENT_ID": p1,
                "PASEO_AGENT_CWD": str(ss_wt),
                "PASEO_WORKSPACE_ID": "wks_1111222233334444",
                "PASEO_HOME": str(ss_home),
                "ADE_STATE_DIR": str(ss_state),
                "ADE_SUPERVISOR_STATE_DIR": str(root / "sup"),
                "ADE_NET_RESUME_PLIST": str(root / "netres.plist"),
                "ROUTE_AGENT_AIUSE": "off",
                "ROUTE_AGENT_PASEO": "off",
            }
            sc4_owner = {"agent": p1, "epoch": 1}

            def sc4_transfer(req, **kw):
                ss_runner(["paseo", "--home", str(ss_home), "--json", "agent", "archive", p1])
                sc4_owner["agent"] = p2
                sc4_owner["epoch"] = 2
                return {"status": "transferred", "role": {"record": {"role_id": "sc4_role", "ownership_epoch": 2, "owner": {"host": "h1", "server": "s1", "agent": p2}}}}

            with patch.dict(os.environ, ss_env), patch.object(
                coord, "role_for", side_effect=lambda a, cfg=None: "sc4_role" if a in (p1, p2) else None
            ), patch.object(
                coord, "config", return_value={**cfg, "roles": {"sc4_role": {"controller": True, "controlled_pilot": True, "resource_free": True}}, "aliases": {p1: "sc4_role", p2: "sc4_role"}}
            ), patch.object(
                coord, "snapshot", side_effect=lambda *a, **kw: {"record": {"role_id": "sc4_role", "owner": {"host": "h1", "server": "s1", "agent": sc4_owner["agent"]}, "ownership_epoch": sc4_owner["epoch"], "state": "active"}, "revision": 1}
            ), patch.object(
                handoff_mod, "transfer", side_effect=sc4_transfer
            ):
                svc = ss.Service(
                    ss_state, ss_home, env=ss_env, runner=ss_runner,
                    planner=lambda p, c, **kw: {"status": "ready", "provider": p, "mode_id": "bypassPermissions", "provider_options": {}},
                    verifier=lambda pl, row: {"ok": True},
                    clock=lambda: ss_clk["now"],
                    sleep=lambda s: ss_clk.__setitem__("now", ss_clk["now"] + s),
                )
                rec_ss = svc.handoff(chk, quiesced=True)
                rec_path = Path(rec_ss["record"])
                svc.env["PASEO_AGENT_ID"] = p2
                ack_path.write_text(json.dumps({
                    "token": rec_ss["token"],
                    "checkpoint_sha256": rec_ss["checkpoint_sha256"],
                    "head": rec_ss["head"],
                    "next_action": "Continue Scenario 4 cleanly.",
                }))
                svc.accept(rec_path, ack_path)
                done_ss = svc.finish(rec_path)
                self.assertEqual(done_ss["status"], "archived")
                guard_verdict = ade_send_guard.decide(p1, lambda ident: copy.deepcopy(ss_rows[ident]), state_dir=ss_state, home=ss_home)
                self.assertEqual(guard_verdict.action, ade_send_guard.REDIRECT)
                self.assertEqual(guard_verdict.target, p2)

            # Scenario 9: coord.sock unavailable pre-connect fallback vs post-connect UNKNOWN_COORDINATION_OUTCOME
            cfg_file = root / "sc9-cfg.json"
            cfg_file.write_text(json.dumps(cfg))
            marker_file = root / "sc9-marker.json"
            marker_file.write_text(json.dumps({"config": str(cfg_file)}))
            sock = state_dir / "coord.sock"
            if sock.exists():
                sock.unlink()
            with patch.dict(os.environ, {"ADE_COORD_CONFIG": str(cfg_file), "ADE_COORD_ENROLLMENT_MARKER": str(marker_file), "ADE_COORD_METRICS": str(root / "sc9-metrics.jsonl")}):
                self.assertEqual(coord.call("daemon stats", {}, cfg=cfg), {"running": False})
                fake_proc = subprocess.CompletedProcess([], 0, b'{"ok":true,"result":{"role_id":"pilot"}}', b"")
                with patch.object(coord.subprocess, "run", return_value=fake_proc) as cli_run:
                    self.assertEqual(coord.call("role get", {"role_id": "pilot"}, cfg={**cfg, "credential_boundary": "/bin/echo"})["role_id"], "pilot")
                    self.assertEqual(cli_run.call_count, 1)

                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(str(sock))
                srv.listen(2)
                try:
                    def drop_eof():
                        c, _ = srv.accept()
                        c.recv(4096)
                        c.close()

                    t_srv = threading.Thread(target=drop_eof, daemon=True)
                    t_srv.start()
                    with self.assertRaisesRegex(coord.CoordinationError, "UNKNOWN_COORDINATION_OUTCOME"):
                        coord.call("role get", {"role_id": "pilot"}, cfg=cfg)
                    t_srv.join(timeout=2)
                finally:
                    srv.close()

            # Scenario 10: Paseo plugin hooks & compiler/evaluator smoke contract verification
            hook_src = (REPO / "plugins/ade-coord/server/hook.mjs").read_text()
            smoke_src = (REPO / "lib/ade-coord/test/plugin-loader-smoke.mjs").read_text()
            for needle in ('"agent.open.before"', '"agent.turn.after"', '"agent.close.after"'):
                self.assertIn(needle, hook_src)
                self.assertIn(needle, smoke_src)


if __name__ == "__main__":
    unittest.main()
