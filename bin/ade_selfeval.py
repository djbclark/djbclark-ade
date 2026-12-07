"""ade-selfeval: find recurring problems across local operational records; report only causes that are new or have grown.

Read-only on everything it scans, zero model tokens, no network, no GitHub writes (docs/selfeval.md, issue #1297 Step B).
The only thing it writes is its own cause state `<home>/.local/state/djbclark-ade/selfeval/causes.json` (never under --dry-run).

Shape: sources -> detectors `(records, now) -> list[Evidence]` -> cause state (dedup by evidence id, newest 50 kept) -> report.
Evidence lines carry ids and paths only, never free text from a report, title or any untrusted field, and every emitted line is
scrubbed for token shapes anyway (a cause names a recurring cause, never an item).
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

STATE_VERSION = 1
KEEP_EVIDENCE = 50                 # newest evidence entries kept per cause
GROW_AFTER_S = 24 * 3600.0         # a cause is reported again only after this long since it was last reported
TAIL_BYTES = 8 * 1024 * 1024       # a JSONL source is read from its last 8 MiB only (bounded memory)
DAY = 86400.0

# detector thresholds (docs/selfeval.md "Detectors")
STALL_MIN = 3                      # same class, within the window
BLOCKED_MIN = 3                    # same normalized reason, within BLOCKED_WINDOW_S
BLOCKED_WINDOW_S = 7 * DAY
DONE_MIN_AGE_S = 2 * 3600.0        # a `.done` with no `.done.ack` for at least this long
INCIDENT_MIN_AGE_S = 3600.0        # a load-watch incident unacknowledged for at least this long
INCIDENT_MAX_AGE_S = 7 * DAY       # older ones are history, not a live problem
PERMIT_MIN = 5                     # same kept-pending kind, within the window
GHFAIL_MIN = 3                     # same `sub verb` failed, within the window
CLOUD_UNACKED_MIN_AGE_S = 2 * 3600.0   # an unacked S9 cloud inbox message aged at least this long
CLOUD_UNACKED_MAX_AGE_S = 7 * DAY      # older unacked cloud inbox rows are history, not a live wait
SIGN_FAIL_MIN = 3                  # same item-24 verification/approval op failed (`ok=false`), within the window
SQLITE_ROW_LIMIT = 5000            # cap SQLite rows fetched per source (bounded memory)
SQLITE_MAX_BYTES = 64 * 1024 * 1024  # cap read-only snapshot copy size per SQLite file
SQLITE_QUERY_BUDGET_S = 2.0        # monotonic CPU/IO budget enforced via sqlite3 progress handler
CLOUD_INBOX_ID_RE = re.compile(r"^[0-9a-f]{24}$")
ALLOWED_CLOUD_TRANSPORTS = frozenset({"nats-wss", "github-relay", "peer-link"})
ALLOWED_SIGN_OPS = frozenset({"verify-message", "check-approval"})

EXIT_OK, EXIT_REPORTED, EXIT_USAGE, EXIT_SOURCE = 0, 1, 2, 3

SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9:_.-]+")
SAFE_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,63}")

# Token-shape scrub (docs/selfeval.md "Evidence hygiene"): applied to every line and cause key that is stored or emitted.
SCRUBBERS = (
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])S[AOUCNX][A-Z2-7]{56}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]+){0,2}"),
    re.compile(r"-----BEGIN [A-Z ]*(?:PRIVATE KEY|CERTIFICATE|PUBLIC KEY|SIGNATURE)[A-Z ]*-----"),
)
REDACTED = "[redacted]"
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")      # a file name must not forge a report line or an escape sequence
SKEW_S = 60.0                                        # a record stamped later than now + this is a clock fault, not evidence


class SelfevalError(Exception):
    """A usage error: exit 2."""


class CorruptState(Exception):
    """causes.json exists and is not a valid cause state: exit 3, the file is never touched."""


def scrub(text: str) -> str:
    text = CONTROL_RE.sub("?", text)
    for rx in SCRUBBERS:
        text = rx.sub(REDACTED, text)
    return text


def safe_token(text: str, limit: int = 48) -> str:
    """A value that names a cause or an id: ASCII word characters only, bounded, then scrubbed."""
    cleaned = SAFE_TOKEN_RE.sub("_", scrub(str(text))).strip("_")[:limit]      # scrub before AND after: the `_` it writes is a separator too
    return scrub(cleaned) or "unknown"


def short_hash(text: str, n: int = 8) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:n]


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def iso_us(ts: float) -> str:
    """Evidence time with microseconds (a file mtime has them): the retention order must not tie inside one second."""
    whole = int(ts // 1)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole)) + f".{int((ts - whole) * 1_000_000):06d}Z"


_TIME_RE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?Z?")


def time_key(value: Any) -> tuple[int, int] | None:
    """Exact (seconds, microseconds) of a stored timestamp, or None when it is not one: the state validator and the eviction order use it."""
    m = _TIME_RE.fullmatch(value) if isinstance(value, str) else None
    if not m:
        return None
    try:
        secs = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return None
    return secs, int((m.group(2) or "0").ljust(6, "0"))


def parse_time(value: Any, *, local: bool = False) -> float | None:
    """Epoch seconds from `YYYY-MM-DDTHH:MM:SS[Z]` (UTC, or the machine's local time with `local=True`: load-watch writes naive local stamps)."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z?", value):
        return None
    base = value.rstrip("Z").split(".")[0]
    try:
        tm = time.strptime(base, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    if local and not value.endswith("Z"):
        return time.mktime(tm)
    return float(calendar.timegm(tm))


# ---------------------------------------------------------------- evidence

@dataclass(frozen=True)
class Evidence:
    cause: str            # names a cause, never an item
    id: str               # stable per piece of evidence (dedup key)
    time: float           # epoch seconds when the piece happened
    line: str             # ids and paths only


# ---------------------------------------------------------------- sources

@dataclass
class SourceStatus:
    name: str
    path: str
    state: str = "ok"     # ok | absent | unreadable
    detail: str = ""
    skipped_lines: int = 0

    def as_dict(self) -> dict:
        return {"name": self.name, "path": scrub(self.path), "state": self.state, "detail": scrub(self.detail),
                "skipped_lines": self.skipped_lines}


def read_jsonl(name: str, path: Path, statuses: list[SourceStatus]) -> list[dict]:
    """Rows of a JSONL file (its last TAIL_BYTES). A missing file is `absent` (not an error); an unreadable one, or a file whose every
    line is malformed, is `unreadable` (exit 3, the partial report is still printed); single malformed lines are counted and skipped."""
    st = SourceStatus(name, str(path))
    statuses.append(st)
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):             # a FIFO or device would hang or never end
            st.state, st.detail = "unreadable", "not a regular file"
            return []
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size > TAIL_BYTES:
                f.seek(size - TAIL_BYTES)
                f.readline()                       # drop the cut line
            data = f.read()
    except FileNotFoundError:
        st.state = "absent"
        return []
    except OSError as exc:
        st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
        return []
    rows: list[dict] = []
    nonempty = 0
    for raw in data.splitlines():
        if not raw.strip():
            continue
        nonempty += 1
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            st.skipped_lines += 1
            continue
        if isinstance(rec, dict):
            rows.append(rec)
        else:
            st.skipped_lines += 1
    if nonempty and not rows:
        st.state, st.detail = "unreadable", "no parseable record"
    return rows


@dataclass
class Records:
    """Everything the detectors read: plain, already-loaded data, so a detector is a pure function of (records, now)."""
    stalls: list[dict] = field(default_factory=list)          # {id, time, cls}
    reports: list[dict] = field(default_factory=list)         # {path, mtime, first}   (BLOCKED first lines only)
    dones: list[dict] = field(default_factory=list)           # {path, mtime, acked}
    incidents: list[dict] = field(default_factory=list)       # load-watch incidents.jsonl rows
    guard: list[dict] = field(default_factory=list)           # load-watch guard.jsonl rows (inventoried, read, no detector yet)
    permits: list[dict] = field(default_factory=list)         # approval-window permits.jsonl rows
    ghwrites: list[dict] = field(default_factory=list)        # gh-audit writes.jsonl rows
    cloud_inbox: list[dict] = field(default_factory=list)     # {inbox_id, received_at, transport} (metadata only)
    sign_audits: list[dict] = field(default_factory=list)     # sign-audit/verify.jsonl rows (metadata only)
    statuses: list[SourceStatus] = field(default_factory=list)


def _copy_regular_bounded(src: Path, dst: Path, max_bytes: int) -> None:
    """Copy a regular non-symlink file to `dst` without creating anything in `src.parent`, bounded to `max_bytes`."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(src), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        if st.st_size > max_bytes:
            raise ValueError("file exceeds size cap")
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as inf, open(dst, "wb") as outf:
            while True:
                chunk = inf.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("file exceeds size cap")
                outf.write(chunk)
    finally:
        os.close(fd)


def read_sqlite_readonly(
    name: str,
    path: Path,
    query: str,
    params: tuple[Any, ...],
    statuses: list[SourceStatus],
    *,
    row_limit: int | None = None,
) -> list[tuple[Any, ...]]:
    """Read metadata rows from a local SQLite DB via an isolated temp snapshot (zero writes in `path.parent`,
    even for closed WAL databases, while still seeing committed `-wal` frames from live producers).
    Refuses symlinks and non-regular files; enforces size cap and a SQLite progress-handler work budget."""
    st = SourceStatus(name, str(path))
    statuses.append(st)
    try:
        lstat = os.lstat(path)
    except FileNotFoundError:
        st.state = "absent"
        return []
    except OSError as exc:
        st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
        return []
    if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
        st.state, st.detail = "unreadable", "not a regular file"
        return []

    wal_path = Path(f"{path}-wal")
    last_err: str | None = None
    for attempt in range(2):
        with tempfile.TemporaryDirectory(prefix="ade-selfeval-ro-") as td:
            tmp_db = Path(td) / "snapshot.db"
            try:
                _copy_regular_bounded(path, tmp_db, SQLITE_MAX_BYTES)
            except FileNotFoundError:
                st.state = "absent"
                return []
            except ValueError as exc:
                st.state, st.detail = "unreadable", str(exc)
                return []
            except OSError as exc:
                st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
                return []

            try:
                wal_lstat = os.lstat(wal_path)
            except FileNotFoundError:
                wal_lstat = None
            except OSError as exc:
                st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
                return []
            if wal_lstat is not None:
                if stat.S_ISLNK(wal_lstat.st_mode) or not stat.S_ISREG(wal_lstat.st_mode):
                    st.state, st.detail = "unreadable", "wal not a regular file"
                    return []
                try:
                    _copy_regular_bounded(wal_path, Path(f"{tmp_db}-wal"), SQLITE_MAX_BYTES)
                except FileNotFoundError:
                    # Writer closed/checkpointed WAL concurrently; retry snapshot once.
                    if attempt == 0:
                        continue
                    st.state, st.detail = "unreadable", "wal vanished during snapshot"
                    return []
                except ValueError as exc:
                    st.state, st.detail = "unreadable", str(exc)
                    return []
                except OSError as exc:
                    st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
                    return []

            conn: sqlite3.Connection | None = None
            timed_out = False
            try:
                conn = sqlite3.connect(str(tmp_db), timeout=SQLITE_QUERY_BUDGET_S)
                conn.execute("PRAGMA query_only = ON")
                deadline = time.monotonic() + SQLITE_QUERY_BUDGET_S

                def _budget(dl: float = deadline) -> int:
                    nonlocal timed_out
                    if time.monotonic() > dl:
                        timed_out = True
                        return 1
                    return 0

                conn.set_progress_handler(_budget, 10_000)
                cur = conn.execute(query, params)
                rows = list(cur.fetchall())
                if row_limit is not None and len(rows) > row_limit:
                    rows = rows[:row_limit]
                    st.detail = f"truncated at {row_limit} rows"
                return rows
            except sqlite3.DatabaseError as exc:
                if timed_out:
                    st.state, st.detail = "unreadable", "query_timeout"
                    return []
                last_err = type(exc).__name__
                # Retry once in case a concurrent checkpoint tore the snapshot copy.
                if attempt == 0:
                    continue
                st.state, st.detail = "unreadable", last_err
                return []
            except (sqlite3.Error, OSError) as exc:
                st.state, st.detail = "unreadable", "query_timeout" if timed_out else type(exc).__name__
                return []
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
    st.state, st.detail = "unreadable", last_err or "DatabaseError"
    return []


def collect_cloud_inbox(home: Path, now: float, statuses: list[SourceStatus]) -> list[dict]:
    """Unacknowledged S9 cloud inbox metadata rows inside the detector's age window (never reads `payload_json`)."""
    db = home / ".local/state/djbclark-ade/cloud-inbox/inbox.db"
    min_ts = now - CLOUD_UNACKED_MAX_AGE_S
    max_ts = now - CLOUD_UNACKED_MIN_AGE_S
    rows = read_sqlite_readonly(
        "cloud-inbox",
        db,
        "SELECT inbox_id, received_at, transport FROM cloud_inbox_messages "
        "WHERE acked_at IS NULL "
        "AND typeof(received_at) IN ('integer', 'real') "
        "AND received_at >= ? AND received_at <= ? "
        "AND typeof(inbox_id) = 'text' AND length(inbox_id) = 24 "
        "AND typeof(transport) = 'text' AND length(transport) <= 24 "
        "ORDER BY received_at DESC, inbox_id DESC LIMIT ?",
        (min_ts, max_ts, SQLITE_ROW_LIMIT + 1),
        statuses,
        row_limit=SQLITE_ROW_LIMIT,
    )
    out: list[dict] = []
    for inbox_id, received_at, transport in rows:
        out.append({"inbox_id": inbox_id, "received_at": received_at, "transport": transport})
    return out


def collect_sign_audits(home: Path, statuses: list[SourceStatus]) -> list[dict]:
    """Item-24 verification/approval audit JSONL rows from `sign-audit/verify.jsonl` (`ade_sign.append_audit`)."""
    audit_log = home / ".local/state/djbclark-ade/sign-audit/verify.jsonl"
    return read_jsonl("sign-verify-audit", audit_log, statuses)


def default_scan_stalls(home: Path, now: float) -> list[Any]:
    """`ade_subagent_stalls.scan(cfg)`, imported, never reimplemented. Tests replace this module attribute."""
    import ade_subagent_stalls as ss
    cfg = ss.make_config(home, now=now)
    return list(ss.scan(cfg).stalled)


scan_stalls: Callable[[Path, float], list[Any]] = default_scan_stalls


def collect_stalls(home: Path, now: float, statuses: list[SourceStatus]) -> list[dict]:
    """Live stalls from `scan()` plus the history in `stall-audit.jsonl`, one entry per sub-agent."""
    out: dict[str, dict] = {}
    st = SourceStatus("stalls-scan", "ade_subagent_stalls.scan")
    statuses.append(st)
    try:
        for s in scan_stalls(home, now):
            agent = safe_token(getattr(s, "agent_id", ""), 64)
            out[agent] = {"id": agent, "time": float(getattr(s, "transcript_mtime", 0.0) or now),
                          "cls": safe_token(getattr(s, "cls", "unknown"), 32)}
    except Exception as exc:                       # noqa: BLE001 - any scan failure is a source failure, never a crash
        st.state, st.detail = "unreadable", type(exc).__name__
    audit = read_jsonl("stall-audit", home / ".local/state/djbclark-ade/subagent-stalls/stall-audit.jsonl", statuses)
    for r in audit:
        t = parse_time(r.get("time"))
        agent, cls = r.get("agent_id"), r.get("class")
        if t is None or t > now + SKEW_S or not isinstance(agent, str) or not isinstance(cls, str):
            continue
        agent = safe_token(agent, 64)
        prev = out.get(agent)
        if prev is None or t > prev["time"]:
            out[agent] = {"id": agent, "time": t, "cls": safe_token(cls, 32)}
    return list(out.values())


def collect_reports(home: Path, now: float, window_s: float, statuses: list[SourceStatus]) -> tuple[list[dict], list[dict]]:
    """(BLOCKED first-line reports, `.done` markers) under `<home>/.local/state/agent-reports/<session>/`. Only the first line of a report is read
    and only its hash leaves this function; the body is never read."""
    root = home / ".local/state/agent-reports"
    st = SourceStatus("agent-reports", str(root))
    statuses.append(st)
    reports: list[dict] = []
    dones: list[dict] = []
    if not root.exists():
        st.state = "absent"
        return reports, dones
    try:
        paths = sorted(root.glob("*/*-report.md"))
    except OSError as exc:
        st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
        return reports, dones
    keep_blocked = max(window_s, BLOCKED_WINDOW_S)
    acking_dirs: dict[Path, bool] = {}              # does this lead's folder hold any `.done*.ack`: only such leads ack their workers
    for p in paths:
        try:
            if not p.is_file():
                continue
            mtime = p.stat().st_mtime
            if now - mtime <= keep_blocked:
                with open(p, "rb") as f:
                    first = f.readline(512).decode("utf-8", "replace").strip()
                if first.startswith("BLOCKED:") and mtime <= now + SKEW_S:
                    reports.append({"path": str(p), "mtime": mtime, "first": first[len("BLOCKED:"):]})
            done = Path(str(p) + ".done")
            if done.is_file():
                dmt = done.stat().st_mtime
                if now - dmt <= window_s:
                    if p.parent not in acking_dirs:
                        acking_dirs[p.parent] = any(True for _ in p.parent.glob("*.done*.ack"))
                    ack = Path(str(done) + ".ack")
                    # an ack counts only for THIS completion round: a re-tasked worker renames `.done` to `.done.rN` and leaves the old
                    # `.done.ack` behind, so the ack must not be older than the marker (same test as bin/ade-tidy report_done)
                    acked = ack.is_file() and ack.stat().st_mtime >= dmt
                    dones.append({"path": str(done), "mtime": dmt, "acked": acked, "lead_acks": acking_dirs[p.parent]})
        except FileNotFoundError:
            continue                                    # vanished between listing and reading: not a failure
        except OSError as exc:                          # PermissionError and the like: the source is unreadable, the scan goes on
            st.state, st.detail = "unreadable", errno.errorcode.get(exc.errno or 0, "OSError")
            st.skipped_lines += 1
    return reports, dones


def load_records(home: Path, now: float, window_s: float) -> Records:
    rec = Records()
    st = rec.statuses
    rec.stalls = collect_stalls(home, now, st)
    rec.reports, rec.dones = collect_reports(home, now, window_s, st)
    lw = home / ".local/state/load-watch"
    rec.incidents = read_jsonl("load-watch-incidents", lw / "incidents.jsonl", st)
    rec.guard = read_jsonl("load-watch-guard", lw / "guard.jsonl", st)
    ade = home / ".local/state/djbclark-ade"
    rec.permits = read_jsonl("approval-window-permits", ade / "approval-window/permits.jsonl", st)
    rec.ghwrites = read_jsonl("gh-audit-writes", ade / "gh-audit/writes.jsonl", st)
    rec.cloud_inbox = collect_cloud_inbox(home, now, st)
    rec.sign_audits = collect_sign_audits(home, st)
    return rec


# ---------------------------------------------------------------- detectors

def _group(items: list[tuple[str, Evidence]]) -> dict[str, list[Evidence]]:
    groups: dict[str, list[Evidence]] = {}
    seen: set[tuple[str, str]] = set()
    for key, ev in items:
        if (key, ev.id) in seen:                        # a threshold counts distinct pieces, never repeated log rows of one
            continue
        seen.add((key, ev.id))
        groups.setdefault(key, []).append(ev)
    return groups


def detect_stall_repeat(records: Records, now: float, window_s: float = DAY) -> list[Evidence]:
    """>= STALL_MIN sub-agent stalls of the same class inside the window -> `stall:<class>`."""
    items = []
    for s in records.stalls:
        if now - s["time"] > window_s or s["time"] > now + SKEW_S:
            continue
        items.append((s["cls"], Evidence(f"stall:{s['cls']}", f"stall:{s['id']}", s["time"],
                                         f"stall agent={s['id']} class={s['cls']}")))
    return [ev for grp in _group(items).values() if len(grp) >= STALL_MIN for ev in grp]


_DIGITS_RE = re.compile(r"\d+")
_HEX_RE = re.compile(r"\b[0-9a-f]{7,}\b")
_PATH_RE = re.compile(r"(?:~|/)[\w./~-]+")
_NONWORD_RE = re.compile(r"[^a-z]+")


def normalize_reason(first_line: str) -> str:
    """The BLOCKED reason with ids, paths and numbers removed, so the same cause on different items hashes the same."""
    text = first_line.lower()
    text = _PATH_RE.sub(" ", text)
    text = _HEX_RE.sub(" ", text)
    text = _DIGITS_RE.sub(" ", text)
    return " ".join(_NONWORD_RE.sub(" ", text).split())


def detect_blocked_repeat(records: Records, now: float) -> list[Evidence]:
    """>= BLOCKED_MIN reports in 7 days whose first line is `BLOCKED: <reason>` with the same normalized reason -> `blocked:<hash8>`.
    The evidence line carries the report path and the hash, never the reason text."""
    items = []
    for r in records.reports:
        if now - r["mtime"] > BLOCKED_WINDOW_S or r["mtime"] > now + SKEW_S:
            continue
        norm = normalize_reason(r["first"])
        if not norm:
            continue
        h = short_hash(norm)
        items.append((h, Evidence(f"blocked:{h}", f"report:{short_hash(r['path'], 12)}", r["mtime"],
                                  f"blocked report={r['path']} reason-hash={h}")))
    return [ev for grp in _group(items).values() if len(grp) >= BLOCKED_MIN for ev in grp]


def detect_done_unacked(records: Records, now: float) -> list[Evidence]:
    """A `.done` marker with no `.done.ack` sibling for at least DONE_MIN_AGE_S -> `done-unacked` (one piece of evidence per marker).
    Only in a lead's report folder that holds at least one `.done*.ack` (that lead acks its workers); Agent-tool sub-agents' folders never
    hold one, and counting them buried the signal (2026-12-06 probe on bigmac: 163 unacked markers in 24 h, 3 in acking folders)."""
    out = []
    for d in records.dones:
        if d["acked"] or not d.get("lead_acks") or now - d["mtime"] < DONE_MIN_AGE_S:
            continue
        round_id = short_hash(f"{d['path']}|{int(d['mtime'])}", 12)       # the marker's own time tells rounds at one path apart; a retry of one round keeps its id
        out.append(Evidence("done-unacked", f"done:{round_id}", d["mtime"], f"done-unacked marker={d['path']}"))
    return out


def detect_incident_lingers(records: Records, now: float) -> list[Evidence]:
    """A load-watch incident with no `ack` for at least INCIDENT_MIN_AGE_S (and at most INCIDENT_MAX_AGE_S) -> `health:load-watch`."""
    out = []
    for r in records.incidents:
        t = parse_time(r.get("t"), local=True)             # load-watch stamps are naive local time
        iid = r.get("id")
        if t is None or not isinstance(iid, str) or not SAFE_ID_RE.fullmatch(iid) or r.get("ack"):
            continue
        age = now - t
        if INCIDENT_MIN_AGE_S <= age <= INCIDENT_MAX_AGE_S:
            out.append(Evidence("health:load-watch", f"incident:{iid}", t, f"load-watch incident={iid} unacked"))
    return out


def detect_permit_kept_repeat(records: Records, now: float, window_s: float = DAY) -> list[Evidence]:
    """>= PERMIT_MIN permit records with decision `hold` (the approval window kept a request pending) of the same `rule` -> `permit-kept:<rule>`."""
    items = []
    for r in records.permits:
        t = parse_time(r.get("time"))
        if t is None or r.get("decision") != "hold" or now - t > window_s or t > now + SKEW_S:
            continue
        rule = safe_token(r.get("rule", ""), 40)
        agent = r.get("agent")
        agent_id = agent if isinstance(agent, str) and SAFE_ID_RE.fullmatch(agent) else "unknown"
        # identity of the request, never of the log row: the approval window writes the same pending `hold` on every watch pass (107 rows were 26 requests)
        rid = short_hash(f"{agent}|{r.get('request')}|{r.get('rule')}", 12)
        items.append((rule, Evidence(f"permit-kept:{rule}", f"permit:{rid}", t, f"permit-kept rule={rule} agent={agent_id}")))
    return [ev for grp in _group(items).values() if len(grp) >= PERMIT_MIN for ev in grp]


def detect_gh_write_failed_repeat(records: Records, now: float, window_s: float = DAY) -> list[Evidence]:
    """>= GHFAIL_MIN failed `gh` writes (gh-audit state `failed`) of the same `sub verb` -> `gh-write-failed:<sub>-<verb>`."""
    items = []
    for r in records.ghwrites:
        t = parse_time(r.get("time"))
        wid = r.get("id")
        if t is None or r.get("state") != "failed" or now - t > window_s or t > now + SKEW_S or not isinstance(wid, str) or not SAFE_ID_RE.fullmatch(wid):
            continue
        what = f"{safe_token(r.get('sub', ''), 16)}-{safe_token(r.get('verb', ''), 16)}"
        code = r.get("exit")
        exit_txt = f" exit={code}" if isinstance(code, int) and not isinstance(code, bool) else ""
        items.append((what, Evidence(f"gh-write-failed:{what}", f"ghwrite:{wid}", t, f"gh-write-failed id={wid}{exit_txt}")))
    return [ev for grp in _group(items).values() if len(grp) >= GHFAIL_MIN for ev in grp]


def detect_cloud_inbox_unacked(records: Records, now: float) -> list[Evidence]:
    """An unacknowledged S9 cloud inbox message aged CLOUD_UNACKED_MIN_AGE_S..CLOUD_UNACKED_MAX_AGE_S -> `cloud-inbox-unacked`."""
    out: list[Evidence] = []
    for r in records.cloud_inbox:
        iid = r.get("inbox_id")
        rec_at = r.get("received_at")
        transport = r.get("transport")
        if (
            not isinstance(iid, str)
            or not CLOUD_INBOX_ID_RE.fullmatch(iid)
            or not isinstance(transport, str)
            or transport not in ALLOWED_CLOUD_TRANSPORTS
            or not isinstance(rec_at, (int, float))
            or isinstance(rec_at, bool)
        ):
            continue
        t = float(rec_at)
        if not math.isfinite(t) or t > now + SKEW_S:
            continue
        age = now - t
        if CLOUD_UNACKED_MIN_AGE_S <= age <= CLOUD_UNACKED_MAX_AGE_S:
            out.append(Evidence("cloud-inbox-unacked", f"cloud-inbox:{iid}", t,
                                f"cloud-inbox-unacked id={iid} transport={transport}"))
    return out


def detect_sign_verify_failed_repeat(records: Records, now: float, window_s: float = DAY) -> list[Evidence]:
    """>= SIGN_FAIL_MIN failed item-24 verification/approval audit events (`ok=False`) of the same `op` in window -> `sign-verify-failed:<op>`."""
    items = []
    seen_same: dict[tuple[str, str, str, str, str, str], int] = {}
    for r in records.sign_audits:
        if r.get("ok") is not False:
            continue
        ts_raw = r.get("ts")
        t = parse_time(ts_raw)
        op = r.get("op")
        if (
            t is None
            or not isinstance(ts_raw, str)
            or now - t > window_s
            or t > now + SKEW_S
            or not isinstance(op, str)
            or op not in ALLOWED_SIGN_OPS
        ):
            continue
        fc_raw = r.get("failure_class")
        fc = safe_token(fc_raw, 32) if isinstance(fc_raw, str) and fc_raw else "unknown"
        nonce = r.get("nonce") if isinstance(r.get("nonce"), str) else ""
        key_id = r.get("claimed_key_id") if isinstance(r.get("claimed_key_id"), str) else ""
        scope = r.get("receiver_scope") if isinstance(r.get("receiver_scope"), str) else ""
        sig = (ts_raw, op, fc, nonce, key_id, scope)
        ord_n = seen_same.get(sig, 0)
        seen_same[sig] = ord_n + 1
        fid = short_hash(f"{ts_raw}|{op}|{fc}|{nonce}|{key_id}|{scope}|{ord_n}", 12)
        items.append((op, Evidence(f"sign-verify-failed:{op}", f"sign-audit:{fid}", t,
                                   f"sign-verify-failed id={fid} op={op} class={fc}")))
    return [ev for grp in _group(items).values() if len(grp) >= SIGN_FAIL_MIN for ev in grp]


DETECTORS: tuple[tuple[str, Callable[..., list[Evidence]]], ...] = (
    ("stall-repeat", detect_stall_repeat),
    ("blocked-repeat", detect_blocked_repeat),
    ("done-unacked", detect_done_unacked),
    ("incident-lingers", detect_incident_lingers),
    ("permit-kept-repeat", detect_permit_kept_repeat),
    ("gh-write-failed-repeat", detect_gh_write_failed_repeat),
    ("cloud-inbox-unacked", detect_cloud_inbox_unacked),
    ("sign-verify-failed-repeat", detect_sign_verify_failed_repeat),
)
WINDOWED = {"stall-repeat", "permit-kept-repeat", "gh-write-failed-repeat", "sign-verify-failed-repeat"}     # take --since; the others have their own fixed windows


def run_detectors(records: Records, now: float, window_s: float) -> list[Evidence]:
    found: list[Evidence] = []
    for name, fn in DETECTORS:
        found.extend(fn(records, now, window_s) if name in WINDOWED else fn(records, now))
    # scrub every line and cause key once, here, so nothing downstream can emit an unscrubbed one
    return [Evidence(scrub(e.cause), scrub(e.id), e.time, scrub(e.line)) for e in found if e.time <= now + SKEW_S]


# ---------------------------------------------------------------- cause state

def empty_state() -> dict:
    return {"version": STATE_VERSION, "causes": {}}


def _valid_cause(c: Any) -> bool:
    if not isinstance(c, dict):
        return False
    for k in ("first_seen", "last_seen"):
        if time_key(c.get(k)) is None:
            return False
    if not isinstance(c.get("distinct_count"), int) or isinstance(c.get("distinct_count"), bool) or c["distinct_count"] < 0:
        return False
    if not isinstance(c.get("reported_count"), int) or isinstance(c.get("reported_count"), bool):
        return False
    lr = c.get("last_reported_at")
    if lr is not None and time_key(lr) is None:
        return False
    ev = c.get("evidence")
    if not isinstance(ev, list) or len(ev) > KEEP_EVIDENCE:
        return False
    return all(isinstance(e, dict) and isinstance(e.get("id"), str) and time_key(e.get("time")) is not None
               and isinstance(e.get("line"), str) for e in ev)


def load_state(path: Path) -> dict:
    """The cause state, or an empty one when the file does not exist. A file that exists and is not a valid state raises CorruptState."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return empty_state()
    except OSError as exc:
        raise CorruptState(f"unreadable ({errno.errorcode.get(exc.errno or 0, 'OSError')})") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise CorruptState("not valid JSON") from exc
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION or not isinstance(data.get("causes"), dict):
        raise CorruptState("wrong shape or version")
    for key, c in data["causes"].items():
        if not isinstance(key, str) or not _valid_cause(c):
            raise CorruptState("a cause entry is malformed")
    return data


@contextlib.contextmanager
def locked(path: Path) -> Iterator[None]:
    """Exclusive lock on a stable sidecar inode (replacing the ledger never replaces its lock); same pattern as ade-nightly-learning."""
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def atomic_write(path: Path, data: dict) -> None:
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, sort_keys=True, indent=1)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _key(e: dict) -> tuple[tuple[int, int], str]:
    return (time_key(e["time"]) or (0, 0), e["id"])


def merge_evidence(cause: dict, evidence: list[Evidence]) -> int:
    """Add each piece of evidence to the cause: an id already stored is not counted again; once the list holds KEEP_EVIDENCE entries a piece
    older than the oldest kept one is not counted either; the list keeps the newest KEEP_EVIDENCE. Returns how many pieces were counted."""
    stored = {e["id"] for e in cause["evidence"]}
    counted = 0
    for ev in sorted(evidence, key=lambda e: (e.time, e.id)):
        entry = {"id": ev.id, "time": iso_us(ev.time), "line": ev.line}
        if ev.id in stored:
            continue
        if len(cause["evidence"]) >= KEEP_EVIDENCE and _key(entry) < _key(min(cause["evidence"], key=_key)):
            continue
        cause["evidence"].append(entry)
        stored.add(ev.id)
        cause["distinct_count"] += 1
        counted += 1
        if len(cause["evidence"]) > KEEP_EVIDENCE:
            oldest = min(cause["evidence"], key=_key)
            cause["evidence"].remove(oldest)
            stored.discard(oldest["id"])
    cause["evidence"].sort(key=_key)
    return counted


@dataclass
class Reported:
    cause: str
    status: str            # new | grown
    distinct_count: int
    previously_reported: int
    first_seen: str
    last_seen: str
    evidence: list[dict]


def _is_grown(cause: dict, now: float) -> bool:
    last = parse_time(cause["last_reported_at"]) if cause["last_reported_at"] else None
    return cause["distinct_count"] > cause["reported_count"] and (last is None or now - last >= GROW_AFTER_S)


def _report(name: str, cause: dict, status: str, now: float) -> Reported:
    r = Reported(name, status, cause["distinct_count"], cause["reported_count"], cause["first_seen"], cause["last_seen"], list(cause["evidence"]))
    cause["last_reported_at"] = iso(now)
    cause["reported_count"] = cause["distinct_count"]
    return r


def apply_evidence(state: dict, found: list[Evidence], now: float) -> list[Reported]:
    """Fold this run's evidence into `state` (mutates it) and return the causes to report: new (never seen) or grown (distinct_count rose since the
    last report AND that report is at least GROW_AFTER_S old). Reporting records the time and the count it reported. A cause that grew inside the
    24 h gate and has stopped firing is still reported once the gate has passed (it is checked against the whole state, not only this run's evidence)."""
    by_cause: dict[str, list[Evidence]] = {}
    for ev in found:
        by_cause.setdefault(ev.cause, []).append(ev)
    reports: list[Reported] = []
    for name in sorted(by_cause):
        cause = state["causes"].get(name)
        is_new = cause is None
        if is_new:
            cause = {"first_seen": iso(now), "last_seen": iso(now), "distinct_count": 0, "reported_count": 0,
                     "last_reported_at": None, "evidence": []}
            state["causes"][name] = cause
        merge_evidence(cause, by_cause[name])
        cause["last_seen"] = iso(now)
        if is_new:
            reports.append(_report(name, cause, "new", now))
        elif _is_grown(cause, now):
            reports.append(_report(name, cause, "grown", now))
    for name in sorted(state["causes"]):
        if name not in by_cause and _is_grown(state["causes"][name], now):
            reports.append(_report(name, state["causes"][name], "grown", now))
    return sorted(reports, key=lambda r: r.cause)


# ---------------------------------------------------------------- output

def render_text(reports: list[Reported], statuses: list[SourceStatus], window_h: float, dry_run: bool) -> str:
    lines = [f"ade-selfeval: {len(reports)} new or grown cause(s) (window {window_h:g}h{', dry run: state not updated' if dry_run else ''})"]
    for r in reports:
        extra = f", was {r.previously_reported}" if r.status == "grown" else ""
        lines.append(f"  {r.status.upper():5} {scrub(r.cause)}  distinct={r.distinct_count}{extra}  first={r.first_seen}  last={r.last_seen}")
        for e in r.evidence[-3:]:
            lines.append(f"        {scrub(e['time'])} {scrub(e['line'])}")
    for s in statuses:
        if s.state == "unreadable":
            lines.append(f"  SOURCE UNREADABLE: {scrub(s.name)} ({scrub(s.detail)}) {scrub(s.path)}")
    return "\n".join(lines)


def render_json(reports: list[Reported], statuses: list[SourceStatus], window_h: float, dry_run: bool, exit_code: int) -> str:
    payload = {
        "tool": "ade-selfeval", "window_hours": window_h, "dry_run": dry_run, "exit": exit_code,
        "causes": [{"cause": scrub(r.cause), "status": r.status, "distinct_count": r.distinct_count,
                    "previously_reported": r.previously_reported, "first_seen": r.first_seen, "last_seen": r.last_seen,
                    "evidence": [{"id": scrub(e["id"]), "time": e["time"], "line": scrub(e["line"])} for e in r.evidence[-3:]]}
                   for r in reports],
        "sources": [s.as_dict() for s in statuses],
    }
    return json.dumps(payload, indent=1, sort_keys=True)


# ---------------------------------------------------------------- CLI

def parse_since(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd]?)", text.strip())
    if not m or float(m.group(1)) <= 0:
        raise SelfevalError(f"--since: expected a positive number with optional m/h/d suffix, got {text!r}")
    n = float(m.group(1))
    return {"m": n / 60.0, "h": n, "d": n * 24.0, "": n}[m.group(2)]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:               # argparse would print usage and exit 2 itself; main() reports it as a usage error
        raise SelfevalError(message)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="ade-selfeval", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--home", type=Path, default=None, help="home directory holding .local/state (default: the real one; tests pass a fake)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--since", default="24h", help="evidence window for the windowed detectors, e.g. 24h, 90m, 2d (default 24h)")
    ap.add_argument("--dry-run", action="store_true", help="report without creating or updating the cause state")
    return ap


def _main(argv: list[str] | None, now: float | None) -> int:
    try:
        args = build_parser().parse_args(argv)
        window_h = parse_since(args.since)
    except SelfevalError as exc:
        print(f"ade-selfeval: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:                          # --help
        return int(exc.code or 0)
    home = Path(args.home) if args.home else Path.home()
    now = time.time() if now is None else now
    window_s = window_h * 3600.0
    state_path = home / ".local/state/djbclark-ade/selfeval/causes.json"

    try:
        state = load_state(state_path)                  # a corrupt state is found before any scan work and never written (exit 3)
    except CorruptState as exc:
        print(f"ade-selfeval: {state_path} is corrupt ({exc}); left untouched, fix or move it by hand", file=sys.stderr)
        return EXIT_SOURCE

    records = load_records(home, now, window_s)
    found = run_detectors(records, now, window_s)

    unreadable = any(s.state == "unreadable" for s in records.statuses)

    def emit(reports: list[Reported]) -> int:
        code = EXIT_SOURCE if unreadable else (EXIT_REPORTED if reports else EXIT_OK)
        text = (render_json(reports, records.statuses, window_h, args.dry_run, code) if args.json
                else render_text(reports, records.statuses, window_h, args.dry_run))
        sys.stdout.write(text + "\n")
        sys.stdout.flush()                              # the report is out before it is recorded as reported: a failed write must not silence a cause
        return code

    if args.dry_run:
        return emit(apply_evidence(state, found, now))                      # in memory only: nothing is created or written
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_path.parent, 0o700)
    with locked(state_path):
        try:
            state = load_state(state_path)
        except CorruptState as exc:
            print(f"ade-selfeval: {state_path} is corrupt ({exc}); left untouched", file=sys.stderr)
            return EXIT_SOURCE
        reports = apply_evidence(state, found, now)
        code = emit(reports)                            # an exception here leaves causes.json as it was
        atomic_write(state_path, state)
    return code


def main(argv: list[str] | None = None, *, now: float | None = None) -> int:
    """Exit 0/1/2/3. A crash is never exit 1 (that means "causes reported"): any failure reaching here exits 3 with only its type and errno."""
    try:
        return _main(argv, now)
    except Exception as exc:                            # noqa: BLE001 - a scheduler must not read a crash as "reported"
        err = errno.errorcode.get(getattr(exc, "errno", None) or 0, "")
        print(f"ade-selfeval: failed ({type(exc).__name__}{' ' + err if err else ''}); nothing further was written", file=sys.stderr)
        return EXIT_SOURCE


if __name__ == "__main__":
    sys.exit(main())
