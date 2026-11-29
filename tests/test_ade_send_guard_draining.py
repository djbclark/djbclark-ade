"""Send guard vs a drained role (2026-11-29): a draining role's owner stays reachable; other states still fail closed."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import ade_coord as coord
import ade_send_guard as guard

OWNER = "2f3c8611-f52f-4382-9998-919f71c0065d"
CFG = {"generation": "g", "roles": {"r": {}}}


def record(state):
    return {"record": {"state": state, "generation": "g", "owner": {"agent": OWNER}}, "revision": 102}


class MessageOwnerTests(unittest.TestCase):
    def lookup(self, state):
        with patch.object(coord, "config", return_value=CFG), \
                patch.object(coord, "role_for", return_value="r"), \
                patch.object(coord, "call", return_value=record(state)):
            return coord.message_owner(OWNER)

    def test_active_and_draining_return_the_owner(self):
        self.assertEqual(self.lookup("active"), OWNER)
        self.assertEqual(self.lookup("draining"), OWNER)

    def test_other_states_still_refuse(self):
        for state in ("retired", "quiescent", "transferring", ""):
            with self.subTest(state=state), self.assertRaises(coord.CoordinationError):
                self.lookup(state)

    def test_unenrolled_target_is_none(self):
        with patch.object(coord, "config", return_value=CFG), patch.object(coord, "role_for", return_value=None):
            self.assertIsNone(coord.message_owner("someone"))

    def test_current_role_keeps_active_only_contract(self):
        with patch.object(coord, "config", return_value=CFG), \
                patch.object(coord, "role_for", return_value="r"), \
                patch.object(coord, "call", return_value=record("draining")):
            with self.assertRaises(coord.CoordinationError):
                coord.current_role(OWNER)


class GuardDrainingTests(unittest.TestCase):
    def test_guard_passes_a_live_draining_owner(self):
        with patch.object(coord, "message_owner", return_value=OWNER), \
                patch.object(guard, "paseo_inspect", return_value=lambda _id: {"Archived": False}):
            d = guard.guard(OWNER, paseo="/nonexistent/paseo", env={})
        self.assertEqual(d.action, guard.PASS)
        self.assertEqual(d.target, OWNER)

    def test_guard_refuses_an_archived_draining_owner(self):
        with patch.object(coord, "message_owner", return_value=OWNER), \
                patch.object(guard, "paseo_inspect", return_value=lambda _id: {"Archived": True}):
            d = guard.guard(OWNER, paseo="/nonexistent/paseo", env={})
        self.assertEqual(d.action, guard.REFUSE)


if __name__ == "__main__":
    unittest.main()
