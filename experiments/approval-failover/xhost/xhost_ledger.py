"""Cross-host adapter: authenticated ledger client, witness gate and effect pipeline.

Separate from the loopback runner (`../real_routes.py`), which is unchanged and
still refuses anything but loopback. Nothing here starts a host, opens a
listener or contacts a network at import time. Synthetic data only.

Four things stay distinct, each with its own result state:
  1. transport delivery   DELIVERED: an envelope arrived by NATS or the peer route; it carries no authority.
  2. authority commit     COMMITTED / ALREADY_COMMITTED: a linearizable compare-and-set on the ledger.
  3. sink application     the idempotent sink applied an effect; its reply may be lost.
  4. receipt record       RECEIPT_RECORDED: the ledger holds the one receipt for this effect.
A signed output or Ref establishes provenance only. It is recorded, never used as approval.
A timeout is unknown (COMMIT_UNKNOWN), never a denial: retry the same ID, reconcile by reading it.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import sqlite3
import ssl
import uuid
from dataclasses import dataclass, field
from enum import Enum


class State(str, Enum):
    DELIVERED = "delivered"
    COMMITTED = "committed"
    ALREADY_COMMITTED = "already-committed"
    COMMIT_UNKNOWN = "commit-unknown"
    NO_QUORUM = "no-quorum"
    NO_WITNESS = "no-fresh-witness"
    QUARANTINED = "quarantined"
    CONFLICT = "conflict"
    STALE = "stale"
    REJECTED = "rejected"
    PENDING = "pending"
    RECEIPT_RECORDED = "receipt-recorded"
    RECEIPT_UNRECORDED = "receipt-unrecorded"
    SINK_REPLY_LOST = "sink-reply-lost"
    NOT_COMMITTED = "not-committed"


@dataclass
class Result:
    state: State
    detail: str = ""
    receipt: str | None = None
    sink_calls: int = 0


class KvUnavailable(Exception):
    """No quorum, timeout, TLS or pin failure: the outcome of this call is unknown."""


class NotSent(KvUnavailable):
    """Connect, handshake or pin failed before any request bytes were written: safe to try another endpoint."""


class RollbackSuspected(Exception):
    """A response shows an older store than this client has already seen, or another cluster."""


@dataclass(frozen=True)
class Row:
    value: object | None
    mod_revision: int
    header_revision: int


@dataclass(frozen=True)
class Cmp:
    kind: str  # "mod" | "absent"
    key: str
    revision: int = 0


# ---------------------------------------------------------------- authenticated etcd client

class RevisionGuard:
    """Per-client rollback detector: revisions never go backwards, the cluster id never changes.

    A detection latches: every later observation raises until `clear()` is called after an explicit
    reconcile, even if the restored store's revision later passes the old high-water mark. With `path`
    the high-water mark and latch survive a client restart (atomic write, mode 0600). It only sees
    this client's own history: a snapshot newer than anything this client or the witness recorded is
    not detected (see XHOST-PLAN.md section VIII).
    """

    def __init__(self, path: str | None = None):
        self.path, self.cluster_id, self.revision, self.tripped = path, None, 0, None
        if path and os.path.exists(path):
            d = json.load(open(path))
            self.cluster_id, self.revision, self.tripped = d["cluster_id"], d["revision"], d.get("tripped")

    def _save(self):
        if self.path:
            tmp = f"{self.path}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"cluster_id": self.cluster_id, "revision": self.revision, "tripped": self.tripped}, f)
            os.replace(tmp, self.path)

    def _trip(self, why: str):
        self.tripped = self.tripped or why
        self._save()
        raise RollbackSuspected(why)

    def clear(self):
        """Explicit operator reconcile: forget the latch and the old high-water mark."""
        self.tripped, self.cluster_id, self.revision = None, None, 0
        self._save()

    def observe(self, header: dict):
        if self.tripped:
            raise RollbackSuspected(f"latched: {self.tripped}")
        cid = header.get("cluster_id")
        try:
            rev = int(header["revision"])
        except (KeyError, TypeError, ValueError):
            raise RollbackSuspected("response header has no revision") from None
        if not cid:
            self._trip("response header has no cluster id")
        if self.cluster_id is None:
            self.cluster_id = cid
        elif cid != self.cluster_id:
            self._trip(f"cluster id changed: {self.cluster_id} -> {cid}")
        if rev < self.revision:
            self._trip(f"revision went backwards: {self.revision} -> {rev}")
        self.revision = rev
        self._save()
        return rev


@dataclass(frozen=True)
class Endpoint:
    address: str
    port: int
    cert_sha256: str


def cert_pin_ok(der: bytes, pin_hex: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(der).hexdigest(), pin_hex.lower())


def _b64(v) -> str:
    return base64.b64encode((v if isinstance(v, str) else json.dumps(v, sort_keys=True)).encode()).decode()


class EtcdTlsKv:
    """etcd v3 JSON gateway over mutual TLS with a pinned leaf certificate per endpoint.

    Reads are linearizable and may fail over between endpoints. A write fails over to the next
    endpoint after any failure, including a hung or unanswered request: every write compares the
    revision (or absence) of a key it also writes, so if the first attempt did apply, the retry's
    compare fails (False) and the caller reconciles to ALREADY_COMMITTED. If every endpoint fails the
    caller sees KvUnavailable (outcome unknown) and reconciles by reading the ID.
    """

    def __init__(self, endpoints, ca_file, cert_file, key_file, timeout=2.0, guard=None):
        if not endpoints:
            raise ValueError("explicit endpoints required: no discovery")
        self.endpoints = list(endpoints)
        self.timeout = timeout
        self.guard = guard or RevisionGuard()
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca_file)
        ctx.check_hostname = False  # identity is the pinned leaf certificate, checked in _post
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert_file, key_file)
        self.ctx = ctx

    def _post(self, ep: Endpoint, path: str, payload: dict) -> dict:
        c = http.client.HTTPSConnection(ep.address, ep.port, timeout=self.timeout, context=self.ctx)
        try:
            try:
                c.connect()
            except (OSError, ssl.SSLError) as e:
                raise NotSent(f"{ep.address}:{ep.port}: {type(e).__name__}") from e
            der = c.sock.getpeercert(binary_form=True) if c.sock else None
            if not der or not cert_pin_ok(der, ep.cert_sha256):
                raise NotSent(f"certificate pin mismatch for {ep.address}:{ep.port}")
            c.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            r = c.getresponse()
            body = json.loads(r.read())
            if r.status != 200 or "error" in body or not isinstance(body.get("header"), dict):
                raise KvUnavailable(f"{ep.address}:{ep.port} status {r.status}")
            return body
        except (OSError, ssl.SSLError, http.client.HTTPException, ValueError, AttributeError, KeyError, TypeError) as e:
            raise KvUnavailable(f"{ep.address}:{ep.port}: {type(e).__name__}") from e
        finally:
            c.close()

    def read(self, key: str, linearizable: bool = True) -> Row:
        last = None
        for ep in self.endpoints:
            try:
                d = self._post(ep, "/v3/kv/range", {"key": _b64(key), "serializable": not linearizable})
            except KvUnavailable as e:
                last = e
                continue
            rev = self.guard.observe(d["header"])
            if "kvs" not in d:
                return Row(None, 0, rev)
            try:
                kv = d["kvs"][0]
                return Row(json.loads(base64.b64decode(kv["value"])), int(kv["mod_revision"]), rev)
            except (KeyError, IndexError, TypeError, ValueError) as e:
                raise KvUnavailable(f"malformed range response: {type(e).__name__}") from e
        raise KvUnavailable(str(last))

    def txn(self, compare, puts) -> bool:
        comp = []
        for c in compare:
            if c.kind == "mod":
                comp.append({"key": _b64(c.key), "target": "MOD", "result": "EQUAL", "mod_revision": str(c.revision)})
            else:
                comp.append({"key": _b64(c.key), "target": "VERSION", "result": "EQUAL", "version": "0"})
        ops = [{"request_put": {"key": _b64(k), "value": _b64(v)}} for k, v in puts]
        last = None
        for ep in self.endpoints:  # every write is a CAS on a key it also writes: a retry elsewhere is safe
            try:
                d = self._post(ep, "/v3/kv/txn", {"compare": comp, "success": ops})
            except KvUnavailable as e:
                last = e
                continue
            self.guard.observe(d["header"])
            return bool(d.get("succeeded", False))
        raise KvUnavailable(str(last))


# ---------------------------------------------------------------- envelope, witness

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
ENVELOPE_KEYS = {"id", "answer", "epoch", "fixture_id", "operator", "agent", "recipient",
                 "decision_revision", "effect_id", "provenance"}


@dataclass(frozen=True)
class Pins:
    """Expected synthetic identity strings. NOT authentication: the envelope is unauthenticated text, so
    anyone who can publish on a route can fill these in. The ledger's mutual TLS authenticates the adapter
    process, not the operator. Operator/signer authentication is a separate, unproved obligation; until a
    signature over the canonical envelope is checked against a pinned key, this canary measures delivery
    and ledger behavior only."""
    fixture_id: str
    operator: str
    agent: str
    recipient: str


@dataclass(frozen=True)
class Envelope:
    id: str
    answer: str
    epoch: int
    decision_revision: int
    effect_id: str
    provenance: dict

    @classmethod
    def parse(cls, raw: str | bytes, pins: Pins) -> "Envelope":
        d = json.loads(raw)
        if not isinstance(d, dict) or set(d) != ENVELOPE_KEYS:
            raise ValueError("envelope keys")
        for k in ("fixture_id", "operator", "agent", "recipient"):
            if d[k] != getattr(pins, k):
                raise ValueError(f"envelope {k} does not match the pinned value")
        if not ID_RE.match(str(d["id"])) or not ID_RE.match(str(d["effect_id"])):
            raise ValueError("id shape")
        if d["answer"] not in ("allow", "deny"):
            raise ValueError("answer")
        for k in ("epoch", "decision_revision"):
            if not isinstance(d[k], int) or isinstance(d[k], bool) or d[k] < 1:
                raise ValueError(k)
        if not isinstance(d["provenance"], dict):
            raise ValueError("provenance")
        return cls(d["id"], d["answer"], d["epoch"], d["decision_revision"], d["effect_id"], d["provenance"])


MAX_CLOCK_SKEW_SECONDS = 30


@dataclass(frozen=True)
class Witness:
    """Out-of-band checkpoint kept outside the voters' snapshots. Not a voter; it never grants.

    The checkpoint file is unauthenticated JSON written by the observer; protecting it is the observer
    host's job. It only catches a ledger *behind* the checkpoint, so the observer must advance it on every
    commit and receipt for a restore to a point after the last checkpoint to be caught. Revisions alone are
    not enough (`etcdutl snapshot restore --bump-revision` lifts them), so the ledger keeps monotonic
    commit and receipt counters that the checkpoint carries."""
    fixture_id: str
    epoch: int
    receipt_count: int
    min_revision: int
    commit_count: int
    issued_at: dt.datetime
    max_age_seconds: int

    @classmethod
    def from_json(cls, text: str, max_age_seconds: int) -> "Witness":
        d = json.loads(text)
        for key in ("epoch", "receipt_count", "min_revision", "commit_count"):
            if type(d[key]) is not int or d[key] < 0:
                raise ValueError(f"invalid witness {key}")
        return cls(d["fixture_id"], d["epoch"], d["receipt_count"], d["min_revision"],
                   d["commit_count"], dt.datetime.fromisoformat(d["issued_at"].replace("Z", "+00:00")), max_age_seconds)

    def gate(self, fixture_id: str, epoch: int, receipts: int, revision: int, commits: int, now: dt.datetime) -> Result | None:
        if self.fixture_id != fixture_id:
            return Result(State.NO_WITNESS, "witness is for another fixture")
        if self.issued_at.tzinfo is None:
            return Result(State.NO_WITNESS, "witness timestamp has no UTC offset")
        age = (now - self.issued_at).total_seconds()
        if age > self.max_age_seconds or age < -MAX_CLOCK_SKEW_SECONDS:
            return Result(State.NO_WITNESS, "witness checkpoint is stale or dated in the future")
        if (epoch < self.epoch or receipts < self.receipt_count or revision < self.min_revision
                or commits < self.commit_count):
            return Result(State.QUARANTINED,
                          f"ledger (epoch {epoch}, receipts {receipts}, commits {commits}, rev {revision}) is behind the witness; "
                          "reconcile explicitly before any authority")
        return None


# ---------------------------------------------------------------- sink

class SinkReplyLost(Exception):
    """The sink may or may not have applied the effect; the reply never arrived."""


class SqliteSink:
    """Idempotent synthetic sink (the fixture on host C). One effect per effect_id, one receipt."""

    def __init__(self, db, drop_next_reply=False):
        self.db, self.drop_next_reply = db, drop_next_reply

    def apply(self, effect_id: str, decision: str) -> str:
        with sqlite3.connect(self.db, timeout=4) as c:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY, effect TEXT NOT NULL, receipt TEXT NOT NULL)")
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT effect,receipt FROM effects WHERE id=?", (effect_id,)).fetchone()
            if row is None:
                row = (decision, uuid.uuid4().hex)
                c.execute("INSERT INTO effects VALUES(?,?,?)", (effect_id, *row))
            if row[0] != decision:
                raise ValueError("effect id already applied with a different decision")
        if self.drop_next_reply:  # committed, then the acknowledgement is lost
            self.drop_next_reply = False
            raise SinkReplyLost(effect_id)
        return row[1]

    def count(self, effect_id: str) -> int:
        with sqlite3.connect(self.db) as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name='effects'").fetchone():
                return 0
            return c.execute("SELECT count(*) FROM effects WHERE id=?", (effect_id,)).fetchone()[0]


# ---------------------------------------------------------------- ledger pipeline

class Ledger:
    def __init__(self, kv, pins: Pins, witness: Witness | None, clock=None):
        self.kv, self.pins, self.witness = kv, pins, witness
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        f = pins.fixture_id
        self.k_policy, self.k_count = f"/{f}/policy", f"/{f}/receipt_count"
        self.k_commits = f"/{f}/commit_count"
        self.item = lambda i: f"/{f}/item/{i}"
        self.effect = lambda i: f"/{f}/item/{i}/effect"
        self.owner = lambda effect_id: f"/{f}/effect_owner/{effect_id}"
        self.receipt = lambda i: f"/{f}/receipt/{i}"

    def _read(self, key):
        """(row, None) or (None, Result): a timeout is NO_QUORUM, a rollback is QUARANTINED, never a denial."""
        try:
            return self.kv.read(key), None
        except KvUnavailable as e:
            return None, Result(State.NO_QUORUM, str(e))
        except RollbackSuspected as e:
            return None, Result(State.QUARANTINED, str(e))

    # authority needs: linearizable reads, a fresh witness, ledger not behind the witness
    def _gate(self):
        pol, bad = self._read(self.k_policy)
        if bad:
            return None, None, bad
        cnt, bad = self._read(self.k_count)
        if bad:
            return None, None, bad
        cmt, bad = self._read(self.k_commits)
        if bad:
            return None, None, bad
        if self.witness is None:
            return pol, cmt, Result(State.NO_WITNESS, "no witness configured")
        if pol.value is None or cnt.value is None or cmt.value is None:
            return pol, cmt, Result(State.REJECTED, "ledger not initialised")
        bad = self.witness.gate(self.pins.fixture_id, pol.value["epoch"], cnt.value["n"],
                                max(pol.header_revision, cnt.header_revision, cmt.header_revision),
                                cmt.value["n"], self.clock())
        return pol, cmt, bad

    def commit(self, env: Envelope, route: str) -> Result:
        """Authorize one synthetic decision. `route` ("nats"/"peer") is recorded, never authority."""
        pol, cmt, bad = self._gate()
        if bad:
            return bad
        item, bad = self._read(self.item(env.id))
        if bad:
            return bad
        if item.value is None:
            return Result(State.REJECTED, "unknown decision id")
        again = self._existing(item.value, env)
        if again:
            return again
        owner, bad = self._read(self.owner(env.effect_id))
        if bad:
            return bad
        if owner.value is not None:
            return Result(State.CONFLICT, "effect id already belongs to another decision")
        if not pol.value["enabled"] or pol.value["epoch"] != env.epoch or item.value["epoch"] != env.epoch:
            return Result(State.STALE, "owner epoch revoked or changed")
        if item.value.get("state") != "pending":
            return Result(State.REJECTED, "decision is not pending")
        if item.value.get("decision_revision") != env.decision_revision:
            return Result(State.STALE, "answer is for another revision of this decision")
        accepted = {"state": "accepted", "answer": env.answer, "epoch": env.epoch, "route": route,
                    "decision_revision": env.decision_revision, "effect_id": env.effect_id,
                    "provenance": env.provenance, "provenance_verified": False}
        try:
            ok = self.kv.txn([Cmp("mod", self.item(env.id), item.mod_revision), Cmp("mod", self.k_policy, pol.mod_revision),
                              Cmp("absent", self.effect(env.id)), Cmp("absent", self.owner(env.effect_id)),
                              Cmp("mod", self.k_commits, cmt.mod_revision)],
                             [(self.item(env.id), accepted),
                              (self.effect(env.id), {"effect_id": env.effect_id, "answer": env.answer}),
                              (self.owner(env.effect_id), {"id": env.id}),
                              (self.k_commits, {"n": cmt.value["n"] + 1})])
        except KvUnavailable as e:
            return Result(State.COMMIT_UNKNOWN, f"outcome not observed; retry the same id and reconcile: {e}")
        except RollbackSuspected as e:
            return Result(State.QUARANTINED, str(e))
        if ok:
            return Result(State.COMMITTED)
        return self.reconcile(env)

    @staticmethod
    def _existing(value, env) -> Result | None:
        if value.get("state") != "accepted":
            return None
        if (value["answer"], value.get("effect_id"), value.get("decision_revision")) == (
                env.answer, env.effect_id, env.decision_revision):
            return Result(State.ALREADY_COMMITTED, "same decision already committed")
        return Result(State.CONFLICT, "id already committed with a different answer, effect or revision; no new effect")

    def reconcile(self, env: Envelope) -> Result:
        """Query the original ID after an unknown reply. Never mint a new ID."""
        item, bad = self._read(self.item(env.id))
        if bad:
            return bad
        if item.value is None:
            return Result(State.REJECTED, "unknown decision id")
        return self._existing(item.value, env) or Result(State.PENDING, "not committed")

    def record_receipt(self, env: Envelope, receipt: str) -> Result:
        for _ in range(3):
            try:
                rec, cnt = self.kv.read(self.receipt(env.id)), self.kv.read(self.k_count)
                if cnt.value is None:
                    return Result(State.REJECTED, "ledger not initialised")
                if rec.value is not None:
                    same = rec.value["receipt"] == receipt
                    return Result(State.RECEIPT_RECORDED if same else State.CONFLICT,
                                  "" if same else "ledger holds a different receipt", rec.value["receipt"])
                ok = self.kv.txn([Cmp("absent", self.receipt(env.id)), Cmp("mod", self.k_count, cnt.mod_revision)],
                                 [(self.receipt(env.id), {"receipt": receipt, "effect_id": env.effect_id}),
                                  (self.k_count, {"n": cnt.value["n"] + 1})])
            except RollbackSuspected as e:
                return Result(State.QUARANTINED, f"sink applied; ledger rolled back: {e}", receipt)
            except KvUnavailable as e:
                return Result(State.RECEIPT_UNRECORDED, f"sink applied; ledger receipt unknown: {e}", receipt)
            if ok:
                return Result(State.RECEIPT_RECORDED, "", receipt)
        return Result(State.RECEIPT_UNRECORDED, "receipt counter contended", receipt)

    def execute(self, env: Envelope, sink, attempts: int = 3) -> Result:
        """Apply a committed decision at the sink once and record its single receipt.

        The effect applied is the one the authority commit stored, never the one in the envelope.
        A decision committed before a later revocation still executes: the commit was the authority."""
        _pol, _cmt, bad = self._gate()
        if bad:
            return bad
        done, bad = self._read(self.receipt(env.id))
        if bad:
            return bad
        if done.value is not None:  # already receipted: never call the sink again
            same = self.reconcile(env)  # answer, effect id and decision revision must match the commit
            if same.state is not State.ALREADY_COMMITTED or done.value.get("effect_id") != env.effect_id:
                return same if same.state is not State.ALREADY_COMMITTED else Result(
                    State.CONFLICT, "envelope differs from the receipted effect; sink not called")
            return Result(State.RECEIPT_RECORDED, "receipt already recorded", done.value["receipt"])
        seen = self.reconcile(env)
        if seen.state in (State.NO_QUORUM, State.QUARANTINED, State.CONFLICT):
            return seen  # unknown or conflicting is never reported as "not committed"
        if seen.state is not State.ALREADY_COMMITTED:
            return Result(State.NOT_COMMITTED, "no authority commit for this id; sink not called")
        stored, bad = self._read(self.effect(env.id))
        if bad:
            return bad
        if stored.value != {"effect_id": env.effect_id, "answer": env.answer}:
            return Result(State.CONFLICT, "envelope differs from the committed effect; sink not called")
        calls, lost = 0, False
        for _ in range(attempts):
            calls += 1
            try:
                receipt = sink.apply(stored.value["effect_id"], stored.value["answer"])
            except SinkReplyLost:
                lost = True  # may have applied; same effect_id makes the retry safe
                continue
            except ValueError as e:
                return Result(State.CONFLICT, f"sink refused: {e}", sink_calls=calls)
            out = self.record_receipt(env, receipt)
            out.sink_calls = calls
            return out
        return Result(State.SINK_REPLY_LOST if lost else State.REJECTED, "no sink reply", sink_calls=calls)


# ---------------------------------------------------------------- peer enrolment

def check_peer_ready(ready: dict, pin: dict | None) -> None:
    """A peer process's `ready` message must carry exactly the pinned identity."""
    if pin is None:
        raise ValueError("peer identity not enrolled")
    if ready.get("peerKey") != pin["peer_key"] or ready.get("feedKey") != pin["feed_key"]:
        raise ValueError("peer identity differs from the pinned enrolment")


def pair_pairs(readies: dict, pins: dict) -> list[tuple[str, str]]:
    """Which (peer, other) pair calls are allowed: only between two pinned, matching peers."""
    for role in ("A", "B"):
        check_peer_ready(readies[role], pins.get(role))
    return [("A", "B"), ("B", "A")]
