"""Repo-keyed lead lookup and live candidate discovery (Carried #106 and #107, 2026-11-26).

`ade-self-session finish` and `ade-self-session link` write a repo-keyed lead record under
`${ADE_REPO_LEADS_DIR:-${ADE_SELF_SESSION_STATE:-~/.local/state/djbclark-ade/self-session}/repo-leads}/<repo>.json`.
Operators can also set one directly with `bin/ade-lead-of set REPO AGENT_ID`.

Resolution order (`resolve_repo_lead`):
  1. Authoritative repo-keyed record for this `PASEO_HOME`, followed through `ade_lead_succession`
     (completed chain + fresh live acknowledged hop) and confirmed `Archived: false` via Paseo ->
     `verified: true`.
  2. If no live verified record exists (absent, stale/archived, or unknown to Paseo), discover live
     (`Archived: false`, non-worker) candidate leads for `REPO` via structured metadata (`ade.repo`
     + lead labels, registered `LEAD` window in `ade_ws_names`, or a lead label + repo cwd). Every fallback result carries
     `verified: false` and is NEVER used as an automatic send redirect.

Exit codes for `bin/ade-lead-of`:
  0  resolved a verified live lead (or a single unverified fallback when `--allow-unverified` is set)
  1  no lead found or multiple ambiguous candidates
  2  invalid usage or repo/UUID validation failure
  3  unverified fallback guess (single candidate or Paseo unavailable to confirm a recorded lead)
  4  `check` only: a recorded repo lead is stale (archived, or gone from Paseo, with no live successor)

Stale records (2026-12-05): `ade-self-session finish` never overwrites another chain's live lead, but a recorded
lead that is archived with no live successor is dead. `assess_repo_lead` classes a record (`live`, `stale`,
`missing`, `unknown`, `error`); `advance_repo_lead(..., takeover_of=DEAD)` lets `finish` replace exactly that
dead lead (compare-and-swap under the per-repo lock); `ade-lead-of check [--notify]` reports stale records
read-only (and, with `--notify`, pings once per stale record) so a watcher sees the drift without any finish.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import Any, Callable, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_lead_succession as succ  # noqa: E402
import ade_paseo_client as paseo_client  # noqa: E402
import ade_ws_names as ws_names  # noqa: E402

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
UUID_RE = succ.UUID_RE
REPO_LEADS_ENV = "ADE_REPO_LEADS_DIR"
MAX_RECORD_BYTES = 65536

EXIT_OK = 0
EXIT_NOT_FOUND = 1
EXIT_USAGE = 2
EXIT_UNVERIFIED = 3
EXIT_STALE = 4



def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or repo in (".", ".."):
        raise ValueError(f"invalid repo name {repo!r} (expected [A-Za-z0-9][A-Za-z0-9._-]*)")
    return repo


def default_repo_leads_dir(state_dir: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    e = _env(env)
    override = e.get(REPO_LEADS_ENV)
    if override:
        return Path(override)
    base = state_dir if state_dir is not None else succ.default_state_dir(e)
    return Path(base) / "repo-leads"


def repo_record_path(
    repo: str,
    *,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    clean = validate_repo(repo)
    base = Path(repo_leads_dir) if repo_leads_dir is not None else default_repo_leads_dir(state_dir, env)
    return base / f"{clean}.json"


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o022):
                return None
            raw = os.read(fd, MAX_RECORD_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > MAX_RECORD_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise OSError(f"refusing to overwrite symlink {path}")
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_repo_lead(
    repo: str,
    *,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Read and validate the durable repo-keyed lead record for `repo` on `home`, else None."""
    try:
        clean = validate_repo(repo)
    except ValueError:
        return None
    path = repo_record_path(clean, repo_leads_dir=repo_leads_dir, state_dir=state_dir, env=env)
    rec = _read_regular_json(path)
    if not rec:
        return None
    if rec.get("kind") != "repo-lead" or rec.get("repo") != clean:
        return None
    lead = rec.get("lead")
    raw_home = rec.get("home")
    if not isinstance(lead, str) or not UUID_RE.fullmatch(lead):
        return None
    if not isinstance(raw_home, str) or not os.path.isabs(raw_home):
        return None
    expected_home = home if home is not None else succ.default_home(_env(env))
    try:
        if Path(raw_home).resolve() != Path(expected_home).resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return rec


@contextmanager
def _repo_lead_lock(
    clean_repo: str,
    *,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
):
    """Acquire an exclusive per-repo flock without following symlinks on the store dir or lock file."""
    path = repo_record_path(clean_repo, repo_leads_dir=repo_leads_dir, state_dir=state_dir, env=env)
    parent = path.parent
    if not parent.exists() and not parent.is_symlink():
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    dir_fd = os.open(
        str(parent),
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC,
    )
    lock_fd = -1
    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != os.geteuid() or (dir_st.st_mode & 0o022):
            raise OSError(f"repo-leads directory invalid, writable by others, or not owned by caller: {parent}")
        lock_name = f".{clean_repo}.lock"
        lock_fd = os.open(
            lock_name,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        lock_st = os.fstat(lock_fd)
        if not stat.S_ISREG(lock_st.st_mode) or lock_st.st_uid != os.geteuid() or (lock_st.st_mode & 0o022):
            raise OSError(f"lock path invalid, writable by others, or not owned by caller: {parent / lock_name}")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        if lock_fd >= 0:
            os.close(lock_fd)
        os.close(dir_fd)


def _write_repo_lead_unlocked(
    clean: str,
    lead: str,
    *,
    source: str = "manual",
    predecessor: str | None = None,
    cwd: str | None = None,
    replaced_lead: str | None = None,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    resolved_home = str((home if home is not None else succ.default_home(_env(env))).resolve())
    record: dict[str, Any] = {
        "schema_version": 1,
        "kind": "repo-lead",
        "repo": clean,
        "lead": lead,
        "home": resolved_home,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": str(source or "manual"),
        "predecessor": predecessor,
        "cwd": str(cwd) if cwd else None,
    }
    if replaced_lead:
        record["replaced_lead"] = replaced_lead
    path = repo_record_path(clean, repo_leads_dir=repo_leads_dir, state_dir=state_dir, env=env)
    _write_atomic(path, (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return record


def write_repo_lead(
    repo: str,
    lead: str,
    *,
    source: str = "manual",
    predecessor: str | None = None,
    cwd: str | None = None,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Atomically write `<repo_leads_dir>/<repo>.json` (0700 dir, 0600 file) under the per-repo lock."""
    clean = validate_repo(repo)
    if not isinstance(lead, str) or not UUID_RE.fullmatch(lead):
        raise ValueError(f"lead must be a full lowercase UUID (got {lead!r})")
    if predecessor is not None and (not isinstance(predecessor, str) or not UUID_RE.fullmatch(predecessor)):
        raise ValueError(f"predecessor must be a full lowercase UUID (got {predecessor!r})")
    with _repo_lead_lock(clean, repo_leads_dir=repo_leads_dir, state_dir=state_dir, env=env):
        return _write_repo_lead_unlocked(
            clean,
            lead,
            source=source,
            predecessor=predecessor,
            cwd=cwd,
            repo_leads_dir=repo_leads_dir,
            state_dir=state_dir,
            home=home,
            env=env,
        )


def advance_repo_lead(
    repo: str,
    lead: str,
    *,
    predecessor: str | None = None,
    source: str = "finish",
    cwd: str | None = None,
    force: bool = False,
    takeover_of: str | None = None,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically advance `<repo_leads_dir>/<repo>.json` under the shared per-repo flock.

    When `force` is False (the default for `ade-self-session finish` and auto-inferred `link`),
    writes only if no valid record exists for this `PASEO_HOME`, or if the existing record's
    `lead` is `predecessor` (normal chain advance) or already `lead` (idempotent re-run).
    Otherwise returns `(False, existing_record)` without overwriting another chain's repo lead.

    `takeover_of` is a compare-and-swap for a lead the caller has already proven dead
    (`assess_repo_lead` state `stale`): when the record on disk, re-read under the lock, still names
    exactly that lead, it is replaced and the dead id is kept as `replaced_lead`. A record that changed
    in the meantime is left alone. The caller owns the liveness proof; this function only makes the swap atomic.
    """
    clean = validate_repo(repo)
    if not isinstance(lead, str) or not UUID_RE.fullmatch(lead):
        raise ValueError(f"lead must be a full lowercase UUID (got {lead!r})")
    if predecessor is not None and (not isinstance(predecessor, str) or not UUID_RE.fullmatch(predecessor)):
        raise ValueError(f"predecessor must be a full lowercase UUID (got {predecessor!r})")
    if takeover_of is not None and (not isinstance(takeover_of, str) or not UUID_RE.fullmatch(takeover_of)):
        raise ValueError(f"takeover_of must be a full lowercase UUID (got {takeover_of!r})")
    replaced: str | None = None
    with _repo_lead_lock(clean, repo_leads_dir=repo_leads_dir, state_dir=state_dir, env=env):
        if not force:
            existing = read_repo_lead(
                clean,
                repo_leads_dir=repo_leads_dir,
                state_dir=state_dir,
                home=home,
                env=env,
            )
            if existing is not None:
                allowed = {lead}
                if predecessor is not None:
                    allowed.add(predecessor)
                if existing.get("lead") not in allowed:
                    if takeover_of is None or existing.get("lead") != takeover_of:
                        return False, existing
                    replaced = takeover_of
                elif (takeover_of is None and existing.get("lead") == lead
                        and existing.get("source") == "finish-stale-takeover"
                        and isinstance(existing.get("replaced_lead"), str) and UUID_RE.fullmatch(existing["replaced_lead"])
                        and source == "finish"):
                    # an idempotent re-run of the finish that took over keeps the takeover audit on the durable record
                    source = "finish-stale-takeover"
                    replaced = existing["replaced_lead"]
        written = _write_repo_lead_unlocked(
            clean,
            lead,
            source=source,
            predecessor=predecessor,
            cwd=cwd,
            replaced_lead=replaced,
            repo_leads_dir=repo_leads_dir,
            state_dir=state_dir,
            home=home,
            env=env,
        )
        return True, written


def list_repo_leads(
    *,
    repo_leads_dir: Path | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    base = Path(repo_leads_dir) if repo_leads_dir is not None else default_repo_leads_dir(state_dir, env)
    try:
        names = sorted(p.name for p in base.iterdir())
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for name in names:
        if not name.endswith(".json"):
            continue
        repo = name[:-5]
        rec = read_repo_lead(repo, repo_leads_dir=base, state_dir=state_dir, home=home, env=env)
        if rec is not None:
            out.append(rec)
    return out


def _clean_cwd_repo(cwd: Any) -> str | None:
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    expanded = os.path.expanduser(cwd.strip())
    if not os.path.isabs(expanded):
        return None
    try:
        real = os.path.realpath(expanded)
        home_real = os.path.realpath(str(Path.home()))
    except OSError:
        return None
    if real in ("/", home_real):
        return None
    name = ws_names.repo_of(real)
    if not name or not REPO_RE.fullmatch(name):
        return None
    return name


def infer_repo_from_agent(record: Mapping[str, Any] | None, *, allow_title_fallback: bool = False) -> str | None:
    """Derive a repo from structured labels or cwd. The old flag is accepted for callers."""
    if not isinstance(record, Mapping):
        return None
    labels = record.get("Labels") if isinstance(record.get("Labels"), Mapping) else record.get("labels")
    if isinstance(labels, Mapping):
        labelled = labels.get("ade.repo")
        if isinstance(labelled, str) and REPO_RE.fullmatch(labelled):
            return labelled
    cwd = record.get("Cwd") if isinstance(record.get("Cwd"), str) else record.get("cwd")
    from_cwd = _clean_cwd_repo(cwd)
    if from_cwd:
        return from_cwd
    return None


def _is_worker_row(row: Mapping[str, Any]) -> bool:
    labels = row.get("labels") if isinstance(row.get("labels"), Mapping) else row.get("Labels")
    labels = labels if isinstance(labels, Mapping) else {}
    if (labels.get("ade.lead") or labels.get("slice") or labels.get("ade.retired")
            or labels.get("baton-writer") or labels.get("ade.internal")
            or labels.get(paseo_client.PARENT_AGENT_ID_LABEL)):
        return True
    if row.get("background") is True or row.get("internal") is True:
        return True
    box = labels.get("ade.box")
    if isinstance(box, str) and box and box != "LEAD":
        return True
    role = labels.get("ade.role")
    if ws_names.is_watcher_role(role):
        return True
    if row.get("parentAgentId") or row.get("ParentAgentId"):
        return True
    return False


def _is_archived_row(row: Mapping[str, Any]) -> bool:
    if row.get("archived") is True or row.get("Archived") is True:
        return True
    if row.get("archivedAt") or row.get("ArchivedAt"):
        return True
    return False


def format_designation(
    agent_id: str,
    *,
    workspace_id: str | None = None,
    window: str | None = None,
    tab: str | None = None,
) -> str:
    """Format an agent reference per 2026-11-25/26 operator rulings: `<7-char> (<full-UUID>)` + workspace/window/tab."""
    base = f"{agent_id[:7]} ({agent_id})"
    parts: list[str] = []
    if workspace_id:
        parts.append(f"workspace {workspace_id}")
    if window:
        parts.append(f"window {window!r}")
    if tab:
        parts.append(f"tab {tab!r}")
    return f"{base} [{', '.join(parts)}]" if parts else base


def discover_live_candidates(
    repo: str,
    *,
    list_agents: Callable[[], list[dict[str, Any]]],
    list_workspaces: Callable[[], list[dict[str, Any]]] | None = None,
    ws_state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    exclude: set[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Find live (`Archived: false`, non-worker) candidate leads for `repo`. Every result is a heuristic (`verified: false`)."""
    clean = validate_repo(repo)
    excluded = set(exclude)
    try:
        rows = list_agents()
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(rows, list):
        return []

    ws_by_id: dict[str, dict[str, Any]] = {}
    if list_workspaces is not None:
        try:
            ws_rows = list_workspaces()
            if isinstance(ws_rows, list):
                for w in ws_rows:
                    if isinstance(w, dict) and isinstance(w.get("workspaceId"), str):
                        ws_by_id[w["workspaceId"]] = w
        except Exception:  # noqa: BLE001
            pass

    eff_ws_state_dir = ws_state_dir
    if eff_ws_state_dir is None:
        raw_ws_dir = _env(env).get("ADE_WORKER_RUN_STATE")
        if isinstance(raw_ws_dir, str) and raw_ws_dir.strip():
            eff_ws_state_dir = Path(raw_ws_dir)

    reg: dict[str, dict[str, Any]] = {}
    registered_lead_ws: set[str] = set()
    try:
        loaded = ws_names.all_registered_windows(eff_ws_state_dir)
        if isinstance(loaded, dict):
            reg = loaded
            for wks_id, entry in reg.items():
                if isinstance(entry, dict) and entry.get("box") == "LEAD" and entry.get("repo") == clean:
                    registered_lead_ws.add(wks_id)
    except Exception:  # noqa: BLE001
        pass

    scored: list[tuple[int, str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        aid = row.get("id") or row.get("Id")
        if not isinstance(aid, str) or not UUID_RE.fullmatch(aid) or aid in excluded or aid in seen_ids:
            continue
        raw_ws_id = row.get("workspaceId") if isinstance(row.get("workspaceId"), str) else row.get("WorkspaceId")
        ws_id = raw_ws_id if isinstance(raw_ws_id, str) else None
        is_reg_lead = bool(ws_id and ws_id in registered_lead_ws)
        if _is_archived_row(row) or _is_worker_row(row):
            continue
        labels = row.get("labels") if isinstance(row.get("labels"), Mapping) else row.get("Labels")
        labels = labels if isinstance(labels, Mapping) else {}
        ws_row = ws_by_id.get(ws_id or "", {})
        raw_ws_name = ws_row.get("name") if isinstance(ws_row.get("name"), str) else ws_row.get("title")
        ws_name = raw_ws_name if isinstance(raw_ws_name, str) and raw_ws_name.strip() else None
        tab = str(row.get("title") or row.get("name") or row.get("Name") or "").strip() or None
        cwd = row.get("cwd") if isinstance(row.get("cwd"), str) else row.get("Cwd")
        cwd_repo = _clean_cwd_repo(cwd)

        reg_entry = reg.get(ws_id) if ws_id else None
        reg_non_lead = bool(
            isinstance(reg_entry, dict)
            and (
                reg_entry.get("box") in ("WORKER", "OTHER")
                or (isinstance(reg_entry.get("repo"), str) and reg_entry["repo"] and reg_entry["repo"] != clean)
            )
        )

        if reg_non_lead:
            continue

        has_lead_label = labels.get("ade.box") == "LEAD" or labels.get("ade.role") or labels.get("ade.chain")
        if labels.get("ade.repo") == clean and has_lead_label:
            tier, reason = 1, "label:ade.repo"
        elif is_reg_lead:
            tier, reason = 2, "registry:lead-window"
        elif cwd_repo == clean and has_lead_label and not labels.get("ade.repo"):
            tier, reason = 3, "chain+cwd"
        else:
            continue
        seen_ids.add(aid)
        scored.append((
            tier,
            aid,
            {
                "id": aid,
                "short_id": aid[:7],
                "reason": reason,
                "workspace_id": ws_id,
                "window": ws_name,
                "tab": tab,
                "cwd": cwd if isinstance(cwd, str) else None,
                "status": str(row.get("status") or row.get("Status") or ""),
            },
        ))
    scored.sort(key=lambda item: (item[0], item[1]))
    if not scored:
        return []
    # Return all candidates in the highest-confidence tier.
    best_tier = scored[0][0]
    return [item[2] for item in scored if item[0] == best_tier]


def live_rivals_in_repo(
    repo: str,
    rows: Any,
    *,
    exclude: set[str] | tuple[str, ...] = (),
) -> list[str]:
    """Ids of every live, non-worker, top-level agent in `rows` whose `ade.repo` label or cwd names `repo`.

    Unlike `discover_live_candidates`, no lead label, registered window or `ade.chain` is needed: a fresh lead that has
    never handed off carries none of them, yet it is exactly the live lead a takeover must not displace (adversary M1,
    2026-12-05). A `background` row still counts (this guard fails closed; `_is_worker_row` would drop it). Not a
    candidate finder: nothing here proposes a successor, it only says "someone else lives here"."""
    clean = validate_repo(repo)
    excluded = set(exclude)
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        aid = row.get("id") or row.get("Id")
        if not isinstance(aid, str) or not UUID_RE.fullmatch(aid) or aid in excluded or aid in out:
            continue
        if _is_archived_row(row):
            continue
        if _is_worker_row({k: v for k, v in row.items() if k != "background"}):
            continue
        if infer_repo_from_agent(row) == clean:
            out.append(aid)
    return out


def _follow_live_acknowledged(
    current: str,
    inspect: Callable[[str], dict[str, Any]],
    state_dir: Path | None,
    home: Path | None,
) -> str:
    seen = {current}
    while True:
        nxt = succ.successor_of(current, state_dir, home, statuses=succ.ACKNOWLEDGED)
        if nxt is None:
            return current
        try:
            rec = inspect(nxt)
        except Exception:  # noqa: BLE001
            return current
        if not isinstance(rec, dict) or rec.get("Archived") is not False:
            return current
        end = succ.effective_lead(nxt, state_dir, home)
        if end != nxt:
            try:
                end_rec = inspect(end)
            except Exception:  # noqa: BLE001
                return current
            if not isinstance(end_rec, dict) or end_rec.get("Archived") is not False:
                return current
        if end in seen:
            raise succ.SuccessionError(f"lead succession from {current} is cyclic")
        seen.update((nxt, end))
        current = end


def resolve_repo_lead(
    repo: str,
    *,
    inspect: Callable[[str], dict[str, Any]],
    list_agents: Callable[[], list[dict[str, Any]]],
    list_workspaces: Callable[[], list[dict[str, Any]]] | None = None,
    state_dir: Path | None = None,
    repo_leads_dir: Path | None = None,
    home: Path | None = None,
    ws_state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    exclude: set[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Resolve the current lead of `repo`: authoritative repo-keyed record first (`verified: true`), else live fallback (`verified: false`)."""
    clean = validate_repo(repo)
    e = _env(env)
    sdir = state_dir if state_dir is not None else succ.default_state_dir(e)
    phome = home if home is not None else succ.default_home(e)
    rdir = repo_leads_dir if repo_leads_dir is not None else default_repo_leads_dir(sdir, e)

    rec = read_repo_lead(clean, repo_leads_dir=rdir, state_dir=sdir, home=phome, env=e)
    stale_record: str | None = None
    if rec is not None:
        recorded_id = rec["lead"]
        try:
            resolved = succ.effective_lead(recorded_id, sdir, phome)
            resolved = _follow_live_acknowledged(resolved, inspect, sdir, phome)
        except succ.SuccessionError as exc:
            return {
                "repo": clean,
                "lead": None,
                "short_id": None,
                "verified": False,
                "source": "error",
                "reason": str(exc),
                "stale_record": recorded_id,
                "candidates": [],
            }
        try:
            info = inspect(resolved)
        except LookupError:
            stale_record = resolved
            info = None
        except Exception:  # noqa: BLE001 - Paseo unavailable: cannot confirm recorded lead is live
            return {
                "repo": clean,
                "lead": resolved,
                "short_id": resolved[:7],
                "verified": False,
                "source": "record-unconfirmed",
                "reason": "paseo unavailable to confirm recorded lead is live",
                "record": rec,
                "stale_record": None,
                "candidates": [],
            }
        if isinstance(info, dict) and info.get("Archived") is False and resolved not in set(exclude):
            ws_id = info.get("WorkspaceId") or info.get("workspaceId")
            if not isinstance(ws_id, str) or not ws_id:
                ws_id = _resolve_agent_workspace_id(resolved, list_agents=list_agents, home=phome)
            ws_name = None
            if list_workspaces is not None and isinstance(ws_id, str):
                try:
                    for w in list_workspaces():
                        if isinstance(w, dict) and w.get("workspaceId") == ws_id:
                            raw_wn = w.get("name") if isinstance(w.get("name"), str) else w.get("title")
                            ws_name = raw_wn if isinstance(raw_wn, str) and raw_wn.strip() else None
                            break
                except Exception:  # noqa: BLE001
                    pass
            return {
                "repo": clean,
                "lead": resolved,
                "short_id": resolved[:7],
                "verified": True,
                "source": "record+succession" if resolved != recorded_id else "record",
                "record": rec,
                "workspace_id": ws_id,
                "window": ws_name,
                "tab": info.get("Name") or info.get("title"),
                "stale_record": None,
                "candidates": [],
            }
        stale_record = resolved

    candidates = discover_live_candidates(
        clean,
        list_agents=list_agents,
        list_workspaces=list_workspaces,
        ws_state_dir=ws_state_dir,
        env=e,
        exclude=exclude,
    )
    if len(candidates) == 1:
        c = candidates[0]
        return {
            "repo": clean,
            "lead": c["id"],
            "short_id": c["short_id"],
            "verified": False,
            "source": f"fallback:{c['reason']}",
            "workspace_id": c["workspace_id"],
            "window": c["window"],
            "tab": c["tab"],
            "stale_record": stale_record,
            "candidates": candidates,
        }
    if len(candidates) > 1:
        return {
            "repo": clean,
            "lead": None,
            "short_id": None,
            "verified": False,
            "source": "ambiguous",
            "stale_record": stale_record,
            "candidates": candidates,
        }
    return {
        "repo": clean,
        "lead": None,
        "short_id": None,
        "verified": False,
        "source": "none",
        "stale_record": stale_record,
        "candidates": [],
    }


def assess_repo_lead(
    rec: Mapping[str, Any],
    *,
    inspect: Callable[[str], dict[str, Any]],
    state_dir: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Classify a recorded repo lead without writing anything.

    `state` is one of: `live` (the end of the recorded lead's succession is `Archived: false`);
    `stale` (that end is `Archived: true` and no acknowledged successor of it is live: the lead is dead);
    `missing` (Paseo does not know the agent: reported by `check`, never auto-replaced);
    `unknown` (Paseo unreadable or an unexpected answer: fail closed); `error` (cyclic succession).
    Only `stale` licenses a takeover."""
    recorded = rec["lead"]
    out: dict[str, Any] = {"recorded": recorded, "resolved": None, "state": "unknown", "reason": ""}
    try:
        resolved = succ.effective_lead(recorded, state_dir, home)
        resolved = _follow_live_acknowledged(resolved, inspect, state_dir, home)
    except succ.SuccessionError as exc:
        return {**out, "state": "error", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - unreadable succession state: cannot prove death
        return {**out, "reason": f"succession unreadable ({type(exc).__name__})"}
    out["resolved"] = resolved
    try:
        info = inspect(resolved)
    except LookupError:
        return {**out, "state": "missing", "reason": "agent not found (or ambiguous) in Paseo"}
    except Exception as exc:  # noqa: BLE001 - Paseo unavailable: fail closed
        return {**out, "reason": f"paseo unavailable ({type(exc).__name__})"}
    archived = info.get("Archived") if isinstance(info, dict) else None
    if archived is False:
        return {**out, "state": "live"}
    if archived is not True:
        return {**out, "reason": "paseo returned no Archived flag"}
    # The succession readers ignore a handoff record that is unfinished, stale (over an hour) or `archive-unknown`, so a
    # live agent can sit behind a hop they do not count. Death needs more than "the resolved end is archived": every
    # agent reachable through ANY readable handoff record of this home (any status, any age) must be confirmed archived.
    if recorded != resolved:  # the succession end is archived, but the recorded lead itself may have been unarchived since
        try:
            rec_info = inspect(recorded)
        except Exception as exc:  # noqa: BLE001 - LookupError included: a recorded lead we cannot see is not proof of death
            return {**out, "reason": f"recorded lead {recorded} unverifiable ({type(exc).__name__})"}
        rec_flag = rec_info.get("Archived") if isinstance(rec_info, dict) else None
        if rec_flag is False:
            return {**out, "state": "live", "reason": f"recorded lead {recorded} is live (unarchived) though its succession ends at {resolved}"}
        if rec_flag is not True:
            return {**out, "reason": f"recorded lead {recorded} not confirmed archived"}
    seen = {recorded, resolved}
    queue = [recorded, resolved]
    tails: list[str] = []  # visited agents with no handoff record of their own: the nodes `link --predecessor` can still name
    while queue:
        node = queue.pop()
        path = Path(state_dir if state_dir is not None else succ.default_state_dir()) / f"handoff-{node}.json"
        raw = succ._read_record(path)
        if raw is None:
            if os.path.lexists(path):
                return {**out, "reason": f"handoff record of {node} exists but is unreadable"}
            tails.append(node)
            continue
        nxt = raw.get("successor")
        if raw.get("kind") != "handoff" or raw.get("predecessor") != node or not isinstance(nxt, str) \
                or not UUID_RE.fullmatch(nxt) or nxt == node:
            continue
        if home is not None:
            try:
                if Path(str(raw.get("home"))).resolve() != Path(home).resolve():
                    continue
            except (OSError, RuntimeError, ValueError):  # which home the hop belongs to is unknown: cannot rule out a live successor
                return {**out, "reason": f"handoff record of {node} has an unresolvable home"}
        if nxt in seen:
            continue
        seen.add(nxt)
        if len(seen) > 64:
            return {**out, "reason": "handoff chain too long to verify"}
        try:
            nxt_info = inspect(nxt)
        except Exception as exc:  # noqa: BLE001 - LookupError included: a hop we cannot see is not proof
            return {**out, "reason": f"successor {nxt} unverifiable ({type(exc).__name__})"}
        flag = nxt_info.get("Archived") if isinstance(nxt_info, dict) else None
        if flag is False:
            return {**out, "state": "live", "resolved": nxt, "reason": f"successor {nxt} is live (unfinished or stale handoff record)"}
        if flag is not True:
            return {**out, "reason": f"successor {nxt} not confirmed archived"}
        queue.append(nxt)
    dead_end = resolved if resolved in tails else (tails[0] if tails else None)
    return {**out, "state": "stale", "dead_end": dead_end,
            "reason": "recorded lead and every handoff successor is archived"}


def check_repo_leads(
    *,
    inspect: Callable[[str], dict[str, Any]],
    list_agents: Callable[[], list[dict[str, Any]]],
    list_workspaces: Callable[[], list[dict[str, Any]]] | None = None,
    repos: list[str] | None = None,
    state_dir: Path | None = None,
    repo_leads_dir: Path | None = None,
    home: Path | None = None,
    ws_state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read-only staleness check of every recorded repo lead (or of `repos`): one row per record.

    Each row has `repo`, `recorded`, `state` (`assess_repo_lead`), `resolved`, `reason`, `candidates`
    (live lead-looking agents of the repo, heuristic) and, for `stale` and `missing`, a `remedy` command line."""
    records = list_repo_leads(repo_leads_dir=repo_leads_dir, state_dir=state_dir, home=home, env=env)
    if repos is not None:
        wanted = set(repos)
        records = [r for r in records if r["repo"] in wanted]
    rows: list[dict[str, Any]] = []
    for rec in records:
        row = assess_repo_lead(rec, inspect=inspect, state_dir=state_dir, home=home)
        row["repo"] = rec["repo"]
        row["candidates"] = []
        if row["state"] in ("stale", "missing"):
            row["candidates"] = discover_live_candidates(
                rec["repo"], list_agents=list_agents, list_workspaces=list_workspaces,
                ws_state_dir=ws_state_dir, env=env, exclude={rec["lead"]},
            )
            row["remedy"] = _stale_remedy(rec["repo"], row.get("dead_end") or row.get("resolved") or rec["lead"], row["candidates"], row["state"])
        rows.append(row)
    return rows


def _stale_remedy(repo: str, dead: str, candidates: list[dict[str, Any]], state: str = "stale") -> str:
    """The operator-attested `link` command; the one live candidate is named only for a proven-dead lead (never `missing`)."""
    successor = candidates[0]["id"] if (state == "stale" and len(candidates) == 1) else "NEW_LEAD_UUID"
    return (f"ade-self-session link --predecessor {dead} --successor {successor} "
            f"--operator-attested --repo {repo}")


def _format_check_row(row: Mapping[str, Any]) -> str:
    head = f"{row['repo']}: {row['state']} (recorded lead {row['recorded']}"
    if row.get("resolved") and row["resolved"] != row["recorded"]:
        head += f", succession ends at {row['resolved']}"
    head += ")"
    if row.get("reason"):
        head += f" {row['reason']}"
    if row.get("remedy"):
        cands = row.get("candidates") or []
        hint = f"; {len(cands)} unverified live candidate(s)" if cands else "; no live candidate found"
        head += f"{hint}. Remedy (operator-attested; verify the successor first): {row['remedy']}"
    return head


NOTIFY_MAX_PINGS = 3  # per run: the sweep gives a step 180 s, so a mass of stale records drains over several runs
NOTIFY_PING_TIMEOUT = 20


def _notify_stale(rows: list[Mapping[str, Any]], *, ledger: Path, hermes_ping: Path | None, dry_run: bool,
                  full_run: bool = False) -> list[str]:
    """Ping once per (repo, recorded lead) that is a real stale record: `stale` (the lead and everything behind it proven
    archived) AND at least one live lead-looking candidate of the repo, so a live lead exists that the record fails to
    name. Never `missing` (Paseo cannot resolve the lead: it may be a role held on another host) and never a repo with no
    live lead (an idle repo whose last lead archived itself is the normal lifecycle). Such rows stay in `check` output.

    The ledger entry of a repo is dropped only on a positive `live` row (so a recurrence pings as new) or, on a run over every
    record (`full_run`), when the record is gone: an outage (`unknown`, `error`) or a run limited to some repos never clears
    other repos' entries. The ledger is rewritten after each delivered ping, so a step killed by the sweep's timeout cannot
    repeat pings already delivered."""
    events: list[str] = []
    raw = _read_regular_json(ledger)
    data: dict[str, Any] = {k: v for k, v in (raw or {}).items() if isinstance(k, str) and isinstance(v, dict)}
    by_repo = {r["repo"]: r for r in rows}
    changed = False
    for repo in list(data):
        row = by_repo.get(repo)
        if (row is not None and row["state"] == "live") or (row is None and full_run):
            data.pop(repo)
            changed = True

    def save() -> bool:
        try:
            _write_atomic(ledger, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        except OSError as exc:
            events.append(f"notice ledger not written: {exc}")
            return False
        return True

    due = [(k, v) for k, v in sorted(by_repo.items())
           if v["state"] == "stale" and v.get("candidates") and data.get(k, {}).get("lead") != v["recorded"]]
    if not dry_run and (changed or due) and not save():
        return events  # an unwritable ledger would re-ping the same records every run: ping nothing, fail the run
    pings = 0
    for repo, row in due:
        text = f"{repo}: repo-lead record names {row['recorded']} ({row['state']}). {row.get('remedy', '')}"
        if dry_run:
            events.append(f"dry-run: would hermes-ping: {text}")
            continue
        if hermes_ping is None:
            events.append("no hermes-ping path configured: not pinged")
            continue
        if pings >= NOTIFY_MAX_PINGS:
            events.append(f"ping cap ({NOTIFY_MAX_PINGS} per run): {repo} waits for the next run")
            continue
        pings += 1
        try:
            proc = subprocess.run([str(hermes_ping), text], capture_output=True, text=True, timeout=NOTIFY_PING_TIMEOUT,
                                  stdin=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            events.append(f"hermes-ping failed for {repo}: {exc}")
            continue
        if proc.returncode == 0:
            data[repo] = {"lead": row["recorded"], "notified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            events.append(f"pinged: {repo}")
            if not save():
                break  # the delivered ping cannot be recorded: stop here rather than ping more records
        else:
            events.append(f"hermes-ping rc={proc.returncode} for {repo}")
    return events


def _resolve_agent_workspace_id(
    agent_id: str,
    *,
    list_agents: Callable[[], list[dict[str, Any]]] | None = None,
    home: Path | None = None,
) -> str | None:
    """Resolve `workspaceId` when `inspect()` omits it (both `snapshot_to_inspect_dict` and CLI `agent inspect` do)."""
    if list_agents is not None:
        try:
            rows = list_agents()
            if isinstance(rows, list):
                for r in rows:
                    if isinstance(r, Mapping) and (r.get("id") or r.get("Id")) == agent_id:
                        ws = r.get("workspaceId") or r.get("WorkspaceId")
                        if isinstance(ws, str) and ws:
                            return ws
        except Exception:  # noqa: BLE001
            pass
    if home is not None and UUID_RE.fullmatch(agent_id):
        try:
            for path in sorted((Path(home) / "agents").glob(f"*/{agent_id}.json")):
                data = _read_regular_json(path)
                if isinstance(data, dict):
                    ws = data.get("workspaceId")
                    if isinstance(ws, str) and ws:
                        return ws
        except OSError:
            pass
    return None


def candidates_hint_for_refusal(
    target_record: Mapping[str, Any] | None,
    *,
    inspect: Callable[[str], dict[str, Any]],
    list_agents: Callable[[], list[dict[str, Any]]],
    list_workspaces: Callable[[], list[dict[str, Any]]] | None = None,
    state_dir: Path | None = None,
    repo_leads_dir: Path | None = None,
    home: Path | None = None,
    ws_state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Build an informational refusal suffix naming recorded or live candidate leads for the target's repo (never a redirect)."""
    repo = infer_repo_from_agent(target_record)
    if not repo:
        return ""
    target_id = str(target_record.get("Id") or "") if isinstance(target_record, Mapping) else ""
    res = resolve_repo_lead(
        repo,
        inspect=inspect,
        list_agents=list_agents,
        list_workspaces=list_workspaces,
        state_dir=state_dir,
        repo_leads_dir=repo_leads_dir,
        home=home,
        ws_state_dir=ws_state_dir,
        env=env,
        exclude={target_id} if target_id else (),
    )
    if res.get("verified") and res.get("lead"):
        lead = res["lead"]
        desig = format_designation(
            lead,
            workspace_id=res.get("workspace_id"),
            window=res.get("window"),
            tab=res.get("tab"),
        )
        link_hint = (
            f" (or record succession: `ade-self-session link --predecessor {target_id} --successor {lead} --operator-attested`)"
            if UUID_RE.fullmatch(target_id) else ""
        )
        return f" Recorded live lead for {repo} (not auto-redirected — verify before sending): {desig}{link_hint}"
    cands = res.get("candidates") or []
    if cands:
        formatted = "; ".join(
            format_designation(c["id"], workspace_id=c.get("workspace_id"), window=c.get("window"), tab=c.get("tab"))
            + f" ({c['reason']})"
            for c in cands[:5]
        )
        return (
            f" Unverified live candidate lead(s) for {repo} (not redirected — verify before sending): {formatted}"
        )
    return ""


def paseo_inspect_fn(paseo: str = "paseo", timeout: int = 5, env: Mapping[str, str] | None = None):
    tenv = _env(env)
    use_cli = paseo_client.transport_mode(cli_override=paseo, env=tenv) == "cli"
    if not use_cli:
        client = None

        def inspect_daemon(ident: str) -> dict[str, Any]:
            nonlocal client
            try:
                if client is None:
                    client = paseo_client.PaseoClient(env=tenv, timeout=timeout)
                snap = client.inspect_agent(ident, cli_shape=False)
                out = paseo_client.snapshot_to_inspect_dict(snap)
                ws_id = snap.get("workspaceId")
                if isinstance(ws_id, str) and ws_id:
                    out["WorkspaceId"] = ws_id
                return out
            except paseo_client.AgentNotFoundError as exc:
                raise LookupError(ident) from exc
            except paseo_client.DaemonError as exc:
                raise OSError(f"paseo daemon inspect failed: {exc}") from exc

        return inspect_daemon

    def inspect_cli(ident: str) -> dict[str, Any]:
        try:
            proc = subprocess.run([paseo, "agent", "inspect", ident, "--json"], capture_output=True, text=True,
                                  timeout=timeout, check=False, env=dict(tenv))
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"paseo agent inspect timed out after {timeout}s") from exc
        if proc.returncode != 0:
            text = (proc.stderr + proc.stdout).lower()
            if "not found" in text or "no agent" in text or "ambiguous" in text:
                raise LookupError(ident)
            raise OSError(f"paseo agent inspect exited {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise OSError(f"paseo agent inspect returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise OSError("paseo agent inspect did not return a JSON object")
        return data

    return inspect_cli


def paseo_list_agents_fn(paseo: str = "paseo", timeout: int = 10, env: Mapping[str, str] | None = None):
    tenv = _env(env)
    use_cli = paseo_client.transport_mode(cli_override=paseo, env=tenv) == "cli"
    if not use_cli:
        client = None

        def ls_daemon() -> list[dict[str, Any]]:
            nonlocal client
            try:
                if client is None:
                    client = paseo_client.PaseoClient(env=tenv, timeout=timeout)
                rows = client.list_agents(include_background=True, include_archived=False, cli_rows=False)
            except paseo_client.DaemonError as exc:
                raise OSError(f"paseo daemon list_agents failed: {exc}") from exc
            return rows if isinstance(rows, list) else []

        return ls_daemon

    def ls_cli() -> list[dict[str, Any]]:
        try:
            proc = subprocess.run([paseo, "ls", "-g", "--json"], capture_output=True, text=True,
                                  timeout=timeout, check=False, env=dict(tenv))
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"paseo ls timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise OSError(f"paseo ls exited {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise OSError(f"paseo ls returned invalid JSON: {exc}") from exc
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("agents"), list):
            return data["agents"]
        return []

    return ls_cli


def paseo_list_workspaces_fn(paseo: str = "paseo", timeout: int = 10, env: Mapping[str, str] | None = None):
    tenv = _env(env)
    use_cli = paseo_client.transport_mode(cli_override=paseo, env=tenv) == "cli"
    if not use_cli:
        client = None

        def ws_daemon() -> list[dict[str, Any]]:
            nonlocal client
            try:
                if client is None:
                    client = paseo_client.PaseoClient(env=tenv, timeout=timeout)
                rows = client.list_workspaces(include_background=False)
            except paseo_client.DaemonError as exc:
                raise OSError(f"paseo daemon list_workspaces failed: {exc}") from exc
            return rows if isinstance(rows, list) else []

        return ws_daemon

    def ws_cli() -> list[dict[str, Any]]:
        try:
            proc = subprocess.run([paseo, "workspace", "ls", "--json"], capture_output=True, text=True,
                                  timeout=timeout, check=False, env=dict(tenv))
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"paseo workspace ls timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise OSError(f"paseo workspace ls exited {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise OSError(f"paseo workspace ls returned invalid JSON: {exc}") from exc
        return data if isinstance(data, list) else []

    return ws_cli


def _format_human(res: dict[str, Any]) -> str:
    repo = res["repo"]
    if res.get("lead"):
        desig = format_designation(
            res["lead"],
            workspace_id=res.get("workspace_id"),
            window=res.get("window"),
            tab=res.get("tab"),
        )
        tag = "verified" if res.get("verified") else f"unverified ({res.get('source')})"
        return f"{repo}: {desig} [{tag}]"
    cands = res.get("candidates") or []
    if cands:
        lines = [f"{repo}: ambiguous ({len(cands)} unverified live candidates):"]
        for c in cands:
            lines.append("  " + format_designation(
                c["id"], workspace_id=c.get("workspace_id"), window=c.get("window"), tab=c.get("tab")
            ) + f" [{c['reason']}]")
        return "\n".join(lines)
    extra = f" (reason: {res['reason']})" if res.get("reason") else ""
    stale = f" (stale record: {res['stale_record']})" if res.get("stale_record") else ""
    return f"{repo}: no live lead found{stale}{extra}"


_GLOBAL_VALUE_OPTS = frozenset(("--state-dir", "--repo-leads-dir", "--paseo-home", "--paseo"))


def _insert_default_get(argv: list[str]) -> list[str]:
    """Allow shorthand `ade-lead-of [global opts] REPO [get opts]` alongside explicit `get`/`set`/`list`."""
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("-h", "--help"):
            return argv
        if tok in _GLOBAL_VALUE_OPTS:
            idx += 2
            continue
        if any(tok.startswith(opt + "=") for opt in _GLOBAL_VALUE_OPTS):
            idx += 1
            continue
        if tok.startswith("-"):
            return argv
        if tok not in ("get", "set", "list", "check"):
            return [*argv[:idx], "get", *argv[idx:]]
        return argv
    return argv


def main(argv: list[str] | None = None) -> int:
    raw = _insert_default_get(list(sys.argv[1:] if argv is None else argv))
    p = argparse.ArgumentParser(prog="ade-lead-of", description=__doc__)
    p.add_argument("--state-dir", type=Path, default=None)
    p.add_argument("--repo-leads-dir", type=Path, default=None)
    p.add_argument("--paseo-home", type=Path, default=None)
    p.add_argument("--paseo", default="paseo")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("get", help="look up the current lead of REPO")
    g.add_argument("repo")
    g.add_argument("--json", action="store_true")
    g.add_argument("--allow-unverified", action="store_true",
                   help="exit 0 on a single unverified fallback candidate (default exits 3)")

    s = sub.add_parser("set", help="record AGENT_ID as the lead of REPO")
    s.add_argument("repo")
    s.add_argument("agent_id")
    s.add_argument("--cwd", default=None)
    s.add_argument("--offline", action="store_true", help="skip live Paseo liveness verification")
    s.add_argument("--json", action="store_true")

    ls_p = sub.add_parser("list", help="list all recorded repo leads")
    ls_p.add_argument("--json", action="store_true")

    ck = sub.add_parser("check", help="read-only: flag recorded repo leads that are archived with no live successor")
    ck.add_argument("repo", nargs="*", help="limit to these repos (default: every recorded repo lead)")
    ck.add_argument("--json", action="store_true")
    ck.add_argument("--notify", action="store_true",
                    help="hermes-ping each real stale record once (archived lead AND a live lead the record does not name; never missing or idle repos); exit 0 unless a ping or the ledger failed (for ade-agent-sweep)")
    ck.add_argument("--dry-run", action="store_true", help="with --notify: print the pings, send and record nothing")
    ck.add_argument("--hermes-ping", type=Path, default=Path.home() / ".local" / "bin" / "hermes-ping")

    args = p.parse_args(raw)
    sdir = args.state_dir or succ.default_state_dir()
    phome = args.paseo_home or succ.default_home()
    cli_env = {**os.environ, "PASEO_HOME": str(phome)} if args.paseo_home is not None else os.environ
    rdir = args.repo_leads_dir or default_repo_leads_dir(sdir, env=cli_env)

    if args.cmd == "list":
        rows = list_repo_leads(repo_leads_dir=rdir, state_dir=sdir, home=phome, env=cli_env)
        if args.json:
            print(json.dumps(rows, indent=2, sort_keys=True))
        else:
            for r in rows:
                print(f"{r['repo']}\t{r['lead'][:7]} ({r['lead']})\t{r.get('source', '')}\t{r.get('updated_at', '')}")
        return EXIT_OK

    if args.cmd == "check":
        try:
            for name in args.repo:
                validate_repo(name)
        except ValueError as exc:
            print(f"ade-lead-of: {exc}", file=sys.stderr)
            return EXIT_USAGE
        rows = check_repo_leads(
            inspect=paseo_inspect_fn(args.paseo, env=cli_env),
            list_agents=paseo_list_agents_fn(args.paseo, env=cli_env),
            list_workspaces=paseo_list_workspaces_fn(args.paseo, env=cli_env),
            repos=list(args.repo) or None,
            state_dir=sdir, repo_leads_dir=rdir, home=phome, env=cli_env,
        )
        if args.json:
            print(json.dumps(rows, indent=2, sort_keys=True))
        else:
            for row in rows:
                print(_format_check_row(row))
        if args.notify:
            events = _notify_stale(rows, ledger=Path(sdir) / "repo-lead-stale-notices.json",
                                   hermes_ping=args.hermes_ping, dry_run=args.dry_run, full_run=not args.repo)
            for event in events:
                print(f"ade-lead-of: {event}", file=sys.stderr)
            return EXIT_NOT_FOUND if any(e.startswith(("hermes-ping", "no hermes-ping", "notice ledger")) for e in events) else EXIT_OK
        if any(r["state"] in ("stale", "missing") for r in rows):
            return EXIT_STALE
        if any(r["state"] in ("unknown", "error") for r in rows):
            return EXIT_UNVERIFIED
        return EXIT_OK

    if args.cmd == "set":
        try:
            clean = validate_repo(args.repo)
            if not UUID_RE.fullmatch(args.agent_id):
                raise ValueError(f"agent_id must be a full lowercase UUID (got {args.agent_id!r})")
        except ValueError as exc:
            print(f"ade-lead-of: {exc}", file=sys.stderr)
            return EXIT_USAGE
        cwd = args.cwd
        if not args.offline:
            inspect = paseo_inspect_fn(args.paseo, env=cli_env)
            try:
                info = inspect(args.agent_id)
            except LookupError:
                print(f"ade-lead-of: agent {args.agent_id} not found in Paseo", file=sys.stderr)
                return EXIT_NOT_FOUND
            except (OSError, ValueError) as exc:
                print(f"ade-lead-of: cannot inspect {args.agent_id} ({exc}); pass --offline to skip live check", file=sys.stderr)
                return EXIT_NOT_FOUND
            if not isinstance(info, dict) or info.get("Archived") is not False:
                print(f"ade-lead-of: refusing to record archived agent {args.agent_id} as lead of {clean}", file=sys.stderr)
                return EXIT_NOT_FOUND
            if cwd is None and isinstance(info.get("Cwd"), str):
                cwd = info["Cwd"]
        try:
            rec = write_repo_lead(clean, args.agent_id, source="manual", cwd=cwd,
                                  repo_leads_dir=rdir, state_dir=sdir, home=phome, env=cli_env)
        except OSError as exc:
            print(f"ade-lead-of: failed to write repo lead record for {clean}: {exc}", file=sys.stderr)
            return EXIT_NOT_FOUND
        if args.json:
            print(json.dumps(rec, indent=2, sort_keys=True))
        else:
            print(f"recorded lead of {clean}: {rec['lead'][:7]} ({rec['lead']})")
        return EXIT_OK

    # cmd == "get"
    try:
        validate_repo(args.repo)
    except ValueError as exc:
        print(f"ade-lead-of: {exc}", file=sys.stderr)
        return EXIT_USAGE
    res = resolve_repo_lead(
        args.repo,
        inspect=paseo_inspect_fn(args.paseo, env=cli_env),
        list_agents=paseo_list_agents_fn(args.paseo, env=cli_env),
        list_workspaces=paseo_list_workspaces_fn(args.paseo, env=cli_env),
        state_dir=sdir,
        repo_leads_dir=rdir,
        home=phome,
        env=cli_env,
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(_format_human(res))
    if res.get("verified") and res.get("lead"):
        return EXIT_OK
    if res.get("lead"):
        return EXIT_OK if args.allow_unverified else EXIT_UNVERIFIED
    return EXIT_NOT_FOUND


if __name__ == "__main__":
    raise SystemExit(main())
