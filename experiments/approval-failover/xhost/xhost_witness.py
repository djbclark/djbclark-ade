"""Persist monotonic independent checkpoints from linearizable ledger reads."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import stat
import tempfile
from pathlib import Path

from xhost_ledger import Witness
from xhost_manifest import FIXTURE_RE

FIELDS = ("epoch", "receipt_count", "commit_count", "min_revision")


def observe(ledger, attempts=3):
    """Read all counters at one observed etcd header revision or fail closed."""
    for _ in range(attempts):
        policy, receipts, commits = (ledger.kv.read(key, linearizable=True)
                                     for key in (ledger.k_policy, ledger.k_count, ledger.k_commits))
        revision = policy.header_revision
        if revision == receipts.header_revision == commits.header_revision:
            return {"epoch": policy.value["epoch"], "receipt_count": receipts.value["n"],
                    "commit_count": commits.value["n"], "min_revision": revision}
    raise ValueError("could not observe counters at the same revision")


class WitnessWriter:
    def __init__(self, directory, fixture_id, *, clock=None):
        if not FIXTURE_RE.fullmatch(fixture_id):
            raise ValueError("invalid witness fixture id")
        self.directory = Path(directory)
        mode = self.directory.lstat()
        if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
            raise ValueError("witness directory must be owned by the observer and private")
        self.path = self.directory / f"{fixture_id}.json"
        self.fixture_id = fixture_id
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def advance(self, ledger):
        """Call after a commit, revocation or receipt, before advancing the scenario."""
        if ledger.pins.fixture_id != self.fixture_id:
            raise ValueError("witness and ledger fixture differ")
        lock = self.path.with_suffix(".lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            return self._publish(observe(ledger))

    def _publish(self, observation):
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("witness clock must include a UTC offset")
        if any(type(observation[k]) is not int or observation[k] < 0 for k in FIELDS):
            raise ValueError("invalid witness ledger counters")
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(fd) as file:
                previous = Witness.from_json(file.read(), 0)
            if (previous.fixture_id != self.fixture_id or now < previous.issued_at
                    or any(observation[k] < getattr(previous, k) for k in FIELDS)):
                raise ValueError("refusing witness rollback or fixture mismatch")
        payload = {"fixture_id": self.fixture_id, **observation, "issued_at": now.isoformat()}
        fd, temporary = tempfile.mkstemp(dir=self.directory, prefix=".witness.")
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(payload, file)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            dfd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return payload
