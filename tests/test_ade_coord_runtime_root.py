"""Coordination runtime-root resolution: a checkout without node_modules must use the installed bundle (2026-11-29)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import ade_coord as coord
import ade_send_guard as guard


def make_root(base, loadable):
    (base / "lib/ade-coord").mkdir(parents=True)
    (base / "lib/ade-coord/cli.js").write_text("")
    if loadable:
        (base / "lib/ade-coord/node_modules").mkdir()
    return base


class RuntimeRootTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.checkout = Path(self.tmp.name) / "checkout"
        self.checkout.mkdir()
        env = {k: v for k, v in os.environ.items() if k != coord.BUNDLE_ENV}
        env["HOME"] = str(self.home)
        for ctx in (patch.dict(os.environ, env, clear=True), patch.object(coord, "ROOT", self.checkout)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def bundle(self, loadable=True):
        return make_root(self.home / coord.DEFAULT_BUNDLE, loadable)

    def test_bundle_preferred_when_checkout_lacks_node_modules(self):
        make_root(self.checkout, False)
        bundle = self.bundle()
        self.assertEqual(coord.runtime_root(), bundle)

    def test_checkout_used_when_it_is_loadable(self):
        make_root(self.checkout, True)
        self.bundle()
        self.assertEqual(coord.runtime_root(), self.checkout)

    def test_checkout_used_when_no_bundle_exists(self):
        make_root(self.checkout, False)
        self.assertEqual(coord.runtime_root(), self.checkout)

    def test_unloadable_bundle_is_ignored(self):
        make_root(self.checkout, False)
        self.bundle(False)
        self.assertEqual(coord.runtime_root(), self.checkout)

    def test_explicit_env_wins_and_bad_env_fails_closed(self):
        make_root(self.checkout, True)
        other = make_root(Path(self.tmp.name) / "other", True)
        with patch.dict(os.environ, {coord.BUNDLE_ENV: str(other)}):
            self.assertEqual(coord.runtime_root(), other)
        with patch.dict(os.environ, {coord.BUNDLE_ENV: str(Path(self.tmp.name) / "missing")}):
            with self.assertRaises(coord.CoordinationError):
                coord.runtime_root()

    def test_call_runs_cli_from_bundle(self):
        make_root(self.checkout, False)
        bundle = self.bundle()
        marker = Path(self.tmp.name) / "enrolled"
        marker.write_text("{}")
        cfg = {"generation": "g", "state_dir": str(Path(self.tmp.name) / "s")}
        response = subprocess.CompletedProcess([], 0, b'{"ok":true,"result":{}}', b"")
        with patch.dict(os.environ, {"ADE_COORD_ENROLLMENT_MARKER": str(marker)}), \
                patch.object(coord.subprocess, "run", return_value=response) as run:
            coord.call("outbox status", {}, cfg=cfg)
        self.assertEqual(run.call_args.args[0][1], str(bundle / "lib/ade-coord/cli.js"))

    def test_guard_still_refuses_when_lookup_fails(self):
        def boom(identifier):
            raise coord.CoordinationError("UNKNOWN_COORDINATION_OUTCOME")
        with patch.object(coord, "message_owner", boom):
            d = guard.guard("t-1", paseo="/nonexistent/paseo", env={})
        self.assertEqual(d.action, guard.REFUSE)
        self.assertIn("enrolled authority unavailable", d.reason)


if __name__ == "__main__":
    unittest.main()
