"""Unit tests for Section G socket IPC fallback rules, pinned boundaries, and daemon.lock singleton execution."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import ade_coord as coord


class SocketErrorTableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.marker = self.root / "enrolled.json"
        self.manifest = self.root / "generation.json"
        self.cfg_path = self.root / "config.json"
        self.manifest.write_text(json.dumps({"generation": "g1", "reconciled": True}))
        self.cfg_path.write_text(json.dumps({
            "generation": "g1",
            "generation_manifest": str(self.manifest),
            "state_dir": str(self.state),
            "identity": {"host": "h1", "server": "s1"},
            "roles": {},
            "claims": {},
            "aliases": {},
            "assignments": {},
        }))
        self.marker.write_text(json.dumps({"config": str(self.cfg_path)}))
        self.cfg = json.loads(self.cfg_path.read_text())

    def test_enoent_falls_back_to_cli_and_daemon_stats_reports_not_running(self):
        with patch.dict(os.environ, {"ADE_COORD_ENROLLMENT_MARKER": str(self.marker), "ADE_COORD_METRICS": str(self.root / "m.jsonl")}):
            stats = coord.call("daemon stats", {}, cfg=self.cfg)
            self.assertEqual(stats, {"running": False})
            fake = subprocess.CompletedProcess([], 0, b'{"ok":true,"result":{"role_id":"r"}}', b"")
            with patch.object(coord.subprocess, "run", return_value=fake) as run_mock:
                res = coord.call("role get", {"role_id": "r"}, cfg={**self.cfg, "credential_boundary": "/bin/echo"})
            self.assertEqual(res, {"role_id": "r"})
            self.assertEqual(run_mock.call_count, 1)
            lines = [json.loads(line) for line in (self.root / "m.jsonl").read_text().splitlines()]
            self.assertTrue(any(row.get("ipc_fallbacks") == 1 for row in lines))

    def test_post_connect_eof_or_error_never_falls_back_to_cli(self):
        sock_path = self.state / "coord.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(4)
        self.addCleanup(srv.close)

        mode = {"kind": "eof"}

        def serve():
            for _ in range(3):
                conn, _ = srv.accept()
                conn.recv(4096)
                if mode["kind"] == "eof":
                    conn.close()
                elif mode["kind"] == "coord_err":
                    conn.sendall(b'{"ok":false,"error":{"code":"STALE"}}\n')
                    conn.close()
                elif mode["kind"] == "ok":
                    conn.sendall(b'{"ok":true,"result":{"from":"sock"}}\n')
                    conn.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()

        with patch.dict(os.environ, {"ADE_COORD_ENROLLMENT_MARKER": str(self.marker)}), \
                patch.object(coord.subprocess, "run", side_effect=AssertionError("must not fall back")):
            with self.assertRaisesRegex(coord.CoordinationError, "UNKNOWN_COORDINATION_OUTCOME"):
                coord.call("inbox intake", {"role_id": "r"}, cfg=self.cfg)
            mode["kind"] = "coord_err"
            with self.assertRaisesRegex(coord.CoordinationError, "STALE"):
                coord.call("role transition", {"state": "draining"}, cfg=self.cfg)
            mode["kind"] = "ok"
            res = coord.call("role get", {"role_id": "r"}, cfg=self.cfg)
            self.assertEqual(res, {"from": "sock"})
        t.join(timeout=5)

    def test_symlink_socket_fails_closed_without_fallback(self):
        sock_path = self.state / "coord.sock"
        target = self.root / "other"
        target.write_text("x")
        sock_path.symlink_to(target)
        with patch.dict(os.environ, {"ADE_COORD_ENROLLMENT_MARKER": str(self.marker)}), \
                patch.object(coord.subprocess, "run", side_effect=AssertionError("must not fall back on untrusted socket")):
            with self.assertRaisesRegex(coord.CoordinationError, "COORD_SOCKET_UNTRUSTED"):
                coord.call("role get", {"role_id": "r"}, cfg=self.cfg)

    def test_broker_provision_never_uses_coord_sock(self):
        sock_path = self.state / "coord.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        self.addCleanup(srv.close)
        fake = subprocess.CompletedProcess([], 0, b'{"ok":true,"result":{"object_store":"ADE_ARTIFACTS_V1"}}', b"")
        with patch.dict(os.environ, {"ADE_COORD_ENROLLMENT_MARKER": str(self.marker)}), \
                patch.object(coord.subprocess, "run", return_value=fake) as run_mock:
            res = coord.call("broker provision", {"confirm": "ADE_COORD_V1"}, cfg={**self.cfg, "credential_boundary": "/bin/echo"})
        self.assertEqual(res["object_store"], "ADE_ARTIFACTS_V1")
        self.assertEqual(run_mock.call_count, 1)

    def test_report_publish_buffers_offline_even_when_socket_unavailable(self):
        # Socket points nowhere (missing), boundary fails -> offline SQLite row must already exist.
        report = {"role_id": "r1", "message_id": "m1", "payload": {"x": 1}}
        with patch.dict(os.environ, {"ADE_COORD_ENROLLMENT_MARKER": str(self.marker)}), \
                patch.object(coord, "pinned_credential_boundary", side_effect=coord.CoordinationError("MANAGED_BOUNDARY_UNAVAILABLE")):
            # If node_modules is absent in this checkout, mock report buffer invocation or run via existing bundle.
            if (ROOT / "lib/ade-coord/node_modules").is_dir() or (Path.home() / ".local/share/djbclark-ade/coord/current/lib/ade-coord/node_modules").is_dir():
                with self.assertRaisesRegex(coord.CoordinationError, "MANAGED_BOUNDARY_UNAVAILABLE"):
                    coord.call("report publish", {"report": report}, cfg=self.cfg)
                rows = coord.call("outbox status", {}, cfg=self.cfg)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["stage"], "local-buffered")


class FlockExecTests(unittest.TestCase):
    def test_second_concurrent_daemon_exits_75(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            flock_exec = ROOT / "bin/ade_coord_flock_exec.py"
            p1 = subprocess.Popen([
                sys.executable, str(flock_exec), "--state-dir", str(state), "--",
                sys.executable, "-c", "import sys,time; sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(10)",
            ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(p1.stdout.readline().strip(), "ready")
                p2 = subprocess.run([
                    sys.executable, str(flock_exec), "--state-dir", str(state), "--",
                    sys.executable, "-c", "print('should not run')",
                ], capture_output=True, text=True, timeout=10)
                self.assertEqual(p2.returncode, 75)
                self.assertNotIn("should not run", p2.stdout)
            finally:
                p1.terminate()
                p1.wait(timeout=5)
                if p1.stdout:
                    p1.stdout.close()
                if p1.stderr:
                    p1.stderr.close()

    def test_pinned_credential_boundary_rejects_world_writable_explicit_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "writable-boundary"
            bad.write_text("#!/bin/sh\nprintf M\n", encoding="utf-8")
            bad.chmod(0o777)
            with self.assertRaisesRegex(coord.CoordinationError, "MANAGED_BOUNDARY_UNAVAILABLE"):
                coord.pinned_credential_boundary({"credential_boundary": str(bad)})
            bad.chmod(0o775)
            with self.assertRaisesRegex(coord.CoordinationError, "MANAGED_BOUNDARY_UNAVAILABLE"):
                coord.pinned_credential_boundary({"credential_boundary": str(bad)})
            sub = Path(tmp) / "sub"
            sub.mkdir()
            sub.chmod(0o775)
            good = sub / "b"
            good.write_text("#!/bin/sh\nprintf M\n", encoding="utf-8")
            good.chmod(0o700)
            with self.assertRaisesRegex(coord.CoordinationError, "MANAGED_BOUNDARY_UNAVAILABLE"):
                coord.pinned_credential_boundary({"credential_boundary": str(good)})


if __name__ == "__main__":
    unittest.main()
