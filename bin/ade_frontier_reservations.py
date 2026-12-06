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
  arrives (refreshed reconciliation: the next plan re-reads fresh quota instead of trusting the estimate) or `SETTLE_MAX_S`
  passes. The reading time is supplied by the caller per row (`reading_at`: an epoch, or a callable `row -> epoch | None`, so
  each pool is judged by ITS OWN reading's capture time, not the payload's); unknown means "not yet reconciled". Readers apply
  reconciliation; a write never prunes a settling row early, only `settle_until` does.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = 1
LEDGER_ENV = "ADE_FRONTIER_RESERVATIONS"          # tests and rehearsals; unset = the real path below
DEFAULT_TTL_S = 3 * 3600.0                        # one cross-family review fits; `renew` extends a longer one
MAX_TTL_S = 24 * 3600.0
SETTLE_MAX_S = 30 * 60.0                          # aiuse refreshes every 15 min; give it two cycles, then stop trusting the estimate
LOCK_WAIT_S = 10.0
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
    env = os.environ.get(LEDGER_ENV)
    if env:
        return Path(env)
    return Path.home() / ".local/state/djbclark-ade/frontier-reservations.json"


def _num(x: Any) -> bool:
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:                   # a JSON integer too large for a float (hundreds of digits): not a number we can hold
        return False


def _epoch(x: Any) -> bool:
    return _num(x) and 0 <= x < MAX_EPOCH


def _valid_row(x: Any) -> bool:
    return (isinstance(x, dict)
            and all(isinstance(x.get(k), str) and x[k] for k in ("id", "pool", "holder", "kind"))
            and x.get("state") in STATES
            and all(_epoch(x.get(k)) for k in ("created", "until"))
            and _num(x.get("estimate_pct")) and 0 <= x["estimate_pct"] <= 100
            and isinstance(x.get("consumers"), list) and all(isinstance(c, str) and c for c in x["consumers"])
            and all(isinstance(x.get(k, ""), str) for k in ("repo", "slice"))
            and (x["state"] == "held" or (_epoch(x.get("released_at")) and _epoch(x.get("settle_until")))))


def read_rows(path: Path | None = None) -> list[dict[str, Any]]:
    """Every row (expired ones included: the caller prunes). Missing file: []. Anything unparsable: LedgerError."""
    path = path or ledger_path()
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise LedgerError(f"cannot read {path}: {exc.__class__.__name__}") from exc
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
    return data["r"]


def _validate_consumers(consumers: list[str] | None) -> list[str]:
    out = list(consumers or [])
    if any(not isinstance(c, str) or not c for c in out):
        raise ValueError("consumer ids must be non-empty strings")
    return sorted(set(out))


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    if not all(_valid_row(x) for x in rows):
        raise ValueError("refusing to write invalid reservation row")
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    try:
        with open(tmp, "w") as fh:
            fh.write(json.dumps({"schema": SCHEMA, "r": rows}, indent=1, sort_keys=True))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise LedgerError(f"cannot write {path}: {exc.__class__.__name__}") from exc


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Exclusive flock on `<ledger>.lock`, waiting at most LOCK_WAIT_S (then LedgerError: fail toward not launching)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path.with_name(path.name + ".lock"), "a")
    except OSError as exc:
        raise LedgerError(f"cannot open the ledger lock beside {path}: {exc.__class__.__name__}") from exc
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise LedgerError(f"ledger lock busy for {LOCK_WAIT_S:g}s ({path})") from exc
                time.sleep(0.02)
        yield
    finally:
        fh.close()                                  # closing drops the flock


def is_held(row: dict[str, Any], now: float) -> bool:
    return row["state"] == "held" and row["until"] > now


def reconciled(row: dict[str, Any], reading_at: Reading) -> bool:
    """Was a quota reading of this row's pool captured after the row's release? (None or a None result: unknown, so no.)"""
    at = reading_at(row) if callable(reading_at) else reading_at
    return at is not None and at >= row["released_at"]


def is_settling(row: dict[str, Any], now: float, reading_at: Reading) -> bool:
    """A released row whose estimate still counts: not yet past SETTLE_MAX_S and no reading captured after the release."""
    if row["state"] != "settling" or row["settle_until"] <= now:
        return False
    return not reconciled(row, reading_at)


def active(rows: list[dict[str, Any]], now: float, reading_at: Reading = None) -> list[dict[str, Any]]:
    """The rows that still matter: held and unexpired, or settling and unreconciled."""
    return [x for x in rows if is_held(x, now) or is_settling(x, now, reading_at)]


def new_id(now: float) -> str:
    return f"fr-{int(now * 1000):x}-{random.randrange(1 << 24):06x}"


def reserve(*, pool: str, holder: str, peers: set[str] | frozenset[str], cap: int | Callable[[list[dict[str, Any]]], int],
            estimate_pct: float,
            ttl: float = DEFAULT_TTL_S, repo: str = "", slice_: str = "", consumers: list[str] | None = None,
            kind: str = "frontier", admit: Callable[[list[dict[str, Any]]], str | None] | None = None,
            now: float | None = None, reading_at: Reading = None,
            path: Path | None = None) -> dict[str, Any]:
    """Atomically take one frontier slot on `pool`. Under the lock: re-read, prune, refuse when `cap` (or more) held rows already sit
    on `pool` or one of its shared-quota `peers` (`Refused("cap ...")`; `cap` may be a callable of the counted rows, evaluated
    inside the lock), refuse when `admit(rows)` returns a reason (the headroom check; `rows` are the held and the UNRECONCILED
    settling reservations), else record the row and return it. LedgerError: unreadable,
    unlockable or unwritable ledger, nothing recorded. At most `cap` of N racing callers win (fewer if headroom checks refuse
    callers before the cap is reached): the check and the write share the lock."""
    path = path or ledger_path()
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
        keep = active(read_rows(path), t)                      # a write prunes by expiry only, never by reconciliation
        counted = [x for x in keep if x["state"] == "held" or not reconciled(x, reading_at)]
        limit = cap(counted) if callable(cap) else cap
        held = [x for x in keep if x["state"] == "held" and x["pool"] in names]
        if len(held) >= limit:
            who = ", ".join(f"{x['holder']} ({x['repo'] or '-'}/{x['slice'] or '-'})" for x in held) or "-"
            raise Refused(f"cap: {len(held)} frontier reservation(s) held on {pool} (cap {limit}): {who}")
        if admit is not None:
            why = admit(counted)
            if why:
                raise Refused(why)
        row = {"id": new_id(t), "kind": kind, "pool": pool, "holder": holder, "repo": repo, "slice": slice_,
               "consumers": clean_consumers, "estimate_pct": float(estimate_pct), "created": t,
               "until": t + ttl, "state": "held"}
        _write_rows(path, keep + [row])
        return row


def _mutate(rid: str, fn: Callable[[dict[str, Any], float], dict[str, Any] | None], *, now: float | None,
            holder: str | None, path: Path | None) -> dict[str, Any] | None:
    """Apply `fn(row, now)` to the active row `rid` under the lock (its result replaces the row; None drops it). Returns the
    resulting row (or the dropped one), None when `rid` is not active (never recorded or expired) or `holder` is given and is not
    the row's holder (the optional guard against freeing someone else's slot with a pasted id)."""
    path = path or ledger_path()
    with _locked(path):
        t = time.time() if now is None else now
        keep = active(read_rows(path), t)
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
        _write_rows(path, out)
        return hit


def release(rid: str, *, unused: bool = False, holder: str | None = None, now: float | None = None,
            path: Path | None = None) -> dict[str, Any] | None:
    """The consumer finished: `held` becomes `settling` (the slot frees, the estimate keeps counting until a reading captured
    after now arrives). Releasing a settling row again changes nothing. `unused=True` (the launch never happened, nothing was
    spent) drops a `held` row outright; a row already released (`settling`: its consumer ran and spent) is left as it is and the
    result is None, so a mistaken `--unused` cannot hide spend from the estimate. None: no such active reservation."""
    def fn(row: dict[str, Any], t: float) -> dict[str, Any] | None:
        if unused:
            return None if row["state"] == "held" else row      # a settling row already spent: kept (the caller reports None)
        if row["state"] == "held":
            row.update(state="settling", released_at=t, settle_until=t + SETTLE_MAX_S)
        return row
    got = _mutate(rid, fn, now=now, holder=holder, path=path)
    return None if unused and got is not None and got["state"] != "held" else got


def renew(rid: str, ttl: float, *, holder: str | None = None, now: float | None = None,
          path: Path | None = None) -> dict[str, Any] | None:
    """Push a held row's `until` to now + ttl (never shortening it). None: not an active held reservation."""
    if not (math.isfinite(ttl) and 0 < ttl <= MAX_TTL_S):
        raise ValueError(f"ttl must be in (0, {MAX_TTL_S:g}] seconds")
    def fn(row: dict[str, Any], t: float) -> dict[str, Any] | None:
        if row["state"] == "held":
            row["until"] = max(row["until"], t + ttl)
        return row
    got = _mutate(rid, fn, now=now, holder=holder, path=path)
    return got if got is not None and got["state"] == "held" else None


def attach(rid: str, consumers: list[str], *, holder: str | None = None, now: float | None = None,
           path: Path | None = None) -> dict[str, Any] | None:
    """Record the consumer agent id(s) once they exist (the launch comes after the reservation). None: not active."""
    clean_consumers = _validate_consumers(consumers)
    def fn(row: dict[str, Any], t: float) -> dict[str, Any] | None:
        row["consumers"] = sorted(set(row["consumers"]) | set(clean_consumers))
        return row
    return _mutate(rid, fn, now=now, holder=holder, path=path)


@dataclass
class View:
    """What a reader (plan, ls) sees: the active rows, or the error that makes frontier planning fail closed."""
    rows: list[dict[str, Any]]
    error: str | None = None


def view(*, now: float | None = None, reading_at: Reading = None, path: Path | None = None) -> View:
    """An unlocked read (writers replace the file atomically, so a reader sees one whole version). Never raises."""
    t = time.time() if now is None else now
    try:
        return View(active(read_rows(path), t, reading_at))
    except LedgerError as exc:
        return View([], str(exc))


def unsettled(rows: list[dict[str, Any]], now: float, reading_at: Reading) -> bool:
    """Is some released row still waiting for a reading captured after its release? (`plan` then re-reads fresh quota.)"""
    return any(is_settling(x, now, reading_at) for x in rows)
