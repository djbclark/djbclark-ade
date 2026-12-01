#!/usr/bin/env python3
"""Deterministic Paseo transcript capture via get_agent_activity.

Captures the curated Paseo activity feed for any live or already-archived agent
into a private local store (`~/.local/state/djbclark-ade/transcript-captures/`
by default, overridable via `ADE_TRANSCRIPT_CAPTURE_DIR`) with `0o700` dir /
`0o600` file permissions, per-destination flock serialization, `O_NONBLOCK`
non-regular/FIFO rejection, and atomic replacement.

Designed to run both standalone (`ade-transcript-capture capture|batch|show|list`)
and automatically before retirement inside `ade-self-session finish` so archived
Paseo seats remain durably navigable and verifiable by deterministic checkers.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_paseo_client as paseo_client  # noqa: E402

SCHEMA_VERSION = 1
ENV_CAPTURE_DIR = "ADE_TRANSCRIPT_CAPTURE_DIR"
MAX_CAPTURE_BYTES = 16 * 1024 * 1024
MAX_LIMIT = 100_000
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ANSI_ESC_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


class CaptureError(RuntimeError):
    """Raised when transcript capture or store verification fails."""


def default_capture_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    e = os.environ if env is None else env
    override = e.get(ENV_CAPTURE_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local/state/djbclark-ade/transcript-captures"


def validate_agent_id(agent_id: str) -> str:
    if not isinstance(agent_id, str) or not AGENT_ID_RE.fullmatch(agent_id) or ".." in agent_id:
        raise ValueError(f"invalid agent id: {agent_id!r}")
    return agent_id


def validate_server_id(server_id: Optional[str]) -> Optional[str]:
    if server_id is None:
        return None
    if not isinstance(server_id, str) or not SERVER_ID_RE.fullmatch(server_id) or ".." in server_id:
        raise ValueError(f"invalid server id: {server_id!r}")
    return server_id


def capture_filename(agent_id: str, *, server_id: Optional[str] = None) -> str:
    aid = validate_agent_id(agent_id)
    sid = validate_server_id(server_id)
    return f"{sid}__{aid}.json" if sid else f"{aid}.json"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_dir(target_dir: Path, *, create: bool = True, require_private: bool = True) -> int:
    """Open `target_dir` safely with O_DIRECTORY|O_NOFOLLOW.

    Always verifies the directory is owned by the caller and not group/world-writable
    (`0o022`). When `require_private=True` (default capture store), also rejects
    group/other read/exec bits (`0o077`). Intermediate ancestor symlinks are resolved
    by the OS, so parent paths assume trusted ancestors.
    """
    if target_dir.is_symlink():
        raise CaptureError(f"capture directory must not be a symlink: {target_dir}")
    if create:
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        dfd = os.open(os.fspath(target_dir), flags)
    except OSError as exc:
        raise CaptureError(f"cannot open capture directory {target_dir}: {exc.strerror or exc}") from exc
    try:
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode):
            raise CaptureError(f"capture directory is not a directory: {target_dir}")
        if st.st_uid != os.getuid():
            raise CaptureError(f"capture directory is not owned by current user: {target_dir}")
        forbidden = 0o077 if require_private else 0o022
        if st.st_mode & forbidden:
            raise CaptureError(
                f"capture directory has unsafe permissions ({oct(stat.S_IMODE(st.st_mode))}): {target_dir}"
            )
    except Exception:
        os.close(dfd)
        raise
    return dfd


@contextlib.contextmanager
def _destination_lock(dfd: int, filename: str, *, lock_timeout: Optional[float] = None) -> Iterator[None]:
    """Serialize read/compare/replace for `filename` via a private per-target flock.

    When `lock_timeout` is provided (seconds >= 0), acquires nonblocking in a bounded
    loop and raises `CaptureError` if contention persists past the deadline.
    """
    lock_name = f".{filename}.lock"
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(lock_name, flags, 0o600, dir_fd=dfd)
    except OSError as exc:
        raise CaptureError(f"cannot open lock file {lock_name}: {exc.strerror or exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CaptureError(f"lock file is not a regular file: {lock_name}")
        if st.st_uid != os.getuid():
            raise CaptureError(f"lock file is not owned by current user: {lock_name}")
        if st.st_mode & 0o077:
            raise CaptureError(
                f"lock file has unsafe permissions ({oct(stat.S_IMODE(st.st_mode))}): {lock_name}"
            )
        if lock_timeout is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, float(lock_timeout))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    now = time.monotonic()
                    if now >= deadline:
                        raise CaptureError(f"destination lock busy for {filename}") from None
                    time.sleep(min(0.02, deadline - now))
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_regular_at(dfd: int, filename: str, *, max_bytes: int = MAX_CAPTURE_BYTES) -> Optional[bytes]:
    """Read a private regular file relative to `dfd` without blocking on FIFOs."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(filename, flags, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CaptureError(f"cannot read capture file {filename}: {exc.strerror or exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CaptureError(f"capture file is not a regular file: {filename}")
        if st.st_uid != os.getuid():
            raise CaptureError(f"capture file is not owned by current user: {filename}")
        if st.st_mode & 0o077:
            raise CaptureError(
                f"capture file has unsafe permissions ({oct(stat.S_IMODE(st.st_mode))}): {filename}"
            )
        if st.st_size > max_bytes:
            raise CaptureError(f"capture file exceeds {max_bytes} bytes: {filename}")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise CaptureError(f"capture file exceeds {max_bytes} bytes: {filename}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write_at(dfd: int, filename: str, data: bytes) -> None:
    try:
        existing = os.lstat(filename, dir_fd=dfd)
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise CaptureError(f"refusing to replace non-regular target: {filename}")
    except FileNotFoundError:
        pass
    tmp_name = f".{filename}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(tmp_name, flags, 0o600, dir_fd=dfd)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise CaptureError(f"short write to {tmp_name}")
            written += n
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=dfd)
        except OSError:
            pass
        raise
    os.close(fd)
    try:
        os.replace(tmp_name, filename, src_dir_fd=dfd, dst_dir_fd=dfd)
    except Exception:
        try:
            os.unlink(tmp_name, dir_fd=dfd)
        except OSError:
            pass
        raise


def _parse_validated_existing(
    raw: Optional[bytes],
    *,
    expected_agent_id: str,
    expected_server_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Parse an existing capture record and verify its identity and content integrity."""
    if raw is None:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CaptureError("existing capture file is not valid UTF-8 JSON") from exc
    if not isinstance(obj, dict):
        raise CaptureError("existing capture file is not a JSON object")
    if obj.get("agent_id") != expected_agent_id:
        raise CaptureError(
            f"existing capture belongs to different agent_id ({obj.get('agent_id')!r} != {expected_agent_id!r})"
        )
    if expected_server_id is not None and obj.get("server_id") not in (None, expected_server_id):
        raise CaptureError(
            f"existing capture belongs to different server_id ({obj.get('server_id')!r} != {expected_server_id!r})"
        )
    content = obj.get("content")
    if not isinstance(content, str):
        raise CaptureError("existing capture has non-string content")
    uc = obj.get("update_count")
    if isinstance(uc, bool) or not isinstance(uc, int) or uc < 0:
        raise CaptureError("existing capture has invalid update_count")
    lim = obj.get("limit")
    if lim is not None and (isinstance(lim, bool) or not isinstance(lim, int) or lim < 1):
        raise CaptureError("existing capture has invalid limit")
    actual_bytes = content.encode("utf-8")
    actual_sha = hashlib.sha256(actual_bytes).hexdigest()
    if obj.get("content_bytes") != len(actual_bytes) or obj.get("content_sha256") != actual_sha:
        raise CaptureError("existing capture failed content_bytes/content_sha256 integrity check")
    return obj


def _is_coverage_downgrade(
    existing: Mapping[str, Any],
    *,
    new_limit: Optional[int],
    new_count: int,
    new_bytes: int,
) -> bool:
    """Return True if replacing `existing` with the new capture would lose coverage.

    Paseo reports raw `timeline.length` as `updateCount` even when `--limit` truncates
    returned activities, and a single newer long message can exceed older byte size.
    Therefore a capped capture (`new_limit is not None`) never replaces an unlimited
    capture (`old_limit is None`), and a smaller explicit limit never replaces a larger
    explicit limit, regardless of raw count or byte size, unless `--force` is passed.
    """
    old_bytes = int(existing["content_bytes"])
    old_count = int(existing["update_count"])
    old_limit = existing.get("limit")
    if old_bytes <= 0:
        return False
    if new_bytes == 0:
        return True
    if new_count < old_count:
        return True
    if old_limit is None and new_limit is not None:
        return True
    if old_limit is not None and new_limit is not None and new_limit < old_limit:
        return True
    if new_count == old_count and old_limit == new_limit and new_bytes < old_bytes:
        return True
    return False


def _first_str(row: Mapping[str, Any], *keys: str) -> Optional[str]:
    for k in keys:
        val = row.get(k)
        if isinstance(val, str) and val not in ("", "-"):
            return val
    return None


def _extract_metadata(inspect_row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Extract metadata from either raw Paseo snapshot (`cli_shape=False`) or CLI inspect dict."""
    if not isinstance(inspect_row, Mapping):
        return {}
    labels = inspect_row.get("labels") if isinstance(inspect_row.get("labels"), Mapping) else inspect_row.get("Labels")
    clean_labels: Dict[str, str] = {}
    if isinstance(labels, Mapping):
        for k, v in labels.items():
            if isinstance(k, str) and isinstance(v, str):
                clean_labels[k] = v

    archived: Optional[bool] = None
    if isinstance(inspect_row.get("Archived"), bool):
        archived = inspect_row["Archived"]
    elif "archivedAt" in inspect_row:
        archived = bool(inspect_row.get("archivedAt"))
    elif isinstance(inspect_row.get("archived"), bool):
        archived = inspect_row["archived"]

    # Raw snapshot has `name`/`title`; CLI inspect dict (`snapshot_to_inspect_dict`) has `Name`.
    title = _first_str(inspect_row, "name", "Name", "title", "Title")
    model = _first_str(inspect_row, "model", "Model")
    if model is None:
        cfg = inspect_row.get("config")
        if isinstance(cfg, Mapping):
            model = _first_str(cfg, "model")
    parent_id = _first_str(inspect_row, "parentAgentId", "ParentAgentId") or clean_labels.get("paseo.parent-agent-id")
    return {
        "title": title,
        "provider": _first_str(inspect_row, "provider", "Provider"),
        "model": model,
        "cwd": _first_str(inspect_row, "cwd", "Cwd"),
        "workspace_id": _first_str(inspect_row, "workspaceId", "WorkspaceId"),
        "status": _first_str(inspect_row, "status", "Status"),
        "archived": archived,
        "parent_agent_id": parent_id,
        "labels": clean_labels,
    }


def _summary_of(record: Mapping[str, Any], path: Path, status: str) -> Dict[str, Any]:
    meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    return {
        "status": status,
        "agent_id": record.get("agent_id"),
        "server_id": record.get("server_id"),
        "captured_at": record.get("captured_at"),
        "update_count": record.get("update_count"),
        "limit": record.get("limit"),
        "content_bytes": record.get("content_bytes"),
        "content_sha256": record.get("content_sha256"),
        "title": meta.get("title"),
        "workspace_id": meta.get("workspace_id"),
        "archived": meta.get("archived"),
        "path": str(path),
    }


def _sanitize_for_tty(text: str) -> str:
    """Strip ANSI escape sequences and C0/C1 control characters for TTY display."""
    cleaned = _ANSI_ESC_RE.sub("", text)
    return "".join(
        ch for ch in cleaned
        if ch in ("\n", "\t") or (ord(ch) >= 0x20 and ord(ch) != 0x7F and not (0x80 <= ord(ch) <= 0x9F))
    )


def capture_agent(
    agent_id: str,
    *,
    client: Optional[Any] = None,
    store_dir: Optional[Path] = None,
    out_path: Optional[Path] = None,
    limit: Optional[int] = None,
    server_id: Optional[str] = None,
    force: bool = False,
    lock_timeout: Optional[float] = None,
    now_fn: Callable[[], str] = _utc_now,
) -> Dict[str, Any]:
    """Capture one Paseo agent's activity feed atomically and return its summary."""
    aid = validate_agent_id(agent_id)
    sid = validate_server_id(server_id)
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_LIMIT)):
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}")

    c = paseo_client.PaseoClient() if client is None else client
    activity = c.get_agent_activity(aid, limit=limit, server_id=sid)
    if not isinstance(activity, Mapping):
        raise CaptureError("get_agent_activity returned non-object response")
    resp_aid = activity.get("agentId")
    if not isinstance(resp_aid, str) or resp_aid != aid:
        raise CaptureError(f"get_agent_activity returned missing or mismatched agentId ({resp_aid!r} != {aid!r})")
    content = activity.get("content")
    if not isinstance(content, str):
        raise CaptureError("get_agent_activity returned non-string content")
    if "updateCount" not in activity:
        raise CaptureError("get_agent_activity omitted updateCount")
    raw_count = activity["updateCount"]
    if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
        raise CaptureError("get_agent_activity returned invalid updateCount")
    mode_id = activity.get("currentModeId") if isinstance(activity.get("currentModeId"), str) else None
    raw_resp_server = activity.get("serverId")
    if sid is not None and isinstance(raw_resp_server, str) and raw_resp_server and raw_resp_server != sid:
        raise CaptureError(f"get_agent_activity returned mismatched serverId ({raw_resp_server!r} != {sid!r})")
    resp_server = raw_resp_server if isinstance(raw_resp_server, str) and raw_resp_server else sid

    inspect_row: Optional[Mapping[str, Any]] = None
    if sid is None:
        try:
            inspect_row = c.inspect_agent(aid, cli_shape=False)
        except Exception:  # noqa: BLE001 - an inspect failure of any kind reads as no record
            inspect_row = None

    content_bytes = content.encode("utf-8")
    digest = hashlib.sha256(content_bytes).hexdigest()
    record: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "captured_at": now_fn(),
        "agent_id": aid,
        "server_id": resp_server,
        "update_count": raw_count,
        "limit": limit,
        "current_mode_id": mode_id,
        "content_sha256": digest,
        "content_bytes": len(content_bytes),
        "metadata": _extract_metadata(inspect_row),
        "content": content,
    }

    if out_path is not None:
        resolved_out = out_path.expanduser()
        target_dir = resolved_out.parent
        target_name = resolved_out.name
        if not target_name or target_name in {".", ".."}:
            raise ValueError(f"invalid output path: {out_path}")
        dfd = _open_dir(target_dir, create=True, require_private=False)
        full_path = target_dir / target_name
    else:
        target_dir = default_capture_dir() if store_dir is None else store_dir
        target_name = capture_filename(aid, server_id=sid)
        dfd = _open_dir(target_dir, create=True, require_private=True)
        full_path = target_dir / target_name

    try:
        with _destination_lock(dfd, target_name, lock_timeout=lock_timeout):
            raw_existing = _read_regular_at(dfd, target_name)
            existing: Optional[Dict[str, Any]] = None
            if raw_existing is not None:
                if force:
                    try:
                        existing = _parse_validated_existing(
                            raw_existing, expected_agent_id=aid, expected_server_id=sid
                        )
                    except CaptureError:
                        existing = None
                else:
                    existing = _parse_validated_existing(
                        raw_existing, expected_agent_id=aid, expected_server_id=sid
                    )
            if existing is not None and not force:
                if _is_coverage_downgrade(
                    existing, new_limit=limit, new_count=raw_count, new_bytes=len(content_bytes)
                ):
                    return _summary_of(existing, full_path, "preserved_existing")
                if (
                    existing["content_sha256"] == digest
                    and existing["update_count"] == raw_count
                    and existing.get("limit") == limit
                ):
                    return _summary_of(existing, full_path, "unchanged")
            payload = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if len(payload) > MAX_CAPTURE_BYTES:
                raise CaptureError(f"serialized capture exceeds {MAX_CAPTURE_BYTES} bytes")
            _atomic_write_at(dfd, target_name, payload)
            return _summary_of(record, full_path, "captured")
    finally:
        os.close(dfd)


def load_capture(
    agent_id: str,
    *,
    server_id: Optional[str] = None,
    store_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    aid = validate_agent_id(agent_id)
    sid = validate_server_id(server_id)
    target_dir = default_capture_dir() if store_dir is None else store_dir
    dfd = _open_dir(target_dir, create=False, require_private=True)
    try:
        raw = _read_regular_at(dfd, capture_filename(aid, server_id=sid))
        if raw is None:
            raise FileNotFoundError(f"no captured transcript for {aid} in {target_dir}")
        rec = _parse_validated_existing(raw, expected_agent_id=aid, expected_server_id=sid)
        assert rec is not None
        return rec
    finally:
        os.close(dfd)


def list_captures(*, store_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    target_dir = default_capture_dir() if store_dir is None else store_dir
    if not target_dir.exists():
        return []
    dfd = _open_dir(target_dir, create=False, require_private=True)
    rows: List[Dict[str, Any]] = []
    try:
        for name in sorted(os.listdir(dfd)):
            if not name.endswith(".json") or name.startswith("."):
                continue
            try:
                raw = _read_regular_at(dfd, name)
                if raw is None:
                    continue
                obj = json.loads(raw.decode("utf-8"))
                if not isinstance(obj, dict) or not isinstance(obj.get("agent_id"), str):
                    continue
                validated = _parse_validated_existing(
                    raw, expected_agent_id=obj["agent_id"], expected_server_id=None
                )
            except (CaptureError, UnicodeDecodeError, ValueError):
                continue
            if validated is not None:
                rows.append(_summary_of(validated, target_dir / name, "stored"))
    finally:
        os.close(dfd)
    return rows


def _parse_iso_ts(raw: Any) -> Optional[datetime.datetime]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def batch_capture(
    *,
    client: Optional[Any] = None,
    store_dir: Optional[Path] = None,
    include_archived: bool = True,
    include_background: bool = True,
    cwd: Optional[str] = None,
    since_hours: int = 24 * 7,
    limit: Optional[int] = None,
    force: bool = False,
    now_dt: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Capture transcripts for all Paseo agents matching the filter.

    Uses `PaseoClient.list_agents(...)` (paginated `/ws` by default). On MCP-only
    transports that clamp at `AGENT_PAGE_LIMIT` (200) without pagination, fails
    explicitly if the result hits the cap so silent truncation never reports success.
    """
    if isinstance(since_hours, bool) or not isinstance(since_hours, int) or not (1 <= since_hours <= 24 * 30):
        raise ValueError("since_hours must be an integer between 1 and 720")
    c = paseo_client.PaseoClient() if client is None else client
    mcp_only = bool(getattr(getattr(c, "target", None), "mcp_only", False))
    agents = c.list_agents(
        include_background=include_background,
        include_archived=include_archived,
        cli_rows=False,
    )
    errors: List[Dict[str, str]] = []
    truncated = False
    if mcp_only and len(agents) >= paseo_client.AGENT_PAGE_LIMIT:
        truncated = True
        errors.append({
            "agent_id": "*",
            "error": f"MCP-only agent listing hit {paseo_client.AGENT_PAGE_LIMIT}-agent cap without pagination; batch incomplete",
        })

    norm_cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
    ref_now = now_dt or datetime.datetime.now(datetime.timezone.utc)
    cutoff = ref_now - datetime.timedelta(hours=since_hours)

    results: List[Dict[str, Any]] = []
    for row in agents:
        if not isinstance(row, Mapping):
            continue
        if not include_background:
            is_bg = bool(
                row.get("background")
                or row.get("isBackground")
                or row.get("workspaceBackground")
            )
            if is_bg:
                continue
        aid = row.get("id") or row.get("agentId") or row.get("Id")
        if not isinstance(aid, str) or not aid:
            continue
        if norm_cwd is not None:
            row_cwd = row.get("cwd") or row.get("Cwd")
            if not isinstance(row_cwd, str) or str(Path(row_cwd).expanduser().resolve()) != norm_cwd:
                continue
        ts = _parse_iso_ts(row.get("updatedAt") or row.get("lastActivityAt") or row.get("createdAt"))
        if ts is not None and ts < cutoff:
            continue
        try:
            results.append(
                capture_agent(aid, client=c, store_dir=store_dir, limit=limit, force=force)
            )
        except Exception as exc:  # noqa: BLE001 - per-agent isolation: a failed capture is recorded and the batch continues
            errors.append({"agent_id": aid, "error": f"{type(exc).__name__}: {exc}"})
    return {
        "total": len(results) + sum(1 for e in errors if e["agent_id"] != "*"),
        "captured": sum(1 for r in results if r["status"] == "captured"),
        "unchanged": sum(1 for r in results if r["status"] == "unchanged"),
        "preserved_existing": sum(1 for r in results if r["status"] == "preserved_existing"),
        "truncated": truncated,
        "errors": errors,
        "results": results,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ade-transcript-capture",
        description="Capture and inspect Paseo agent transcripts via get_agent_activity.",
    )
    p.add_argument("--store-dir", type=Path, default=None, help="Override capture store directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    cap = sub.add_parser("capture", help="Capture one live or already-archived Paseo agent")
    cap.add_argument("agent_id", help="Full Paseo agent ID")
    cap.add_argument("--server-id", default=None, help="Optional remote Paseo serverId")
    cap.add_argument("--limit", type=int, default=None, help="Optional max activity count")
    cap.add_argument("--out", type=Path, default=None, help="Optional explicit output JSON path")
    cap.add_argument("--force", action="store_true", help="Overwrite even if new capture has lower coverage")
    cap.add_argument("--json", action="store_true", help="Emit JSON summary")

    bat = sub.add_parser("batch", help="Capture matching Paseo agents (including archived)")
    bat.add_argument("--no-archived", action="store_true", help="Exclude archived agents")
    bat.add_argument("--no-background", action="store_true", help="Exclude background workspaces")
    bat.add_argument("--cwd", default=None, help="Filter agents by working directory")
    bat.add_argument("--since-hours", type=int, default=24 * 7, help="Lookback window in hours (1-720)")
    bat.add_argument("--limit", type=int, default=None, help="Optional per-agent activity limit")
    bat.add_argument("--force", action="store_true", help="Overwrite even if new capture has lower coverage")
    bat.add_argument("--json", action="store_true", help="Emit JSON summary")

    shw = sub.add_parser("show", help="Print a captured transcript from the store")
    shw.add_argument("agent_id", help="Full Paseo agent ID")
    shw.add_argument("--server-id", default=None, help="Optional remote Paseo serverId")
    shw.add_argument("--raw", action="store_true", help="Emit raw unescaped text even on a TTY")
    shw.add_argument("--json", action="store_true", help="Print full JSON envelope instead of raw text")

    lst = sub.add_parser("list", help="List captured transcripts in the store")
    lst.add_argument("--json", action="store_true", help="Emit JSON list")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "capture":
            res = capture_agent(
                args.agent_id,
                store_dir=args.store_dir,
                out_path=args.out,
                limit=args.limit,
                server_id=args.server_id,
                force=args.force,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"{res['status']}: {res['agent_id']} updates={res['update_count']} "
                    f"bytes={res['content_bytes']} sha256={res['content_sha256'][:12]} path={res['path']}"
                )
            return 0
        if args.cmd == "batch":
            res = batch_capture(
                store_dir=args.store_dir,
                include_archived=not args.no_archived,
                include_background=not args.no_background,
                cwd=args.cwd,
                since_hours=args.since_hours,
                limit=args.limit,
                force=args.force,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"batch: total={res['total']} captured={res['captured']} "
                    f"unchanged={res['unchanged']} preserved={res['preserved_existing']} "
                    f"truncated={res['truncated']} errors={len(res['errors'])}"
                )
            return 1 if res["errors"] else 0
        if args.cmd == "show":
            rec = load_capture(args.agent_id, server_id=args.server_id, store_dir=args.store_dir)
            if args.json:
                print(json.dumps(rec, ensure_ascii=False, indent=2))
            else:
                text = rec["content"]
                if not args.raw and sys.stdout.isatty():
                    text = _sanitize_for_tty(text)
                sys.stdout.write(text)
                if text and not text.endswith("\n"):
                    sys.stdout.write("\n")
            return 0
        if args.cmd == "list":
            rows = list_captures(store_dir=args.store_dir)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                is_tty = sys.stdout.isatty()
                for r in rows:
                    title = r.get("title") or ""
                    if is_tty:
                        title = _sanitize_for_tty(title)
                    print(
                        f"{r['agent_id']}  updates={r['update_count']}  "
                        f"bytes={r['content_bytes']}  {r['captured_at']}  {title}"
                    )
            return 0
    except (ValueError, CaptureError, paseo_client.DaemonError, FileNotFoundError, OSError) as exc:
        print(f"ade-transcript-capture: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
