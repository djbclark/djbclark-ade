"""Single-local-authority SQLite fixture; no native response or external execution."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import sqlite3

TOKEN = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
OPAQUE = re.compile(r"[0-9a-f]{64}")
CHOICES = ("option_a", "option_b")
STATUSES = ("unknown", "idle", "working")


def matches(regex, value):
    return isinstance(value, str) and regex.fullmatch(value) is not None


def counter(value):
    return type(value) is int and 0 <= value < 2**53


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Binding:
    host: str
    producer: str
    occurrence: str
    producer_session: str
    owner: str
    owner_session: str
    owner_epoch: int
    revision: int
    decision_digest: str
    scope: str
    expires_at: int

    def __post_init__(self):
        opaque = (self.producer, self.occurrence, self.producer_session,
                  self.owner, self.owner_session, self.decision_digest)
        if (not all(matches(OPAQUE, value) for value in opaque)
                or not matches(TOKEN, self.host) or not matches(TOKEN, self.scope)
                or not all(counter(x) for x in (self.owner_epoch, self.revision, self.expires_at))
                or self.revision == 0):
            raise ValueError("invalid fixture binding")

    @property
    def key(self):
        return (self.host, self.producer, self.occurrence)

    def encoded(self):
        return canonical(asdict(self))


@dataclass(frozen=True)
class Grant:
    principal: str
    host: str
    producer: str
    scope: str

    def __post_init__(self):
        if (not matches(OPAQUE, self.principal) or not matches(OPAQUE, self.producer)
                or not matches(TOKEN, self.host) or not matches(TOKEN, self.scope)):
            raise ValueError("invalid fixture grant")

    def permits(self, binding):
        return (self.host, self.producer, self.scope) == (
            binding.host, binding.producer, binding.scope)


class Ledger:
    """Caller supplies a trusted handle-to-grant map; the fixture authenticates nobody."""

    def __init__(self, path, human_sources=None):
        self.human_sources = dict(human_sources or {})
        if any(type(key) is not object or type(value) is not Grant
               for key, value in self.human_sources.items()):
            raise ValueError("fixture policy requires opaque local human handles")
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS questions (
                host TEXT NOT NULL, producer TEXT NOT NULL, occurrence TEXT NOT NULL,
                binding TEXT NOT NULL, status TEXT NOT NULL, decided INTEGER NOT NULL CHECK(decided IN (0, 1)),
                PRIMARY KEY (host, producer, occurrence)
            );
            CREATE TABLE IF NOT EXISTS receipts (
                principal TEXT NOT NULL, submission_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                disposition TEXT NOT NULL, PRIMARY KEY (principal, submission_id)
            );
            CREATE TABLE IF NOT EXISTS fixture_effects (
                host TEXT NOT NULL, producer TEXT NOT NULL, occurrence TEXT NOT NULL,
                principal TEXT NOT NULL, submission_id TEXT NOT NULL, choice TEXT NOT NULL,
                PRIMARY KEY (host, producer, occurrence),
                FOREIGN KEY (host, producer, occurrence) REFERENCES questions (host, producer, occurrence)
            );
        """)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def seed_fixture(self, binding):
        """Privileged synthetic setup. Not a client-callable producer interface."""
        if type(binding) is not Binding or binding.revision != 1:
            raise ValueError("initial revision must be one")
        with self.transaction():
            self.db.execute("INSERT INTO questions VALUES (?, ?, ?, ?, 'unknown', 0)",
                            (*binding.key, binding.encoded()))

    def replace_fixture(self, expected, fresh):
        """Privileged synthetic successor; still requires exact prior binding and pending state."""
        if type(expected) is not Binding or type(fresh) is not Binding:
            raise ValueError("invalid binding")
        ownership_changed = (expected.owner, expected.owner_session) != (fresh.owner, fresh.owner_session)
        if (expected.key != fresh.key or fresh.revision != expected.revision + 1
                or fresh.owner_epoch < expected.owner_epoch
                or (ownership_changed and fresh.owner_epoch == expected.owner_epoch)):
            raise ValueError("invalid replacement fence")
        with self.transaction():
            result = self.db.execute(
                "UPDATE questions SET binding=? WHERE host=? AND producer=? AND occurrence=? AND binding=? AND decided=0",
                (fresh.encoded(), *expected.key, expected.encoded()))
            return result.rowcount == 1

    def status_fixture(self, key, status):
        """Presentation-only update: the decision binding is unchanged."""
        if status not in STATUSES:
            raise ValueError("invalid status")
        with self.transaction():
            self.db.execute("UPDATE questions SET status=? WHERE host=? AND producer=? AND occurrence=?",
                            (status, *key))

    def inspect_fixture(self, key):
        row = self.db.execute(
            "SELECT binding, status, decided FROM questions WHERE host=? AND producer=? AND occurrence=?", key
        ).fetchone()
        return (Binding(**json.loads(row[0])), row[1], bool(row[2])) if row else None

    def submit(self, human_source, submission_id, expected, choice, *, now):
        """Exact compare-and-set and immutable disposition at one database authority."""
        if (type(expected) is not Binding or not matches(OPAQUE, submission_id)
                or type(choice) is not str or choice not in CHOICES or not counter(now)):
            return "invalid"
        grant = self.human_sources.get(human_source) if type(human_source) is object else None
        if grant is None or not grant.permits(expected):
            return "forbidden"
        b = expected.encoded()
        fingerprint = hashlib.sha256(canonical([b, choice]).encode()).hexdigest()
        with self.transaction():
            previous = self.db.execute(
                "SELECT fingerprint, disposition FROM receipts WHERE principal=? AND submission_id=?",
                (grant.principal, submission_id)).fetchone()
            if previous:
                return previous[1] if previous[0] == fingerprint else "idempotency_conflict"
            row = self.db.execute(
                "SELECT binding, decided FROM questions WHERE host=? AND producer=? AND occurrence=?",
                expected.key).fetchone()
            if row is None or row[0] != b:
                outcome = "stale_binding"
            elif now >= expected.expires_at:
                outcome = "expired"
            elif row[1]:
                outcome = "already_decided"
            else:
                changed = self.db.execute(
                    "UPDATE questions SET decided=1 WHERE host=? AND producer=? AND occurrence=? AND binding=? AND decided=0",
                    (*expected.key, b)).rowcount
                if changed != 1:
                    raise RuntimeError("fixture CAS lost")
                self.db.execute(
                    "INSERT INTO fixture_effects VALUES (?, ?, ?, ?, ?, ?)",
                    (*expected.key, grant.principal, submission_id, choice))
                outcome = "recorded"
            self.db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)",
                            (grant.principal, submission_id, fingerprint, outcome))
            return outcome
