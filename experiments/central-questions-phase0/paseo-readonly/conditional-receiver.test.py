"""Tests use only disposable SQLite state and in-process synthetic human contexts."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest


HERE = Path(__file__).resolve().parent
spec = spec_from_file_location("conditional_receiver_fixture", HERE / "conditional-receiver.py")
fixture = module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
Binding, Grant, Ledger = fixture.Binding, fixture.Grant, fixture.Ledger


def opaque(c):
    return c * 64


def preference():
    return Binding("mac", opaque("a"), opaque("b"), opaque("c"), opaque("d"),
                   opaque("e"), 3, 1, opaque("f"), "scratch", 1000)


def get_grant(binding):
    return Grant(opaque("0"), binding.host, binding.producer, binding.scope)


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic.sqlite"
        self.expected = preference()
        self.human = object()
        self.ledger = Ledger(self.path, {self.human: get_grant(self.expected)})
        self.addCleanup(self.ledger.close)
        self.ledger.seed_fixture(self.expected)

    def submit(self, e, key=opaque("1"), choice="option_a", now=200):
        return self.ledger.submit(self.human, key, e, choice, now=now)

    def counts(self):
        return tuple(self.ledger.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("receipts", "fixture_effects"))

    def test_context_replacement_rejects_old_display_and_leaves_new_version_pending(self):
        updated = replace(self.expected, revision=2, decision_digest=opaque("2"))
        self.assertTrue(self.ledger.replace_fixture(self.expected, updated))
        self.assertFalse(self.ledger.replace_fixture(self.expected, updated))
        self.assertEqual(self.submit(self.expected), "stale_binding")
        self.assertEqual(self.ledger.inspect_fixture(updated.key), (updated, "unknown", False))
        self.assertEqual(self.counts(), (1, 0))
        self.assertEqual(self.submit(updated), "idempotency_conflict")
        self.assertEqual(self.submit(updated, opaque("2")), "recorded")

    def test_owner_and_session_change_fence_old_display_and_revision_only_forgery(self):
        updated = replace(self.expected, owner=opaque("1"), owner_session=opaque("2"),
                          owner_epoch=4, revision=2)
        with self.assertRaises(ValueError):
            self.ledger.replace_fixture(self.expected, replace(updated, owner_epoch=3))
        self.assertTrue(self.ledger.replace_fixture(self.expected, updated))
        self.assertEqual(self.submit(self.expected), "stale_binding")
        forged = replace(self.expected, revision=2, owner_epoch=4, owner=updated.owner)
        self.assertEqual(self.submit(forged, opaque("2")), "stale_binding")
        self.assertFalse(self.ledger.inspect_fixture(updated.key)[2])
        self.assertEqual(self.counts(), (2, 0))

    def test_status_changes_do_not_invalidate_exact_decision(self):
        self.ledger.status_fixture(self.expected.key, "working")
        self.assertEqual(self.submit(self.expected), "recorded")
        self.assertEqual(self.ledger.inspect_fixture(self.expected.key),
                         (self.expected, "working", True))
        self.assertEqual(self.counts(), (1, 1))

    def test_actor_scope_host_producer_occurrence_and_expiry_are_independent_fences(self):
        submit = self.ledger.submit
        self.assertEqual(submit(object(), opaque("1"), self.expected, "option_a", now=200), "forbidden")
        self.assertEqual(submit({"human": True}, opaque("1"), self.expected, "option_a", now=200), "forbidden")
        for field, val in (("host", "vm"), ("producer", opaque("3")), ("scope", "other")):
            self.assertEqual(self.submit(replace(self.expected, **{field: val})), "forbidden")
        self.assertEqual(self.submit(replace(self.expected, occurrence=opaque("4")), opaque("2")), "stale_binding")
        self.assertEqual(self.submit(replace(self.expected, producer_session=opaque("4")), opaque("3")), "stale_binding")
        self.assertEqual(self.submit(self.expected, opaque("4"), now=1000), "expired")
        self.assertFalse(self.ledger.inspect_fixture(self.expected.key)[2])
        self.assertEqual(self.counts(), (3, 0))

    def race(self, first, second):
        barrier = Barrier(2)
        def contender(args):
            source = object()
            conn = Ledger(self.path, {source: get_grant(self.expected)})
            try:
                barrier.wait(timeout=5)
                return conn.submit(source, args[0], self.expected, args[1], now=200)
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return set(pool.map(contender, [first, second]))

    def test_concurrent_same_submission_returns_same_disposition(self):
        self.assertEqual(self.race((opaque("1"), "option_a"), (opaque("1"), "option_a")), {"recorded"})
        self.assertEqual(self.counts(), (1, 1))

    def test_concurrent_different_submissions_admit_one(self):
        self.assertEqual(self.race((opaque("1"), "option_a"), (opaque("2"), "option_b")),
                         {"recorded", "already_decided"})
        self.assertEqual(self.counts(), (2, 1))

    def test_concurrent_same_key_but_changed_submission_conflicts(self):
        self.assertEqual(self.race((opaque("1"), "option_a"), (opaque("1"), "option_b")),
                         {"recorded", "idempotency_conflict"})
        self.assertEqual(self.counts(), (1, 1))

    def test_concurrent_replacement_and_submission_never_decide_replacement(self):
        barrier = Barrier(2)
        fresh = replace(self.expected, revision=2, decision_digest=opaque("2"))
        def rebind():
            receiver = Ledger(self.path)
            try:
                barrier.wait(timeout=5)
                return receiver.replace_fixture(self.expected, fresh)
            finally:
                receiver.close()
        def submit():
            human = object()
            receiver = Ledger(self.path, {human: get_grant(self.expected)})
            try:
                barrier.wait(timeout=5)
                return receiver.submit(human, opaque("1"), self.expected, "option_a", now=200)
            finally:
                receiver.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(rebind)
            second = pool.submit(submit)
            changed, decision = first.result(), second.result()
        if changed:
            self.assertEqual(decision, "stale_binding")
            self.assertEqual(self.ledger.inspect_fixture(fresh.key), (fresh, "unknown", False))
            self.assertEqual(self.counts(), (1, 0))
        else:
            self.assertEqual(decision, "recorded")
            self.assertEqual(self.ledger.inspect_fixture(fresh.key), (self.expected, "unknown", True))
            self.assertEqual(self.counts(), (1, 1))

    def test_failed_transaction_does_not_persist_decision_or_fixture_effect(self):
        self.ledger.db.execute("""CREATE TEMP TRIGGER fail_receipt BEFORE INSERT ON receipts
                                  BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.submit(self.expected)
        self.assertEqual(self.counts(), (0, 0))
        self.assertFalse(self.ledger.inspect_fixture(self.expected.key)[2])
        self.ledger.db.execute("DROP TRIGGER fail_receipt")
        self.assertEqual(self.submit(self.expected), "recorded")

    def test_lost_response_after_commit_then_new_process_replays_once(self):
        # Child commits then exits before returning anything, without orderly database close.
        failed = subprocess.run([sys.executable, "-B", __file__, "drop-reply", str(self.path)],
                                capture_output=True, timeout=10, check=False)
        self.assertEqual(failed.returncode, 93, failed.stderr.decode())
        self.assertEqual(failed.stdout, b"")
        resumed = subprocess.run([sys.executable, "-B", __file__, "resume", str(self.path)],
                                 capture_output=True, timeout=10, check=True, text=True)
        self.assertEqual(resumed.stdout.strip(), "recorded")
        self.assertEqual(self.counts(), (1, 1))


def child(mode, path):
    expected = preference()
    source = object()
    receiver = Ledger(path, {source: get_grant(expected)})
    outcome = receiver.submit(source, opaque("1"), expected, "option_a", now=200)
    if mode == "drop-reply":
        if outcome != "recorded":
            raise RuntimeError("unexpected child disposition")
        os._exit(93)
    receiver.close()
    print(outcome)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in ("drop-reply", "resume"):
        child(*sys.argv[1:])
    else:
        unittest.main()
