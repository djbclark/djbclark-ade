"""Item-24 signed agent-message and operator-approval core (Phase 0).

Implements docs/signed-agent-message.md:
- RFC 8785 JCS restricted to the I-JSON (RFC 7493) integer-only profile
- Domain-separated Ed25519 signing/verification via Node 22+ lib/ade-sign/cli.js
- Split key registry: static TOML (~/.config/djbclark-ade/sign-keys.toml) +
  dynamic SQLite session registry (~/.local/state/djbclark-ade/sign-keys/session-keys.sqlite)
- Shared host-local SQLite WAL replay + spent-approval store
- Payload-free verification audit log (~/.local/state/djbclark-ade/sign-audit/verify.jsonl)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SIGN_CLI_JS = REPO_ROOT / "lib" / "ade-sign" / "cli.js"

MSG_TYPE = "ade-agent-message"
APPROVAL_TYPE = "ade-operator-approval"
CONTRACT_VERSION = 1
ALLOWED_ALGS = ("ed25519",)
ALLOWED_PROVENANCE = ("mac-local", "cloud", "operator", "relay")
ALLOWED_OWNER_TYPES = ("agent", "operator")
ALLOWED_KINDS = ("live", "report")

MAX_SAFE_INT = (1 << 53) - 1
MAX_DEPTH = 64
DEFAULT_SKEW_SEC = 60
MIN_REPLAY_RETENTION_SEC = 90000  # 25 hours
NODE_TIMEOUT_SEC = 30

KEY_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
ISO_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
ID_STR_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,200}$")
ACTION_TYPE_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")

# (default_ttl_sec, max_ttl_sec) per (provenance, kind)
TTL_LIMITS: dict[tuple[str, str], tuple[int, int]] = {
    ("operator", "live"): (300, 900),
    ("operator", "report"): (300, 900),
    ("cloud", "live"): (600, 3600),
    ("cloud", "report"): (43200, 86400),
    ("mac-local", "live"): (600, 86400),
    ("mac-local", "report"): (600, 86400),
    ("relay", "live"): (600, 3600),
    ("relay", "report"): (600, 3600),
}

APPROVAL_DEFAULT_TTL_SEC = 300
APPROVAL_MAX_TTL_SEC = 900

MSG_ALLOWED_KEYS = frozenset(
    {
        "type",
        "v",
        "alg",
        "from",
        "provenance",
        "kind",
        "to",
        "iat",
        "exp",
        "nonce",
        "payload_hash",
        "payload",
        "sig",
    }
)
MSG_REQUIRED_KEYS = frozenset(
    {
        "type",
        "v",
        "alg",
        "from",
        "provenance",
        "to",
        "iat",
        "exp",
        "nonce",
        "payload_hash",
        "payload",
        "sig",
    }
)
APPROVAL_KEYS = frozenset(
    {
        "type",
        "v",
        "alg",
        "key_id",
        "action_type",
        "action_digest",
        "iat",
        "exp",
        "nonce",
        "sig",
    }
)


class SignError(Exception):
    def __init__(self, failure_class: str, message: str) -> None:
        super().__init__(message)
        self.failure_class = failure_class
        self.message = message


@dataclass(frozen=True)
class KeyRecord:
    key_id: str
    public_key: str
    owner_type: str
    owner_id: str
    provenance: str
    created: str
    expires: str
    revoked: bool
    source: str  # "static" | "session"


# ---------------------------------------------------------------------------
# Paths & secure file helpers
# ---------------------------------------------------------------------------


def default_static_keys_path() -> Path:
    env = os.environ.get("ADE_SIGN_KEYS_TOML", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".config" / "djbclark-ade" / "sign-keys.toml"


def default_session_keys_db() -> Path:
    env = os.environ.get("ADE_SIGN_SESSION_KEYS_DB", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "djbclark-ade" / "sign-keys" / "session-keys.sqlite"


def default_replay_db() -> Path:
    env = os.environ.get("ADE_SIGN_REPLAY_DB", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "djbclark-ade" / "sign-replay" / "replay.sqlite"


def default_audit_log() -> Path:
    env = os.environ.get("ADE_SIGN_AUDIT_LOG", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "djbclark-ade" / "sign-audit" / "verify.jsonl"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _read_regular_nofollow(path: Path, *, require_private_mode: bool = False) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise SignError("key", f"cannot open {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SignError("key", f"not a regular file: {path}")
        if require_private_mode and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            raise SignError("key", f"private key file {path} must not be group/world readable")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _atomic_write_private(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _append_audit(
    audit_path: Path,
    *,
    op: str,
    ok: bool,
    failure_class: str | None,
    key_id: str | None,
    provenance: str | None,
    nonce: str | None,
    receiver_scope: str | None = None,
) -> None:
    """Write strictly payload-free metadata to the verification audit log."""
    try:
        _ensure_private_dir(audit_path.parent)
        row = {
            "ts": format_utc(int(dt.datetime.now(dt.timezone.utc).timestamp())),
            "op": op,
            "ok": ok,
            "failure_class": failure_class,
            "key_id": _safe_meta(key_id, 128),
            "provenance": provenance if provenance in ALLOWED_PROVENANCE else None,
            "nonce": _safe_meta(nonce, 128),
            "receiver_scope": _safe_meta(receiver_scope, 128),
        }
        line = (json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(audit_path), flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        # Audit write errors are surfaced separately if needed, never leaking payload.
        pass


def _safe_meta(val: Any, max_len: int) -> str | None:
    if not isinstance(val, str):
        return None
    if len(val) > max_len:
        return None
    if not KEY_ID_RE.match(val):
        return None
    return val


# ---------------------------------------------------------------------------
# Strict RFC 8785 integer-only JCS (Python parity with lib/ade-sign/index.js)
# ---------------------------------------------------------------------------


def _check_no_lone_surrogates(s: str) -> None:
    try:
        s.encode("utf-8", "strict")
    except UnicodeEncodeError as exc:
        raise SignError("version", "lone UTF-16 surrogate rejected") from exc


def _check_depth(val: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise SignError("version", f"nesting depth exceeds {MAX_DEPTH}")
    if isinstance(val, dict):
        for k, v in val.items():
            _check_no_lone_surrogates(k)
            _check_depth(v, depth + 1)
    elif isinstance(val, list):
        for item in val:
            _check_depth(item, depth + 1)
    elif isinstance(val, str):
        _check_no_lone_surrogates(val)


def parse_strict_json(raw: str) -> Any:
    if not isinstance(raw, str):
        raise SignError("version", "input must be a string")

    def reject_float(tok: str) -> Any:
        raise SignError("version", f"non-integer number rejected by JCS profile: {tok}")

    def parse_safe_int(tok: str) -> int:
        if tok == "-0":
            raise SignError("version", "negative zero rejected")
        val = int(tok)
        if val < -MAX_SAFE_INT or val > MAX_SAFE_INT:
            raise SignError("version", "integer outside IEEE-754 safe integer range")
        return val

    def reject_constant(tok: str) -> Any:
        raise SignError("version", f"non-JSON constant rejected: {tok}")

    def no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise SignError("version", f"duplicate object key: {k}")
            out[k] = v
        return out

    try:
        val = json.loads(
            raw,
            parse_float=reject_float,
            parse_int=parse_safe_int,
            parse_constant=reject_constant,
            object_pairs_hook=no_dup_pairs,
        )
    except SignError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise SignError("version", f"invalid JSON: {exc}") from exc

    _check_depth(val)
    return val


def canonicalize_jcs(value: Any, depth: int = 0) -> str:
    if depth > MAX_DEPTH:
        raise SignError("version", f"nesting depth exceeds {MAX_DEPTH}")
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        if value < -MAX_SAFE_INT or value > MAX_SAFE_INT:
            raise SignError("version", "integer outside IEEE-754 safe integer range")
        return str(value)
    if isinstance(value, float):
        raise SignError("version", "floating-point number rejected by JCS profile")
    if isinstance(value, str):
        _check_no_lone_surrogates(value)
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(canonicalize_jcs(item, depth + 1) for item in value) + "]"
    if isinstance(value, dict):
        items: list[str] = []
        for k in sorted(value.keys(), key=lambda s: s.encode("utf-16-be")):
            if not isinstance(k, str):
                raise SignError("version", "object key must be a string")
            _check_no_lone_surrogates(k)
            items.append(
                f"{json.dumps(k, ensure_ascii=False)}:{canonicalize_jcs(value[k], depth + 1)}"
            )
        return "{" + ",".join(items) + "}"
    raise SignError("version", f"unsupported JSON type: {type(value).__name__}")


def sha256_digest(canonical: str) -> str:
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


def parse_utc(ts: Any) -> int:
    if not isinstance(ts, str) or not ISO_UTC_RE.match(ts):
        raise SignError("expiry", "timestamp must be UTC ISO-8601 YYYY-MM-DDTHH:MM:SSZ")
    try:
        parsed = dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise SignError("expiry", f"invalid timestamp: {exc}") from exc
    return int(parsed.timestamp())


def format_utc(epoch: int) -> str:
    return dt.datetime.fromtimestamp(int(epoch), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Node Ed25519 bridge
# ---------------------------------------------------------------------------


def _run_node_core(
    op: str,
    stdin_text: str = "",
    *,
    private_key_pem: str | None = None,
) -> dict[str, Any]:
    if not SIGN_CLI_JS.is_file():
        raise SignError("key", f"signing core missing: {SIGN_CLI_JS}")
    env = {
        "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", ""),
    }
    if private_key_pem is not None:
        env["ADE_SIGN_PRIVATE_KEY_PEM"] = private_key_pem
    try:
        proc = subprocess.run(
            ["node", str(SIGN_CLI_JS), op],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=NODE_TIMEOUT_SEC,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SignError("signature", f"node signing core failed: {exc}") from exc
    out = proc.stdout.strip()
    if not out:
        raise SignError("signature", f"node signing core returned empty output (rc={proc.returncode})")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise SignError("signature", f"node signing core returned non-JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SignError("signature", "node signing core returned malformed payload")
    if proc.returncode != 0 or not data.get("ok"):
        code = str(data.get("error_code") or "signature")
        err = str(data.get("error") or f"rc={proc.returncode}")
        raise SignError(code, err)
    return data


def generate_keypair() -> dict[str, str]:
    res = _run_node_core("keygen")
    return {
        "public_key_pem": str(res["public_key_pem"]),
        "private_key_pem": str(res["private_key_pem"]),
        "public_key_b64": str(res["public_key_b64"]),
    }


def _validate_public_key(pub_text: str) -> str:
    trimmed = pub_text.strip()
    if not trimmed:
        raise SignError("key", "public key is empty")
    if "PRIVATE KEY" in trimmed:
        raise SignError("key", "private key material refused in public key registry")
    # Probe Node crypto key loader via a dummy verify call with an empty sig
    dummy = json.dumps(
        {
            "type": MSG_TYPE,
            "v": 1,
            "alg": "ed25519",
            "sig": "A" * 86 + "==",
        },
        separators=(",", ":"),
    )
    req = json.dumps({"raw_object": dummy, "public_key": trimmed})
    _run_node_core("verify", req)
    return trimmed


# ---------------------------------------------------------------------------
# Split Key Registry (Static TOML + Dynamic SQLite)
# ---------------------------------------------------------------------------


def _validate_key_fields(
    *,
    key_id: str,
    owner_type: str,
    owner_id: str,
    provenance: str,
    created: str,
    expires: str,
    revoked: bool,
    source: str,
) -> None:
    if not KEY_ID_RE.match(key_id):
        raise SignError("key", f"invalid key_id: {key_id!r}")
    if owner_type not in ALLOWED_OWNER_TYPES:
        raise SignError("key", f"invalid owner_type: {owner_type!r}")
    if not ID_STR_RE.match(owner_id):
        raise SignError("key", f"invalid owner_id: {owner_id!r}")
    if provenance not in ALLOWED_PROVENANCE:
        raise SignError("key", f"invalid provenance: {provenance!r}")
    if source == "session" and (provenance == "operator" or owner_type == "operator"):
        raise SignError("key", "operator keys are forbidden in dynamic session-keys registry")
    if provenance == "operator" and owner_type != "operator":
        raise SignError("key", "operator provenance requires owner_type='operator'")
    if owner_type == "operator" and provenance != "operator":
        raise SignError("key", "owner_type='operator' requires provenance='operator'")
    c_ts = parse_utc(created)
    e_ts = parse_utc(expires)
    if e_ts <= c_ts:
        raise SignError("key", "key expires must be after created")
    if not isinstance(revoked, bool):
        raise SignError("key", "revoked must be boolean")


def load_static_registry(path: Path) -> dict[str, KeyRecord]:
    if not path.exists():
        return {}
    raw = _read_regular_nofollow(path)
    try:
        doc = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise SignError("key", f"malformed static key registry {path}: {exc}") from exc
    keys_table = doc.get("keys", {})
    if not isinstance(keys_table, dict):
        raise SignError("key", "static key registry [keys] must be a table")
    out: dict[str, KeyRecord] = {}
    for key_id, entry in keys_table.items():
        if not isinstance(entry, dict):
            raise SignError("key", f"malformed entry for {key_id}")
        rec = KeyRecord(
            key_id=str(key_id),
            public_key=str(entry.get("public_key", "")).strip(),
            owner_type=str(entry.get("owner_type", "")),
            owner_id=str(entry.get("owner_id", "")),
            provenance=str(entry.get("provenance", "")),
            created=str(entry.get("created", "")),
            expires=str(entry.get("expires", "")),
            revoked=bool(entry.get("revoked", False))
            if isinstance(entry.get("revoked", False), bool)
            else "invalid",  # type: ignore[arg-type]
            source="static",
        )
        if not rec.public_key or "PRIVATE KEY" in rec.public_key:
            raise SignError("key", f"invalid public_key for {key_id}")
        _validate_key_fields(
            key_id=rec.key_id,
            owner_type=rec.owner_type,
            owner_id=rec.owner_id,
            provenance=rec.provenance,
            created=rec.created,
            expires=rec.expires,
            revoked=rec.revoked,
            source="static",
        )
        out[rec.key_id] = rec
    return out


def _toml_quote(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def save_static_registry(path: Path, records: dict[str, KeyRecord]) -> None:
    lines = ["# ADE item-24 static public-key registry (no private keys)\n"]
    for key_id in sorted(records.keys()):
        r = records[key_id]
        lines.append(f"\n[keys.{_toml_quote(r.key_id)}]\n")
        lines.append(f"owner_type = {_toml_quote(r.owner_type)}\n")
        lines.append(f"owner_id = {_toml_quote(r.owner_id)}\n")
        lines.append(f"provenance = {_toml_quote(r.provenance)}\n")
        lines.append(f"public_key = {_toml_quote(r.public_key)}\n")
        lines.append(f"created = {_toml_quote(r.created)}\n")
        lines.append(f"expires = {_toml_quote(r.expires)}\n")
        lines.append(f"revoked = {'true' if r.revoked else 'false'}\n")
    _atomic_write_private(path, "".join(lines))


def _open_session_keys_db(db_path: Path) -> sqlite3.Connection:
    _ensure_private_dir(db_path.parent)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_keys (
            key_id TEXT PRIMARY KEY,
            public_key TEXT NOT NULL,
            owner_type TEXT NOT NULL CHECK (owner_type = 'agent'),
            owner_id TEXT NOT NULL,
            provenance TEXT NOT NULL CHECK (provenance IN ('cloud', 'mac-local', 'relay')),
            created TEXT NOT NULL,
            expires TEXT NOT NULL,
            revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1))
        )
        """
    )
    return conn


def load_session_registry(db_path: Path) -> dict[str, KeyRecord]:
    if not db_path.exists():
        return {}
    try:
        conn = _open_session_keys_db(db_path)
        try:
            rows = conn.execute(
                "SELECT key_id, public_key, owner_type, owner_id, provenance, created, expires, revoked "
                "FROM session_keys"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise SignError("key", f"session key store unreadable: {exc}") from exc

    out: dict[str, KeyRecord] = {}
    for row in rows:
        rec = KeyRecord(
            key_id=str(row[0]),
            public_key=str(row[1]).strip(),
            owner_type=str(row[2]),
            owner_id=str(row[3]),
            provenance=str(row[4]),
            created=str(row[5]),
            expires=str(row[6]),
            revoked=bool(row[7]),
            source="session",
        )
        if not rec.public_key or "PRIVATE KEY" in rec.public_key:
            raise SignError("key", f"invalid session public_key for {rec.key_id}")
        _validate_key_fields(
            key_id=rec.key_id,
            owner_type=rec.owner_type,
            owner_id=rec.owner_id,
            provenance=rec.provenance,
            created=rec.created,
            expires=rec.expires,
            revoked=rec.revoked,
            source="session",
        )
        out[rec.key_id] = rec
    return out


def add_key(
    *,
    key_id: str,
    owner_type: str,
    owner_id: str,
    provenance: str,
    public_key: str,
    expires: str,
    store: str = "static",
    static_path: Path | None = None,
    session_db: Path | None = None,
    now_epoch: int | None = None,
) -> KeyRecord:
    if store not in ("static", "session"):
        raise SignError("key", f"invalid store: {store}")
    pub_clean = _validate_public_key(public_key)
    now = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now_epoch is None else int(now_epoch)
    created = format_utc(now)
    _validate_key_fields(
        key_id=key_id,
        owner_type=owner_type,
        owner_id=owner_id,
        provenance=provenance,
        created=created,
        expires=expires,
        revoked=False,
        source=store,
    )
    sp = static_path or default_static_keys_path()
    sdb = session_db or default_session_keys_db()

    static_map = load_static_registry(sp)
    session_map = load_session_registry(sdb)
    if key_id in static_map or key_id in session_map:
        raise SignError("key", f"key_id already registered: {key_id}")

    rec = KeyRecord(
        key_id=key_id,
        public_key=pub_clean,
        owner_type=owner_type,
        owner_id=owner_id,
        provenance=provenance,
        created=created,
        expires=expires,
        revoked=False,
        source=store,
    )
    if store == "static":
        static_map[key_id] = rec
        save_static_registry(sp, static_map)
    else:
        try:
            conn = _open_session_keys_db(sdb)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO session_keys "
                    "(key_id, public_key, owner_type, owner_id, provenance, created, expires, revoked) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                    (
                        rec.key_id,
                        rec.public_key,
                        rec.owner_type,
                        rec.owner_id,
                        rec.provenance,
                        rec.created,
                        rec.expires,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise SignError("key", f"failed to insert session key: {exc}") from exc
    return rec


def revoke_key(
    key_id: str,
    *,
    static_path: Path | None = None,
    session_db: Path | None = None,
) -> KeyRecord:
    sp = static_path or default_static_keys_path()
    sdb = session_db or default_session_keys_db()
    static_map = load_static_registry(sp)
    session_map = load_session_registry(sdb)
    if key_id in static_map and key_id in session_map:
        raise SignError("key", f"conflicting key_id in both static and session stores: {key_id}")
    if key_id in static_map:
        old = static_map[key_id]
        updated = KeyRecord(
            key_id=old.key_id,
            public_key=old.public_key,
            owner_type=old.owner_type,
            owner_id=old.owner_id,
            provenance=old.provenance,
            created=old.created,
            expires=old.expires,
            revoked=True,
            source="static",
        )
        static_map[key_id] = updated
        save_static_registry(sp, static_map)
        return updated
    if key_id in session_map:
        old = session_map[key_id]
        try:
            conn = _open_session_keys_db(sdb)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE session_keys SET revoked = 1 WHERE key_id = ?", (key_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise SignError("key", f"failed to revoke session key: {exc}") from exc
        return KeyRecord(
            key_id=old.key_id,
            public_key=old.public_key,
            owner_type=old.owner_type,
            owner_id=old.owner_id,
            provenance=old.provenance,
            created=old.created,
            expires=old.expires,
            revoked=True,
            source="session",
        )
    raise SignError("key", f"unknown key_id: {key_id}")


def lookup_key(
    key_id: str,
    *,
    static_path: Path | None = None,
    session_db: Path | None = None,
    static_only: bool = False,
) -> KeyRecord:
    sp = static_path or default_static_keys_path()
    sdb = session_db or default_session_keys_db()
    static_map = load_static_registry(sp)
    if static_only:
        rec = static_map.get(key_id)
        if rec is None:
            raise SignError("key", f"unknown static key_id: {key_id}")
        return rec
    session_map = load_session_registry(sdb)
    in_static = key_id in static_map
    in_session = key_id in session_map
    if in_static and in_session:
        raise SignError("key", f"ambiguous key_id in both static and session stores: {key_id}")
    if in_static:
        return static_map[key_id]
    if in_session:
        return session_map[key_id]
    raise SignError("key", f"unknown key_id: {key_id}")


def list_keys(
    *,
    static_path: Path | None = None,
    session_db: Path | None = None,
) -> list[dict[str, Any]]:
    sp = static_path or default_static_keys_path()
    sdb = session_db or default_session_keys_db()
    static_map = load_static_registry(sp)
    session_map = load_session_registry(sdb)
    overlap = set(static_map.keys()) & set(session_map.keys())
    if overlap:
        raise SignError("key", f"conflicting key_ids across stores: {sorted(overlap)}")
    merged = list(static_map.values()) + list(session_map.values())
    merged.sort(key=lambda r: (r.source, r.key_id))
    return [
        {
            "key_id": r.key_id,
            "owner_type": r.owner_type,
            "owner_id": r.owner_id,
            "provenance": r.provenance,
            "created": r.created,
            "expires": r.expires,
            "revoked": r.revoked,
            "source": r.source,
        }
        for r in merged
    ]


# ---------------------------------------------------------------------------
# Durable SQLite Replay & Spent-Approval Store
# ---------------------------------------------------------------------------


class ReplayStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        try:
            _ensure_private_dir(self.db_path.parent)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_nonces (
                    receiver_scope TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    exp_unix INTEGER NOT NULL,
                    recorded_at INTEGER NOT NULL,
                    PRIMARY KEY (receiver_scope, key_id, nonce)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS spent_approvals (
                    key_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    action_digest TEXT NOT NULL,
                    exp_unix INTEGER NOT NULL,
                    spent_at INTEGER NOT NULL,
                    PRIMARY KEY (key_id, nonce)
                )
                """
            )
            return conn
        except sqlite3.Error as exc:
            raise SignError("replay", f"replay store unavailable: {exc}") from exc

    def has_nonce(self, receiver_scope: str, key_id: str, nonce: str) -> bool:
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT 1 FROM seen_nonces WHERE receiver_scope = ? AND key_id = ? AND nonce = ?",
                    (receiver_scope, key_id, nonce),
                ).fetchone()
                return row is not None
            finally:
                conn.close()
        except SignError:
            raise
        except sqlite3.Error as exc:
            raise SignError("replay", f"replay lookup failed: {exc}") from exc

    def record_nonce(
        self,
        receiver_scope: str,
        key_id: str,
        nonce: str,
        exp_unix: int,
        now_epoch: int,
        skew_sec: int = DEFAULT_SKEW_SEC,
    ) -> None:
        try:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO seen_nonces (receiver_scope, key_id, nonce, exp_unix, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (receiver_scope, key_id, nonce, int(exp_unix), int(now_epoch)),
                )
                # Retention >= max(exp + skew, recorded_at + 25h)
                conn.execute(
                    "DELETE FROM seen_nonces WHERE exp_unix < ? AND recorded_at < ?",
                    (int(now_epoch) - int(skew_sec), int(now_epoch) - MIN_REPLAY_RETENTION_SEC),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                raise SignError("replay", "duplicate (key_id, nonce) replay detected") from exc
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        except SignError:
            raise
        except sqlite3.Error as exc:
            raise SignError("replay", f"replay persist failed: {exc}") from exc

    def has_spent_approval(self, key_id: str, nonce: str) -> bool:
        try:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT 1 FROM spent_approvals WHERE key_id = ? AND nonce = ?",
                    (key_id, nonce),
                ).fetchone()
                return row is not None
            finally:
                conn.close()
        except SignError:
            raise
        except sqlite3.Error as exc:
            raise SignError("replay", f"spent-approval lookup failed: {exc}") from exc

    def spend_approval(
        self,
        key_id: str,
        nonce: str,
        action_digest: str,
        exp_unix: int,
        now_epoch: int,
    ) -> None:
        try:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO spent_approvals (key_id, nonce, action_digest, exp_unix, spent_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key_id, nonce, action_digest, int(exp_unix), int(now_epoch)),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                raise SignError("replay", "operator approval already spent") from exc
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        except SignError:
            raise
        except sqlite3.Error as exc:
            raise SignError("replay", f"spent-approval persist failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Sign & Verify Agent Message
# ---------------------------------------------------------------------------


def _load_private_key(
    *,
    private_key_env: str | None = None,
    private_key_file: Path | None = None,
) -> str:
    if private_key_file is not None:
        pem = _read_regular_nofollow(private_key_file, require_private_mode=True).strip()
        if not pem:
            raise SignError("key", f"empty private key file: {private_key_file}")
        return pem
    env_name = private_key_env or "ADE_SIGN_PRIVATE_KEY_PEM"
    pem = os.environ.get(env_name, "").strip()
    if not pem:
        raise SignError("key", f"private key not available in environment variable {env_name}")
    return pem


def sign_message(
    raw_fields_json: str,
    *,
    key_id: str,
    exp_seconds: int | None = None,
    kind: str | None = None,
    private_key_env: str | None = None,
    private_key_file: Path | None = None,
    static_path: Path | None = None,
    session_db: Path | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    now = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now_epoch is None else int(now_epoch)
    rec = lookup_key(key_id, static_path=static_path, session_db=session_db)
    if rec.revoked:
        raise SignError("key", f"cannot sign with revoked key_id: {key_id}")
    if parse_utc(rec.expires) <= now:
        raise SignError("key", f"cannot sign with expired key_id: {key_id}")

    fields = parse_strict_json(raw_fields_json)
    if not isinstance(fields, dict):
        raise SignError("version", "input JSON must be an object")
    to_obj = fields.get("to")
    if not isinstance(to_obj, dict) or not isinstance(to_obj.get("id"), str) or not ID_STR_RE.match(to_obj["id"]):
        raise SignError("version", "to.id must be a non-empty string")
    if set(to_obj.keys()) - {"id", "inbox"}:
        raise SignError("version", "unexpected field in to")
    if "inbox" in to_obj and (not isinstance(to_obj["inbox"], str) or not ID_STR_RE.match(to_obj["inbox"])):
        raise SignError("version", "to.inbox must be a non-empty string")

    if "payload" not in fields:
        raise SignError("version", "payload is required")
    payload = fields["payload"]
    if not isinstance(payload, (dict, str)):
        raise SignError("version", "payload must be an object or string")

    msg_kind = kind or fields.get("kind") or "live"
    if msg_kind not in ALLOWED_KINDS:
        raise SignError("version", f"invalid message kind: {msg_kind!r}")

    default_ttl, max_ttl = TTL_LIMITS[(rec.provenance, msg_kind)]
    ttl = default_ttl if exp_seconds is None else int(exp_seconds)
    if ttl <= 0 or ttl > max_ttl:
        raise SignError("expiry", f"exp seconds {ttl} outside (0, {max_ttl}] for {rec.provenance}/{msg_kind}")

    nonce = fields.get("nonce") or f"msg-{uuid.uuid4().hex}"
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise SignError("version", "invalid nonce")

    payload_canon = canonicalize_jcs(payload)
    unsigned: dict[str, Any] = {
        "type": MSG_TYPE,
        "v": CONTRACT_VERSION,
        "alg": "ed25519",
        "from": {
            "type": rec.owner_type,
            "id": rec.owner_id,
            "key_id": rec.key_id,
        },
        "provenance": rec.provenance,
        "kind": msg_kind,
        "to": to_obj,
        "iat": format_utc(now),
        "exp": format_utc(now + ttl),
        "nonce": nonce,
        "payload_hash": sha256_digest(payload_canon),
        "payload": payload,
    }
    priv_pem = _load_private_key(private_key_env=private_key_env, private_key_file=private_key_file)
    req = json.dumps({"raw_object": canonicalize_jcs(unsigned)})
    res = _run_node_core("sign", req, private_key_pem=priv_pem)
    signed = res["signed"]
    if not isinstance(signed, dict):
        raise SignError("signature", "signing core returned invalid envelope")
    return signed


def verify_message(
    raw_envelope_json: str,
    *,
    receiver_scope: str = "default",
    static_path: Path | None = None,
    session_db: Path | None = None,
    replay_db: Path | None = None,
    audit_log: Path | None = None,
    now_epoch: int | None = None,
    skew_sec: int = DEFAULT_SKEW_SEC,
    include_payload: bool = True,
) -> tuple[bool, dict[str, Any]]:
    now = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now_epoch is None else int(now_epoch)
    audit_path = audit_log or default_audit_log()
    key_id_meta: str | None = None
    prov_meta: str | None = None
    nonce_meta: str | None = None

    def fail(fclass: str, reason: str) -> tuple[bool, dict[str, Any]]:
        _append_audit(
            audit_path,
            op="verify-message",
            ok=False,
            failure_class=fclass,
            key_id=key_id_meta,
            provenance=prov_meta,
            nonce=nonce_meta,
            receiver_scope=receiver_scope,
        )
        return (
            False,
            {
                "ok": False,
                "failure_class": fclass,
                "reason": reason,
                "key_id": _safe_meta(key_id_meta, 128),
                "provenance": prov_meta if prov_meta in ALLOWED_PROVENANCE else None,
                "nonce": _safe_meta(nonce_meta, 128),
            },
        )

    # Step 1: Envelope parses; type & major version supported
    try:
        obj = parse_strict_json(raw_envelope_json)
    except SignError as exc:
        return fail("version", exc.message)
    if not isinstance(obj, dict):
        return fail("version", "envelope must be a JSON object")

    from_raw = obj.get("from")
    if isinstance(from_raw, dict) and isinstance(from_raw.get("key_id"), str):
        key_id_meta = from_raw["key_id"]
    if isinstance(obj.get("provenance"), str):
        prov_meta = obj["provenance"]
    if isinstance(obj.get("nonce"), str):
        nonce_meta = obj["nonce"]

    if obj.get("type") != MSG_TYPE:
        return fail("version", f"unsupported message type: {obj.get('type')!r}")
    if type(obj.get("v")) is not int or obj["v"] != CONTRACT_VERSION:
        return fail("version", f"unsupported contract version: {obj.get('v')!r}")
    missing = MSG_REQUIRED_KEYS - set(obj.keys())
    if missing:
        return fail("version", f"missing required fields: {sorted(missing)}")
    extra = set(obj.keys()) - MSG_ALLOWED_KEYS
    if extra:
        return fail("version", f"unexpected fields: {sorted(extra)}")

    # Validate structural shapes before touching crypto
    if not isinstance(from_raw, dict) or set(from_raw.keys()) != {"type", "id", "key_id"}:
        return fail("version", "from must contain exactly type, id, key_id")
    if from_raw["type"] not in ALLOWED_OWNER_TYPES:
        return fail("version", "invalid from.type")
    if not isinstance(from_raw["id"], str) or not ID_STR_RE.match(from_raw["id"]):
        return fail("version", "invalid from.id")
    if not isinstance(from_raw["key_id"], str) or not KEY_ID_RE.match(from_raw["key_id"]):
        return fail("version", "invalid from.key_id")

    to_obj = obj.get("to")
    if not isinstance(to_obj, dict) or not isinstance(to_obj.get("id"), str) or not ID_STR_RE.match(to_obj["id"]):
        return fail("version", "invalid to.id")
    if set(to_obj.keys()) - {"id", "inbox"}:
        return fail("version", "unexpected field in to")
    if "inbox" in to_obj and (not isinstance(to_obj["inbox"], str) or not ID_STR_RE.match(to_obj["inbox"])):
        return fail("version", "invalid to.inbox")

    nonce = obj.get("nonce")
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        return fail("version", "invalid nonce")
    msg_kind = obj.get("kind", "live")
    if msg_kind not in ALLOWED_KINDS:
        return fail("version", f"invalid kind: {msg_kind!r}")
    payload_hash = obj.get("payload_hash")
    if not isinstance(payload_hash, str) or not DIGEST_RE.match(payload_hash):
        return fail("version", "invalid payload_hash format")
    payload = obj.get("payload")
    if not isinstance(payload, (dict, str)):
        return fail("version", "payload must be an object or string")
    if not isinstance(obj.get("sig"), str) or not obj["sig"].strip():
        return fail("version", "sig must be a non-empty string")

    # Step 2: Algorithm allow-list
    if obj.get("alg") not in ALLOWED_ALGS:
        return fail("alg", f"disallowed algorithm: {obj.get('alg')!r}")

    # Step 3: Key exists, unexpired, unrevoked
    try:
        rec = lookup_key(from_raw["key_id"], static_path=static_path, session_db=session_db)
    except SignError as exc:
        return fail("key", exc.message)
    if rec.revoked:
        return fail("key", f"key revoked: {rec.key_id}")
    try:
        key_exp = parse_utc(rec.expires)
    except SignError as exc:
        return fail("key", exc.message)
    if key_exp <= now:
        return fail("key", f"key expired: {rec.key_id}")

    # Step 3b (FM-5 fix): Provenance & sender identity must match registry record
    if obj.get("provenance") != rec.provenance:
        return fail("provenance", "envelope provenance does not match registered key provenance")
    if from_raw["type"] != rec.owner_type or from_raw["id"] != rec.owner_id:
        return fail("provenance", "envelope sender identity does not match registered key owner")

    # Step 4: Expiry & validity window checks
    try:
        iat_unix = parse_utc(obj.get("iat"))
        exp_unix = parse_utc(obj.get("exp"))
    except SignError as exc:
        return fail("expiry", exc.message)
    if exp_unix <= iat_unix:
        return fail("expiry", "exp must be strictly after iat")
    _, max_window = TTL_LIMITS[(rec.provenance, msg_kind)]
    if (exp_unix - iat_unix) > max_window:
        return fail("expiry", f"validity window {exp_unix - iat_unix}s exceeds {max_window}s max")
    if iat_unix > now + skew_sec:
        return fail("expiry", "iat is in the future beyond clock skew")
    if exp_unix <= now - skew_sec:
        return fail("expiry", "envelope is expired")

    # Step 5: Replay pre-check (before payload hashing/decoding)
    store = ReplayStore(replay_db or default_replay_db())
    try:
        if store.has_nonce(receiver_scope, rec.key_id, nonce):
            return fail("replay", "nonce already seen")
    except SignError as exc:
        return fail("replay", exc.message)

    # Step 6: Payload hash verification
    try:
        computed_hash = sha256_digest(canonicalize_jcs(payload))
    except SignError as exc:
        return fail("hash", exc.message)
    if not hmac.compare_digest(computed_hash, payload_hash):
        return fail("hash", "payload_hash mismatch")

    # Step 7: Ed25519 signature verification (domain-separated)
    try:
        req = json.dumps({"raw_object": canonicalize_jcs(obj), "public_key": rec.public_key})
        res = _run_node_core("verify", req)
        verified = bool(res.get("verified"))
    except SignError as exc:
        return fail("signature", exc.message)
    if not verified:
        return fail("signature", "Ed25519 signature verification failed")

    # Step 8: Durable replay commit (atomic BEGIN IMMEDIATE; closes race & nonce-poisoning)
    try:
        store.record_nonce(receiver_scope, rec.key_id, nonce, exp_unix, now, skew_sec=skew_sec)
    except SignError as exc:
        return fail("replay", exc.message)

    _append_audit(
        audit_path,
        op="verify-message",
        ok=True,
        failure_class=None,
        key_id=rec.key_id,
        provenance=rec.provenance,
        nonce=nonce,
        receiver_scope=receiver_scope,
    )
    out: dict[str, Any] = {
        "ok": True,
        "type": MSG_TYPE,
        "v": CONTRACT_VERSION,
        "from": from_raw,
        "provenance": rec.provenance,
        "kind": msg_kind,
        "to": to_obj,
        "iat": obj["iat"],
        "exp": obj["exp"],
        "nonce": nonce,
        "payload_hash": payload_hash,
        "operator_approval": False,
    }
    if include_payload:
        out["payload"] = payload
    return True, out


# ---------------------------------------------------------------------------
# Sign & Check Operator Approval Assertion
# ---------------------------------------------------------------------------


def sign_approval(
    raw_action_json: str,
    *,
    key_id: str,
    action_type: str | None = None,
    exp_seconds: int = APPROVAL_DEFAULT_TTL_SEC,
    private_key_env: str | None = None,
    private_key_file: Path | None = None,
    static_path: Path | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    now = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now_epoch is None else int(now_epoch)
    # Operator-only static registry guard
    rec = lookup_key(key_id, static_path=static_path, static_only=True)
    if rec.provenance != "operator" or rec.owner_type != "operator":
        raise SignError("provenance", f"key_id {key_id} is not an operator key")
    if rec.revoked:
        raise SignError("key", f"operator key revoked: {key_id}")
    if parse_utc(rec.expires) <= now:
        raise SignError("key", f"operator key expired: {key_id}")

    ttl = int(exp_seconds)
    if ttl <= 0 or ttl > APPROVAL_MAX_TTL_SEC:
        raise SignError("expiry", f"approval exp seconds {ttl} outside (0, {APPROVAL_MAX_TTL_SEC}]")

    action_obj = parse_strict_json(raw_action_json)
    if not isinstance(action_obj, dict):
        raise SignError("version", "canonical action request must be a JSON object")
    atype = action_type or action_obj.get("action_type")
    if not isinstance(atype, str) or not ACTION_TYPE_RE.match(atype):
        raise SignError("version", "action_type is required and must be a valid identifier")
    if "action_type" in action_obj and action_obj["action_type"] != atype:
        raise SignError("version", "action_type flag disagrees with action request")

    action_digest = sha256_digest(canonicalize_jcs(action_obj))
    unsigned = {
        "type": APPROVAL_TYPE,
        "v": CONTRACT_VERSION,
        "alg": "ed25519",
        "key_id": rec.key_id,
        "action_type": atype,
        "action_digest": action_digest,
        "iat": format_utc(now),
        "exp": format_utc(now + ttl),
        "nonce": f"appr-{uuid.uuid4().hex}",
    }
    priv_pem = _load_private_key(
        private_key_env=private_key_env or "ADE_OPERATOR_APPROVAL_PRIVATE_KEY_PEM",
        private_key_file=private_key_file,
    )
    req = json.dumps({"raw_object": canonicalize_jcs(unsigned)})
    res = _run_node_core("sign", req, private_key_pem=priv_pem)
    signed = res["signed"]
    if not isinstance(signed, dict):
        raise SignError("signature", "signing core returned invalid approval")
    return signed


def check_approval(
    raw_assertion_json: str,
    raw_action_json: str,
    *,
    static_path: Path | None = None,
    replay_db: Path | None = None,
    audit_log: Path | None = None,
    now_epoch: int | None = None,
    skew_sec: int = DEFAULT_SKEW_SEC,
) -> tuple[bool, dict[str, Any]]:
    now = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now_epoch is None else int(now_epoch)
    audit_path = audit_log or default_audit_log()
    key_id_meta: str | None = None
    nonce_meta: str | None = None

    def fail(fclass: str, reason: str) -> tuple[bool, dict[str, Any]]:
        _append_audit(
            audit_path,
            op="check-approval",
            ok=False,
            failure_class=fclass,
            key_id=key_id_meta,
            provenance="operator",
            nonce=nonce_meta,
        )
        return (
            False,
            {
                "ok": False,
                "failure_class": fclass,
                "reason": reason,
                "key_id": _safe_meta(key_id_meta, 128),
                "nonce": _safe_meta(nonce_meta, 128),
            },
        )

    try:
        obj = parse_strict_json(raw_assertion_json)
    except SignError as exc:
        return fail("version", exc.message)
    if not isinstance(obj, dict):
        return fail("version", "approval assertion must be a JSON object")

    if isinstance(obj.get("key_id"), str):
        key_id_meta = obj["key_id"]
    if isinstance(obj.get("nonce"), str):
        nonce_meta = obj["nonce"]

    if obj.get("type") != APPROVAL_TYPE:
        return fail("version", f"unsupported approval type: {obj.get('type')!r}")
    if type(obj.get("v")) is not int or obj["v"] != CONTRACT_VERSION:
        return fail("version", f"unsupported approval version: {obj.get('v')!r}")
    if set(obj.keys()) != APPROVAL_KEYS:
        return fail("version", "approval fields do not match v1 schema")
    if not isinstance(obj["key_id"], str) or not KEY_ID_RE.match(obj["key_id"]):
        return fail("version", "invalid key_id")
    if not isinstance(obj["action_type"], str) or not ACTION_TYPE_RE.match(obj["action_type"]):
        return fail("version", "invalid action_type")
    if not isinstance(obj["action_digest"], str) or not DIGEST_RE.match(obj["action_digest"]):
        return fail("version", "invalid action_digest")
    if not isinstance(obj["nonce"], str) or not NONCE_RE.match(obj["nonce"]):
        return fail("version", "invalid nonce")
    if not isinstance(obj["sig"], str) or not obj["sig"].strip():
        return fail("version", "invalid sig")

    # Step 2: alg
    if obj.get("alg") not in ALLOWED_ALGS:
        return fail("alg", f"disallowed algorithm: {obj.get('alg')!r}")

    # Step 3 & 3b: Operator-only static key lookup
    try:
        rec = lookup_key(obj["key_id"], static_path=static_path, static_only=True)
    except SignError as exc:
        return fail("key", exc.message)
    if rec.provenance != "operator" or rec.owner_type != "operator":
        return fail("provenance", "approval key is not an operator key")
    if rec.revoked:
        return fail("key", f"operator key revoked: {rec.key_id}")
    try:
        key_exp = parse_utc(rec.expires)
    except SignError as exc:
        return fail("key", exc.message)
    if key_exp <= now:
        return fail("key", f"operator key expired: {rec.key_id}")

    # Step 4: Expiry (short window: <= 900s)
    try:
        iat_unix = parse_utc(obj["iat"])
        exp_unix = parse_utc(obj["exp"])
    except SignError as exc:
        return fail("expiry", exc.message)
    if exp_unix <= iat_unix:
        return fail("expiry", "exp must be strictly after iat")
    if (exp_unix - iat_unix) > APPROVAL_MAX_TTL_SEC:
        return fail("expiry", f"approval window exceeds {APPROVAL_MAX_TTL_SEC}s max")
    if iat_unix > now + skew_sec:
        return fail("expiry", "iat is in the future beyond clock skew")
    if exp_unix <= now - skew_sec:
        return fail("expiry", "approval is expired")

    # Step 5: Pre-check spent store
    store = ReplayStore(replay_db or default_replay_db())
    try:
        if store.has_spent_approval(rec.key_id, obj["nonce"]):
            return fail("replay", "operator approval already spent")
    except SignError as exc:
        return fail("replay", exc.message)

    # Step 6: Action request canonical digest binding
    try:
        action_obj = parse_strict_json(raw_action_json)
        if not isinstance(action_obj, dict):
            return fail("hash", "canonical action request must be a JSON object")
        if "action_type" in action_obj and action_obj["action_type"] != obj["action_type"]:
            return fail("hash", "action_type mismatch between assertion and request")
        computed = sha256_digest(canonicalize_jcs(action_obj))
    except SignError as exc:
        return fail("hash", exc.message)
    if not hmac.compare_digest(computed, obj["action_digest"]):
        return fail("hash", "action_digest mismatch")

    # Step 7: Domain-separated Ed25519 signature verification
    try:
        req = json.dumps({"raw_object": canonicalize_jcs(obj), "public_key": rec.public_key})
        res = _run_node_core("verify", req)
        verified = bool(res.get("verified"))
    except SignError as exc:
        return fail("signature", exc.message)
    if not verified:
        return fail("signature", "Ed25519 signature verification failed")

    # Step 8: Atomic single-use consumption
    try:
        store.spend_approval(rec.key_id, obj["nonce"], obj["action_digest"], exp_unix, now)
    except SignError as exc:
        return fail("replay", exc.message)

    _append_audit(
        audit_path,
        op="check-approval",
        ok=True,
        failure_class=None,
        key_id=rec.key_id,
        provenance="operator",
        nonce=obj["nonce"],
    )
    return (
        True,
        {
            "ok": True,
            "type": APPROVAL_TYPE,
            "v": CONTRACT_VERSION,
            "key_id": rec.key_id,
            "action_type": obj["action_type"],
            "action_digest": obj["action_digest"],
            "iat": obj["iat"],
            "exp": obj["exp"],
            "nonce": obj["nonce"],
            "spent": True,
        },
    )


def emit_json(obj: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
    return exit_code
