"""The shared, machine-wide frontier-capacity reservation ledger (2026-12-05; docs/gates.md "Frontier reservations").

`route_agent.py plan` judges a slice against the CURRENT quota reading and the per-wave cap of ONE plan call, so two repos planning
at the same moment could both take the last frontier slot (the tendcf lead's cross-family review rule was blocked on this). This
ledger is the missing shared state: one flock'd JSON file every lead on the machine reads and writes.

A reservation is a row `{id, kind, pool, holder, repo, slice, consumers, estimate_pct, created, until, state, released_at,
settle_until}`:

* `held`: the consumer is launching or running. It counts against the machine-wide concurrent cap of its pool
  (`route_agent.frontier_per_wave`) and its `estimate_pct` is subtracted from the pool's headroom. It stays held THROUGH COMPLETION:
  until `release` (the consumer finished) or `until` (a TTL ceiling, `renew` extends it), never just until launch.
* `settling`: released, but the pool's quota reading may not yet include what the consumer spent. The estimate keeps being
  subtracted from headroom (the slot is free again, so the cap no longer counts it) until a reading CAPTURED AFTER `released_at`
  arrives (refreshed reconciliation: the next plan re-reads fresh quota instead of trusting the estimate). An unreconciled
  `settling` row is NEVER silently dropped on timeout: once `settle_until <= now` (`SETTLE_MAX_S`) passes without a post-release
  reading (`not reconciled(row, reading_at)`), its estimate stays subtracted AND admission fails closed (`reserve` refuses with
  exit 75, and `plan`/`adjust` unroute `frontier` on that pool and its `shares_pool` peers) until a verified post-release reading
  arrives (`aiuse --available --live`). The reading time is supplied by the caller per row (`reading_at`: an epoch, or a callable
  `row -> epoch | None`, so each pool is judged by ITS OWN reading's capture time, not the payload's); unknown means "not yet
  reconciled". Pruning invariant: a write may prune a `settling` row ONLY when it is BOTH `reconciled(row, reading_at)` AND past
  `settle_until` (never early before `settle_until`, and never on timeout while unreconciled).
* `consumers` are the full agent ids that actually draw on the pool (`reserve --consumer`, `attach` after launch), so one
  coordinator can prove which consumers hold a pool (`ls --pool P --json`).

Locking and storage copy bin/load-watch's agent reservations: an exclusive flock on `<ledger>.lock`, a write to a temp file in the
same directory, fsync, then `os.replace`. Fail closed (the one deliberate difference): a ledger that exists but does not parse or
fails the schema is NEVER treated as empty and never overwritten; every caller gets a `LedgerError` and refuses frontier work.
A ledger that does not exist is empty. Nothing here imports route_agent: the caller supplies the cap, the peer pool names and an
`admit` callback, so the module is testable alone.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = 1
LEDGER_ENV = "ADE_FRONTIER_RESERVATIONS"          # tests and rehearsals; unset = the real path below
DEFAULT_LEDGER_PATH = Path.home() / ".local/state/djbclark-ade/frontier-reservations.json"
DEFAULT_TTL_S = 3 * 3600.0                        # one cross-family review fits; `renew` extends a longer one
MAX_TTL_S = 24 * 3600.0
SETTLE_MAX_S = 30 * 60.0                          # aiuse refreshes every 15 min; past two cycles unreconciled -> fail admission closed
LOCK_WAIT_S = 20.0                                # > default ROUTE_AGENT_PASEO_TIMEOUT (15 s) so a slow census inside _locked does not time out concurrent ledger ops
STATES = ("held", "settling")
MAX_EPOCH = 1e11                                  # year 5138: anything past it is corrupt, not a timestamp
Reading = float | Callable[[dict[str, Any]], float | None] | None


class LedgerError(Exception):
    """The ledger cannot be read, parsed or written: the caller fails closed."""


class Refused(Exception):
    """`reserve` was refused (cap or headroom); `reason` says which."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def ledger_path() -> Path:
    env = (os.environ.get(LEDGER_ENV) or "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_LEDGER_PATH


def _canonical_ledger_path(path: Path | None = None) -> Path:
    """Resolve the single canonical non-symlink, non-hardlinked ledger path `(parent.resolve() / name)` for read, flock,
    and replace.

    Refuses any symlink leaf path, any hardlinked ledger file (`st_nlink > 1`), and any alternate/case-variant file inside
    the production state directory (`DEFAULT_LEDGER_PATH.parent`) when selected via `ADE_FRONTIER_RESERVATIONS`, so
    production claims and locks never split across two files or two locks (Round-4 HIGH-2, CodeRabbit #4817077285/#4817077291)."""
    raw = ledger_path() if path is None else Path(path).expanduser()
    try:
        if raw.is_symlink():
            raise LedgerError(f"refusing symlink frontier ledger path: {raw}")
        canon = raw.parent.resolve() / raw.name
        if canon.is_symlink():
            raise LedgerError(f"refusing symlink frontier ledger path: {canon}")
        if canon.exists() and canon.stat().st_nlink > 1:
            raise LedgerError(f"refusing hardlinked frontier ledger path: {canon}")
        if path is None:
            default_raw = DEFAULT_LEDGER_PATH.expanduser()
            default_canon = default_raw.parent.resolve() / default_raw.name
            if not is_isolated_ledger() and canon != default_canon:
                raise LedgerError(
                    f"refusing alternate frontier ledger path {canon} in production state directory "
                    f"(unset {LEDGER_ENV} or use exact {default_canon} for production, or use an isolated directory for tests)"
                )
    except LedgerError:
        raise
    except OSError as exc:
        raise LedgerError(f"cannot resolve frontier ledger path {raw}: {exc.__class__.__name__}") from exc
    return canon


DEFAULT_PASEO_HOME = Path.home() / ".paseo"


def is_isolated_ledger() -> bool:
    """True only when ADE_FRONTIER_RESERVATIONS is explicitly set to a non-symlink path in a DIFFERENT directory
    from DEFAULT_LEDGER_PATH.parent (never the same directory, APFS case-variant basename, or hardlink; Round-5 HIGH-2)."""
    env = (os.environ.get(LEDGER_ENV) or "").strip()
    if not env:
        return False
    try:
        raw = ledger_path()
        if raw.is_symlink():
            return False
        canon = raw.parent.resolve() / raw.name
        if canon.is_symlink():
            return False
        default_raw = DEFAULT_LEDGER_PATH.expanduser()
        default_parent = default_raw.parent.resolve()
        cand_parent = canon.parent
        # Same directory (case-folded path or filesystem identity) is NEVER treated as an isolated test fixture.
        if cand_parent.as_posix().casefold() == default_parent.as_posix().casefold():
            return False
        if default_parent.exists() and cand_parent.exists() and os.path.samefile(cand_parent, default_parent):
            return False
        default_file = default_parent / default_raw.name
        if default_file.exists() and canon.exists() and os.path.samefile(canon, default_file):
            return False
        return True
    except OSError:
        return False


def resolve_paseo_home(raw: str | Path) -> Path:
    """Expand and lexically resolve `PASEO_HOME` identically to native Paseo (`paseo/packages/server/src/server/paseo-home.ts`):
    only bare `~` and `~/...` expand to `Path.home()`; repeated slashes (`~//.paseo`, `~///.paseo`) stay under `Path.home()`
    (matching Node `path.join`, never Python `Path / '/...'` root-reset); `~user` stays a literal relative path; and lexical
    normalization matches Node `path.resolve` without following symlinks (Round-9 & Round-10 MEDIUM-1)."""
    text = os.fspath(raw)
    if text == "~":
        expanded = os.fspath(Path.home())
    elif text.startswith("~/"):
        expanded = f"{os.fspath(Path.home())}/{text[2:]}"
    else:
        expanded = text
    joined = expanded if expanded.startswith("/") else f"{os.getcwd()}/{expanded}"
    norm = os.path.normpath(joined)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return Path(norm)


def canonical_production_paseo_home() -> str:
    """Canonical path of the local production Paseo home (`~/.paseo`), passed explicitly to production subprocesses."""
    return str(resolve_paseo_home(DEFAULT_PASEO_HOME).resolve())


def production_daemon_error(env: dict[str, str] | os._Environ[str] | None = None) -> str | None:
    """Pin the production frontier boundary end-to-end: when using the production ledger (`not is_isolated_ledger()`),
    refuse any non-default Paseo daemon target or binary override so census, admission, launch, and recovery all consult
    the exact same local production Paseo daemon (`~/.paseo`, Round-5 MEDIUM-3, Round-6 MEDIUM-1 & Round-9 MEDIUM-1).
    Returns an error string or None."""
    if is_isolated_ledger():
        return None
    env_map = os.environ if env is None else env
    if "PASEO_HOME" in env_map:
        raw_home = env_map["PASEO_HOME"]
        if not isinstance(raw_home, str) or not raw_home or raw_home != raw_home.strip():
            return (
                "production frontier ledger refuses empty or whitespace-padded PASEO_HOME "
                "(unset PASEO_HOME or set it to the exact ~/.paseo path)"
            )
        try:
            cand_raw = resolve_paseo_home(raw_home)
            default_raw = resolve_paseo_home(DEFAULT_PASEO_HOME)
            cand_home = cand_raw.resolve()
            default_home = default_raw.resolve()
            same = (
                cand_home == default_home
                or (cand_raw.exists() and default_raw.exists() and os.path.samefile(cand_raw, default_raw))
            )
            if not same:
                return (
                    "production frontier ledger requires default PASEO_HOME (~/.paseo); "
                    "refusing non-default PASEO_HOME override"
                )
        except (OSError, RuntimeError) as exc:
            return f"cannot verify default PASEO_HOME for production frontier ledger: {exc.__class__.__name__}"
    for var in (
        "PASEO_HOST",
        "PASEO_DAEMON_URL",
        "PASEO_TARGET",
        "ADE_WORKER_RUN_PASEO",
        "ADE_PASEO_BIN",
        "ROUTE_AGENT_PASEO",
        "ROUTE_AGENT_PASEO_BIN",
        "ROUTE_AGENT_PASEO_LS_JSON",
    ):
        if var in env_map and env_map[var] != "":
            return (
                f"production frontier ledger refuses {var} override "
                "(census, admission, launch, and recovery must target the local ~/.paseo production daemon; "
                "use an isolated ADE_FRONTIER_RESERVATIONS directory for tests)"
            )
    return None


def _num(x: Any) -> bool:
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:                   # a JSON integer too large for a float (hundreds of digits): not a number we can hold
        return False


def _epoch(x: Any) -> bool:
    return _num(x) and 0 <= x < MAX_EPOCH


def _valid_launch_claim(val: Any) -> bool:
    return val is None or (isinstance(val, str) and bool(val))


def _valid_row(x: Any) -> bool:
    return (isinstance(x, dict)
            and all(isinstance(x.get(k), str) and x[k] for k in ("id", "pool", "holder", "kind"))
            and x.get("state") in STATES
            and all(_epoch(x.get(k)) for k in ("created", "until"))
            and _num(x.get("estimate_pct")) and 0 <= x["estimate_pct"] <= 100
            and isinstance(x.get("consumers"), list) and all(isinstance(c, str) and c for c in x["consumers"])
            and all(isinstance(x.get(k, ""), str) for k in ("repo", "slice"))
            and _valid_launch_claim(x.get("launch_claim"))
            and (x["state"] == "held" or (_epoch(x.get("released_at")) and _epoch(x.get("settle_until")))))


def _valid_watermarks(x: Any) -> dict[str, float] | None:
    if x is None:
        return {}
    if not isinstance(x, dict):
        return None
    out: dict[str, float] = {}
    for k, v in x.items():
        if not isinstance(k, str) or not k or not _epoch(v):
            return None
        out[k] = float(v)
    return out


def read_state(path: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """`(rows, reconciled_watermarks)` from the ledger. Missing file: `([], {})`. Unparsable/invalid/symlink: LedgerError."""
    canon = _canonical_ledger_path(path)
    try:
        fd = os.open(canon, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return [], {}
    except OSError as exc:
        raise LedgerError(f"cannot read {canon}: {exc.__class__.__name__}") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f"cannot read {canon}: {exc.__class__.__name__}") from exc
    path = canon
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise LedgerError(f"{path} is not valid JSON ({exc}); move it aside after checking who holds what") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("r"), list):
        raise LedgerError(f"{path} has no schema {SCHEMA} reservation list")
    bad = [i for i, x in enumerate(data["r"]) if not _valid_row(x)]
    if bad:
        raise LedgerError(f"{path} row(s) {bad} fail the schema")
    ids = [x["id"] for x in data["r"]]
    if len(set(ids)) != len(ids):
        raise LedgerError(f"{path} repeats a reservation id")
    if "reconciled_at" in data:
        if data["reconciled_at"] is None:
            raise LedgerError(f"{path} has an invalid reconciled_at watermark table")
        watermarks = _valid_watermarks(data["reconciled_at"])
    else:
        watermarks = {}
    if watermarks is None:
        raise LedgerError(f"{path} has an invalid reconciled_at watermark table")
    return data["r"], watermarks


def read_rows(path: Path | None = None) -> list[dict[str, Any]]:
    """Every row (expired ones included: the caller prunes). Missing file: []. Anything unparsable: LedgerError."""
    return read_state(path)[0]


def _validate_consumers(consumers: list[str] | None) -> list[str]:
    out = list(consumers or [])
    if any(not isinstance(c, str) or not c for c in out):
        raise ValueError("consumer ids must be non-empty strings")
    return sorted(set(out))


def _write_state(path: Path, rows: list[dict[str, Any]], watermarks: dict[str, float] | None = None) -> None:
    canon = _canonical_ledger_path(path)
    if not all(_valid_row(x) for x in rows):
        raise ValueError("refusing to write invalid reservation row")
    payload: dict[str, Any] = {"schema": SCHEMA, "r": rows}
    if watermarks:
        clean_wm = _valid_watermarks(watermarks)
        if clean_wm is None:
            raise ValueError("refusing to write invalid reconciled_at watermarks")
        payload["reconciled_at"] = clean_wm
    tmp = canon.with_name(f"{canon.name}.tmp{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=1, sort_keys=True))
            fh.flush()
            os.fsync(fh.fileno())
        if canon.is_symlink():
            raise LedgerError(f"refusing symlink frontier ledger path: {canon}")
        os.replace(tmp, canon)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise LedgerError(f"cannot write {canon}: {exc.__class__.__name__}") from exc


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    _write_state(path, rows)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Exclusive flock on `<canonical-ledger>.lock`, waiting at most LOCK_WAIT_S (then LedgerError: fail toward not launching)."""
    canon = _canonical_ledger_path(path)
    lock_path = canon.with_name(canon.name + ".lock")
    try:
        canon.parent.mkdir(parents=True, exist_ok=True)
        if lock_path.is_symlink():
            raise LedgerError(f"refusing symlink frontier ledger lock: {lock_path}")
        fd = os.open(lock_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fh = os.fdopen(fd, "a")
    except OSError as exc:
        raise LedgerError(f"cannot open the ledger lock beside {canon}: {exc.__class__.__name__}") from exc
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise LedgerError(f"ledger lock busy for {LOCK_WAIT_S:g}s ({canon})") from exc
                time.sleep(0.02)
        yield
    finally:
        fh.close()                                  # closing drops the flock


def has_pending_launch_claim(row: dict[str, Any]) -> bool:
    """True when a held row has an unresolved launch in progress (must stay charged across TTL expiry and release)."""
    return row.get("state") == "held" and bool(row.get("launch_claim"))


def is_held(row: dict[str, Any], now: float) -> bool:
    return row["state"] == "held" and (row["until"] > now or bool(row.get("launch_claim")))


def reconciled(row: dict[str, Any], reading_at: Reading) -> bool:
    """Was a quota reading of this row's pool captured after the row's release? (None or a None result: unknown, so no.)"""
    if row.get("state") != "settling":
        return False
    at = reading_at(row) if callable(reading_at) else reading_at
    return at is not None and at >= row["released_at"]


def is_settling(row: dict[str, Any], now: float, reading_at: Reading) -> bool:
    """A released row whose estimate still counts: no verified post-release reading has arrived yet (never dropped on timeout)."""
    if row["state"] != "settling":
        return False
    return not reconciled(row, reading_at)


def is_settling_timed_out(row: dict[str, Any], now: float, reading_at: Reading) -> bool:
    """True when an unreconciled settling row has aged past SETTLE_MAX_S (admission must fail closed on its pool and peers)."""
    return row["state"] == "settling" and row["settle_until"] <= now and not reconciled(row, reading_at)


def timed_out_settling(rows: list[dict[str, Any]], now: float, reading_at: Reading) -> list[dict[str, Any]]:
    """Every unreconciled settling row past `settle_until`."""
    return [x for x in rows if is_settling_timed_out(x, now, reading_at)]


def _keep_on_write(row: dict[str, Any], now: float, reading_at: Reading = None) -> bool:
    """Pruning invariant for writes: keep `held` rows while unexpired OR while a `launch_claim` is pending; drop a `settling`
    row ONLY when BOTH reconciled AND past `settle_until`."""
    if row["state"] == "held":
        return row["until"] > now or bool(row.get("launch_claim"))
    if row["state"] == "settling":
        return row["settle_until"] > now or not reconciled(row, reading_at)
    return False


def _prune_for_write(
    rows: list[dict[str, Any]], watermarks: dict[str, float], now: float, reading_at: Reading = None,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Filter rows for a write and advance per-pool reconciliation watermarks for every pruned settling row."""
    keep: list[dict[str, Any]] = []
    wm = dict(watermarks)
    for x in rows:
        if _keep_on_write(x, now, reading_at):
            keep.append(x)
        elif x["state"] == "settling":
            p = x["pool"]
            wm[p] = max(wm.get(p, 0.0), float(x["released_at"]))
    return keep, wm


def stale_watermarks_for(
    watermarks: dict[str, float], reading_at: Reading, pools: set[str] | frozenset[str] | None = None,
) -> dict[str, float]:
    """Pools whose pruned-release reconciliation watermark is NOT covered by `reading_at` (None or older)."""
    stale: dict[str, float] = {}
    for p, ts in watermarks.items():
        if pools is not None and p not in pools:
            continue
        at = reading_at({"pool": p}) if callable(reading_at) else reading_at
        if at is None or at < ts:
            stale[p] = ts
    return stale


def active(rows: list[dict[str, Any]], now: float, reading_at: Reading = None) -> list[dict[str, Any]]:
    """The rows that still matter: held and unexpired, or settling and unreconciled."""
    return [x for x in rows if is_held(x, now) or is_settling(x, now, reading_at)]


def new_id(now: float) -> str:
    return f"fr-{int(now * 1000):x}-{random.randrange(1 << 24):06x}"


def reserve(*, pool: str, holder: str, peers: set[str] | frozenset[str], cap: int | Callable[[list[dict[str, Any]]], int],
            estimate_pct: float,
            ttl: float = DEFAULT_TTL_S, repo: str = "", slice_: str = "", consumers: list[str] | None = None,
            kind: str = "frontier", admit: Callable[[list[dict[str, Any]]], str | None] | None = None,
            unreserved: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
            now: float | None = None, reading_at: Reading = None,
            path: Path | None = None) -> dict[str, Any]:
    """Atomically take one frontier slot on `pool`. Under the lock: re-read, prune (dropping expired holds and only settling rows
    that are BOTH reconciled AND past `settle_until`, advancing `reconciled_at` watermarks for pruned releases), fail closed if
    any pruned-release watermark on `pool`/peers is not covered by `reading_at` or if any unreconciled settling row on `pool`/peers
    has timed out past `SETTLE_MAX_S`, query `unreserved(keep)` (live Paseo consumers bypassing reserve), refuse when `cap` (or
    more) held reservations + unreserved consumers already sit on `pool` or one of its shared-quota `peers` (`Refused("cap ...")`;
    `cap` may be a callable of the counted rows + unreserved consumers, evaluated inside the lock), refuse when `admit(rows)`
    returns a reason, re-check the settlement deadline against a fresh post-census clock right before committing, else record
    the row and return it. LedgerError: unreadable, unlockable or unwritable ledger, nothing recorded."""
    path = _canonical_ledger_path(path)
    if not holder or not pool:
        raise ValueError("pool and holder are required")
    if not isinstance(kind, str) or not kind:
        raise ValueError("kind must be a non-empty string")
    if not (math.isfinite(ttl) and 0 < ttl <= MAX_TTL_S):
        raise ValueError(f"ttl must be in (0, {MAX_TTL_S:g}] seconds")
    if not (math.isfinite(estimate_pct) and 0 <= estimate_pct <= 100):
        raise ValueError("estimate_pct must be a finite percentage in [0, 100]")
    clean_consumers = _validate_consumers(consumers)
    names = set(peers) | {pool}
    with _locked(path):
        t = time.time() if now is None else now
        raw_rows, raw_wm = read_state(path)
        keep, wm = _prune_for_write(raw_rows, raw_wm, t, reading_at)
        stale_wm = stale_watermarks_for(wm, reading_at, names)
        if stale_wm:
            ps = ", ".join(sorted(stale_wm))
            raise Refused(
                f"quota reading for {ps} predates or cannot verify pruned release reconciliation watermark; "
                "refresh quota via `aiuse --available --live` and retry"
            )
        counted = [x for x in keep if x["state"] == "held" or not reconciled(x, reading_at)]
        stale = [x for x in counted if is_settling_timed_out(x, t, reading_at) and x["pool"] in names]
        if stale:
            ids = ", ".join(x["id"] for x in stale)
            raise Refused(
                f"unreconciled settling reservation(s) timed out past {int(SETTLE_MAX_S)}s on {pool}: {ids}; "
                "refresh quota via `aiuse --available --live` so a post-release reading reconciles them"
            )
        extra = list(unreserved(keep)) if unreserved is not None else []
        extra_pool = [x for x in extra if x.get("pool") in names]
        effective = counted + extra
        limit = cap(effective) if callable(cap) else cap
        held = [x for x in keep if x["state"] == "held" and x["pool"] in names]
        used_slots = len(held) + len(extra_pool)
        if used_slots >= limit:
            who_held = [f"{x['holder']} ({x['repo'] or '-'}/{x['slice'] or '-'})" for x in held]
            if extra_pool:
                who_unres = [f"unreserved:{x['id']} ({x.get('provider') or x.get('pool')})" for x in extra_pool]
                who = ", ".join(who_held + who_unres) or "-"
                raise Refused(
                    f"cap: {used_slots} frontier consumer(s) active on {pool} "
                    f"({len(held)} held reservation(s), {len(extra_pool)} unreserved live agent(s); cap {limit}): {who}"
                )
            who = ", ".join(who_held) or "-"
            raise Refused(f"cap: {len(held)} frontier reservation(s) held on {pool} (cap {limit}): {who}")
        if admit is not None:
            why = admit(effective)
            if why:
                raise Refused(why)
        # Re-check settlement deadlines against a fresh post-census/post-admit clock before committing.
        t_commit = time.time() if now is None else now
        stale_post = [x for x in counted if is_settling_timed_out(x, t_commit, reading_at) and x["pool"] in names]
        if stale_post:
            ids = ", ".join(x["id"] for x in stale_post)
            raise Refused(
                f"unreconciled settling reservation(s) timed out past {int(SETTLE_MAX_S)}s on {pool}: {ids}; "
                "refresh quota via `aiuse --available --live` so a post-release reading reconciles them"
            )
        row = {"id": new_id(t_commit), "kind": kind, "pool": pool, "holder": holder, "repo": repo, "slice": slice_,
               "consumers": clean_consumers, "estimate_pct": float(estimate_pct), "created": t_commit,
               "until": t_commit + ttl, "state": "held"}
        _write_state(path, keep + [row], wm)
        return row


def claim_launch(rid: str, *, claim_token: str, holder: str | None = None,
                 allowed_holders: set[str] | frozenset[str] | None = None,
                 peers: set[str] | frozenset[str] | None = None,
                 now: float | None = None, path: Path | None = None) -> dict[str, Any]:
    """Atomically bind a single owner-authorized launch to active `held` reservation `rid` under the ledger lock.

    Refuses (`Refused`) when `rid` is missing, non-held, expired, held by an unauthorized lead, on a different pool,
    or already claimed/assigned to a launch or consumer. Persists `launch_claim=claim_token` so concurrent or sequential
    launches cannot reuse one reservation slot."""
    if not isinstance(claim_token, str) or not claim_token:
        raise ValueError("claim_token must be a non-empty string")
    path = _canonical_ledger_path(path)
    owners = set(allowed_holders) if allowed_holders is not None else ({holder} if holder else None)
    with _locked(path):
        t = time.time() if now is None else now
        raw_rows, raw_wm = read_state(path)
        keep, wm = _prune_for_write(raw_rows, raw_wm, t)
        idx = next((i for i, x in enumerate(keep) if x["id"] == rid), None)
        if idx is None:
            raw_hit = next((x for x in raw_rows if x["id"] == rid), None)
            if raw_hit is not None and raw_hit["state"] == "held" and raw_hit["until"] <= t:
                raise Refused(f"frontier reservation {rid!r} has expired")
            raise Refused(f"frontier reservation {rid!r} was not found in the ledger")
        row = dict(keep[idx])
        if row["state"] != "held":
            raise Refused(f"frontier reservation {rid!r} is in state {row['state']!r}, not 'held'")
        if row.get("launch_claim") or row["consumers"]:
            raise Refused(
                f"frontier reservation {rid!r} is already claimed/assigned "
                f"(launch_claim={row.get('launch_claim')!r}, consumers={row['consumers']}); reserve a separate slot"
            )
        if row["until"] <= t:
            raise Refused(f"frontier reservation {rid!r} has expired")
        if owners is not None and row["holder"] not in owners:
            raise Refused(f"frontier reservation {rid!r} is held by {row['holder']!r}, not {holder or sorted(owners)!r}")
        if peers is not None and row["pool"] not in peers:
            raise Refused(f"frontier reservation {rid!r} is for pool {row['pool']!r}, not {sorted(peers)}")
        row["launch_claim"] = claim_token
        keep[idx] = row
        _write_state(path, keep, wm)
        return row


def unclaim_launch(rid: str, *, claim_token: str, now: float | None = None, path: Path | None = None) -> bool:
    """Release a pending `launch_claim` ONLY after a definite pre-spawn launch failure (never on uncertain outcome)."""
    path = _canonical_ledger_path(path)
    with _locked(path):
        t = time.time() if now is None else now
        raw_rows, raw_wm = read_state(path)
        keep, wm = _prune_for_write(raw_rows, raw_wm, t)
        changed = False
        for i, x in enumerate(keep):
            if x["id"] == rid and x["state"] == "held" and x.get("launch_claim") == claim_token and not x["consumers"]:
                updated = dict(x)
                updated.pop("launch_claim", None)
                keep[i] = updated
                changed = True
                break
        if changed:
            _write_state(path, keep, wm)
        return changed


def _mutate(rid: str, fn: Callable[[dict[str, Any], float], dict[str, Any] | None], *, now: float | None,
            holder: str | None, path: Path | None, reading_at: Reading = None) -> dict[str, Any] | None:
    """Apply `fn(row, now)` to the active row `rid` under the lock (its result replaces the row; None drops it). Returns the
    resulting row (or the dropped one), None when `rid` is not kept (never recorded or expired/pruned) or `holder` is given and
    is not the row's holder (the optional guard against freeing someone else's slot with a pasted id)."""
    path = _canonical_ledger_path(path)
    with _locked(path):
        t = time.time() if now is None else now
        raw_rows, raw_wm = read_state(path)
        keep, wm = _prune_for_write(raw_rows, raw_wm, t, reading_at)
        out: list[dict[str, Any]] = []
        hit: dict[str, Any] | None = None
        for x in keep:
            if x["id"] == rid and (holder is None or x["holder"] == holder):
                hit = fn(dict(x), t)
                if hit is not None:
                    out.append(hit)
                else:
                    hit = x
            else:
                out.append(x)
        _write_state(path, out, wm)
        return hit


def recover_launch(
    rid: str,
    *,
    holder: str,
    consumer: str | None = None,
    settle: bool = False,
    operator_confirmed: bool = False,
    verify_consumer: Callable[[dict[str, Any], str], str | None] | None = None,
    verify_no_live_claim: Callable[[dict[str, Any]], str | None] | None = None,
    ttl: float | None = None,
    now: float | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Holder-authorized recovery for a stuck pending `launch_claim` (even past original `until`; Round-5 HIGH-1 & Round-4 MEDIUM-3).

    * `consumer=<agent_id>`: requires `verify_consumer(row, consumer)` to prove the agent matches `ade.launch_claim`,
      samples `t_commit` AFTER verification completes, binds `consumers=[consumer]`, clears `launch_claim`, and sets
      `until = max(row["until"], t_commit + (ttl or DEFAULT_TTL_S))` so the recovered hold is never committed already expired.
    * `settle=True`: requires BOTH `operator_confirmed=True` (explicit operator attestation that the launcher has exited
      and cannot still submit, and no creation request is in flight on the daemon, because Paseo CLI lacks a server-side
      create receipt) AND `verify_no_live_claim(row)` proving via live Paseo
      census that no LIVE agent carries `ade.launch_claim=<claim_token>`, samples `t_commit` AFTER verification completes,
      clears `launch_claim`, and transitions the row to `settling` (`released_at = t_commit`, `settle_until = t_commit + SETTLE_MAX_S`)
      so the estimate stays charged until a verified post-release quota reading arrives (NEVER dropped without settling!).
    """
    if not isinstance(holder, str) or not holder.strip():
        raise ValueError("holder is required for launch recovery")
    if bool(consumer) == bool(settle):
        raise ValueError("recover_launch requires exactly one of consumer or settle=True")
    if ttl is not None and not (math.isfinite(ttl) and 0 < ttl <= MAX_TTL_S):
        raise ValueError(f"ttl must be in (0, {MAX_TTL_S:g}] seconds")
    if consumer is not None:
        if verify_consumer is None:
            raise ValueError("verify_consumer callback is required for consumer recovery")
        clean_consumers = _validate_consumers([consumer])
    else:
        clean_consumers = []
        if not operator_confirmed:
            raise Refused(
                "recover --settle requires --operator-confirmed after confirming that the launcher has exited "
                "and cannot still submit, and no creation request is in flight on the daemon "
                "(Paseo CLI has no server-side create receipt, so an empty census alone cannot free an unresolved slot)"
            )
        if verify_no_live_claim is None:
            raise ValueError("verify_no_live_claim callback is required for settle recovery")
    path = _canonical_ledger_path(path)
    with _locked(path):
        t = time.time() if now is None else now
        raw_rows, raw_wm = read_state(path)
        keep, wm = _prune_for_write(raw_rows, raw_wm, t)
        idx = next((i for i, x in enumerate(keep) if x["id"] == rid), None)
        if idx is None:
            raise Refused(f"frontier reservation {rid!r} was not found in the ledger")
        row = dict(keep[idx])
        if row["state"] != "held" or not row.get("launch_claim"):
            raise Refused(f"frontier reservation {rid!r} has no pending launch claim to recover")
        if row["holder"] != holder:
            raise Refused(f"frontier reservation {rid!r} is held by {row['holder']!r}, not {holder!r}")
        if consumer is not None:
            if any(c not in clean_consumers for c in row["consumers"]):
                raise Refused(
                    f"frontier reservation {rid!r} already has competing consumer(s) {row['consumers']}"
                )
            err = verify_consumer(dict(row), clean_consumers[0])
            if err:
                raise Refused(err)
            t_commit = time.time() if now is None else now
            ext = DEFAULT_TTL_S if ttl is None else ttl
            row["consumers"] = sorted(set(row["consumers"]) | set(clean_consumers))
            row.pop("launch_claim", None)
            row["until"] = max(row["until"], t_commit + ext)
            keep[idx] = row
            _write_state(path, keep, wm)
            return row
        if row["consumers"]:
            raise Refused(
                f"frontier reservation {rid!r} already has bound consumer(s) {row['consumers']}; "
                "cannot recover with --settle (use normal `release`)"
            )
        err = verify_no_live_claim(dict(row))
        if err:
            raise Refused(err)
        t_commit = time.time() if now is None else now
        row.pop("launch_claim", None)
        row.update(state="settling", released_at=t_commit, settle_until=t_commit + SETTLE_MAX_S)
        keep[idx] = row
        _write_state(path, keep, wm)
        return row


def release(rid: str, *, unused: bool = False, holder: str | None = None, now: float | None = None,
            reading_at: Reading = None, path: Path | None = None) -> dict[str, Any] | None:
    """The consumer finished: `held` becomes `settling` (the slot frees, the estimate keeps counting until a reading captured
    after now arrives). Releasing a settling row again changes nothing. `unused=True` (the launch never happened, nothing was
    spent) drops a `held` row outright ONLY when it has NO pending `launch_claim` AND NO bound `consumers` (a bound consumer
    must use normal settling `release`; Round-3 HIGH-1); a row already released (`settling`: its consumer ran and spent) is
    left as it is and the result is None, so a mistaken `--unused` cannot hide spend from the estimate. Refuses (`Refused`)
    while a `launch_claim` is pending or when `unused=True` on a row with bound `consumers`. None: no such active reservation."""
    def fn(row: dict[str, Any], t: float) -> dict[str, Any] | None:
        if row["state"] == "held" and row.get("launch_claim"):
            raise Refused(
                f"frontier reservation {rid!r} has a pending launch claim; "
                "cannot release while launch is in progress or unresolved"
            )
        if unused:
            if row["state"] == "held" and row["consumers"]:
                raise Refused(
                    f"frontier reservation {rid!r} already has bound consumer(s) {row['consumers']}; "
                    "cannot release with --unused (use normal `release` so the estimate settles)"
                )
            return None if row["state"] == "held" else row      # a settling row already spent: kept (the caller reports None)
        if row["state"] == "held":
            row.update(state="settling", released_at=t, settle_until=t + SETTLE_MAX_S)
        return row
    got = _mutate(rid, fn, now=now, holder=holder, path=path, reading_at=reading_at)
    return None if unused and got is not None and got["state"] != "held" else got


def renew(rid: str, ttl: float, *, holder: str | None = None, now: float | None = None,
          reading_at: Reading = None, path: Path | None = None) -> dict[str, Any] | None:
    """Push a held row's `until` to now + ttl (never shortening it). None: not an active held reservation."""
    if not (math.isfinite(ttl) and 0 < ttl <= MAX_TTL_S):
        raise ValueError(f"ttl must be in (0, {MAX_TTL_S:g}] seconds")
    def fn(row: dict[str, Any], t: float) -> dict[str, Any] | None:
        if row["state"] == "held":
            row["until"] = max(row["until"], t + ttl)
        return row
    got = _mutate(rid, fn, now=now, holder=holder, path=path, reading_at=reading_at)
    return got if got is not None and got["state"] == "held" else None


def attach(rid: str, consumers: list[str], *, holder: str | None = None, claim_token: str | None = None,
           now: float | None = None, reading_at: Reading = None,
           path: Path | None = None) -> dict[str, Any] | None:
    """Record the consumer agent id(s) on an active `held` reservation once they exist.

    Requires `state == "held"` and an unexpired TTL (`until > now`; a released `settling` or expired row is refused so
    post-release/post-expiry attachment cannot report covered).
    * Tokenless attach (`claim_token is None`) is refused whenever `row.get("launch_claim")` is set, preventing manual
      attach from racing or competing with a pending automatic launch claim.
    * Token-authenticated attach (`claim_token is not None`, from `claim_launch`) requires `row["launch_claim"] == claim_token`,
      requires no competing consumers already bound to the row, binds the authenticated consumer(s), and clears `launch_claim`
      atomically under the ledger lock.
    Returns None when refused or not found."""
    clean_consumers = _validate_consumers(consumers)
    attached_ok = {"ok": False}

    def fn(row: dict[str, Any], t: float) -> dict[str, Any] | None:
        if row["state"] != "held" or row["until"] <= t:
            return row
        pending = row.get("launch_claim")
        if claim_token is None:
            if pending:
                return row
        else:
            if pending != claim_token:
                return row
            if any(c not in clean_consumers for c in row["consumers"]):
                return row
            row.pop("launch_claim", None)
        row["consumers"] = sorted(set(row["consumers"]) | set(clean_consumers))
        attached_ok["ok"] = True
        return row

    got = _mutate(rid, fn, now=now, holder=holder, path=path, reading_at=reading_at)
    return got if attached_ok["ok"] else None


@dataclass
class View:
    """What a reader (plan, ls) sees: the active rows, any stale pruned-release watermarks, or the error."""
    rows: list[dict[str, Any]]
    error: str | None = None
    stale_watermarks: dict[str, float] = field(default_factory=dict)


def view(*, now: float | None = None, reading_at: Reading = None, path: Path | None = None) -> View:
    """An unlocked read (writers replace the file atomically, so a reader sees one whole version). Never raises."""
    t = time.time() if now is None else now
    try:
        rows, wm = read_state(path)
        return View(active(rows, t, reading_at), None, stale_watermarks_for(wm, reading_at))
    except LedgerError as exc:
        return View([], str(exc))


def unsettled(rows: list[dict[str, Any]], now: float, reading_at: Reading) -> bool:
    """Is some released row still waiting for a reading captured after its release? (`plan` then re-reads fresh quota.)"""
    return any(is_settling(x, now, reading_at) for x in rows)
