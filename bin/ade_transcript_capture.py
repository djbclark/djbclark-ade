#!/usr/bin/env python3
"""Deterministic Paseo transcript capture via get_agent_activity.

Captures the curated Paseo activity feed for any live or already-archived agent
into a private local store (`~/.local/state/djbclark-ade/transcript-captures/`
by default, overridable via `ADE_TRANSCRIPT_CAPTURE_DIR`) with `0o700` dir /
`0o600` file permissions and atomic replacement.

Designed to run both standalone (`ade-transcript-capture capture|batch|show|list`)
and automatically before retirement inside `ade-self-session finish` so archived
Paseo seats remain durably navigable and verifiable by deterministic checkers.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_paseo_client as paseo_client  # noqa: E402

SCHEMA_VERSION = 1
ENV_CAPTURE_DIR = "ADE_TRANSCRIPT_CAPTURE_DIR"
MAX_CAPTURE_BYTES = 16 * 1024 * 1024
MAX_LIMIT = 100_000
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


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


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_private_dir(store_dir: Path, *, create: bool = True) -> int:
    """Open `store_dir` safely with O_DIRECTORY|O_NOFOLLOW, rejecting group/world-writable dirs."""
    if store_dir.is_symlink():
        raise CaptureError(f"capture store must not be a symlink: {store_dir}")
    if create:
        store_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        dfd = os.open(os.fspath(store_dir), flags)
    except OSError as exc:
        raise CaptureError(f"cannot open capture store {store_dir}: {exc.strerror or exc}") from exc
    try:
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode):
            raise CaptureError(f"capture store is not a directory: {store_dir}")
        if st.st_uid != os.getuid():
            raise CaptureError(f"capture store is not owned by current user: {store_dir}")
        if st.st_mode & 0o022:
            raise CaptureError(
                f"capture store has unsafe permissions ({oct(stat.S_IMODE(st.st_mode))}): {store_dir}"
            )
    except Exception:
        os.close(dfd)
        raise
    return dfd


def _read_regular_at(dfd: int, filename: str, *, max_bytes: int = MAX_CAPTURE_BYTES) -> Optional[bytes]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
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
    # Refuse replacing an existing symlink target even though os.replace would unlink it.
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


def _parse_existing(raw: Optional[bytes]) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _extract_metadata(inspect_row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not isinstance(inspect_row, Mapping):
        return {}
    labels = inspect_row.get("Labels")
    clean_labels: Dict[str, str] = {}
    if isinstance(labels, Mapping):
        for k, v in labels.items():
            if isinstance(k, str) and isinstance(v, str):
                clean_labels[k] = v
    return {
        "title": inspect_row.get("Title") if isinstance(inspect_row.get("Title"), str) else None,
        "provider": inspect_row.get("Provider") if isinstance(inspect_row.get("Provider"), str) else None,
        "model": inspect_row.get("Model") if isinstance(inspect_row.get("Model"), str) else None,
        "cwd": inspect_row.get("Cwd") if isinstance(inspect_row.get("Cwd"), str) else None,
        "workspace_id": inspect_row.get("WorkspaceId") if isinstance(inspect_row.get("WorkspaceId"), str) else None,
        "status": inspect_row.get("Status") if isinstance(inspect_row.get("Status"), str) else None,
        "archived": inspect_row.get("Archived") if isinstance(inspect_row.get("Archived"), bool) else None,
        "parent_agent_id": (
            inspect_row.get("ParentAgentId") if isinstance(inspect_row.get("ParentAgentId"), str) else None
        ),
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
        "content_bytes": record.get("content_bytes"),
        "content_sha256": record.get("content_sha256"),
        "title": meta.get("title"),
        "archived": meta.get("archived"),
        "path": str(path),
    }


def capture_agent(
    agent_id: str,
    *,
    client: Optional[Any] = None,
    store_dir: Optional[Path] = None,
    out_path: Optional[Path] = None,
    limit: Optional[int] = None,
    server_id: Optional[str] = None,
    force: bool = False,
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
    content = activity.get("content")
    if not isinstance(content, str):
        raise CaptureError("get_agent_activity returned non-string content")
    raw_count = activity.get("updateCount", 0)
    if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
        raise CaptureError("get_agent_activity returned invalid updateCount")
    mode_id = activity.get("currentModeId") if isinstance(activity.get("currentModeId"), str) else None
    resp_server = activity.get("serverId") if isinstance(activity.get("serverId"), str) else sid

    inspect_row: Optional[Mapping[str, Any]] = None
    if sid is None:
        try:
            inspect_row = c.inspect_agent(aid, cli_shape=True)
        except Exception:
            inspect_row = None

    content_bytes = content.encode("utf-8")
    digest = hashlib.sha256(content_bytes).hexdigest()
    record: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "captured_at": now_fn(),
        "agent_id": aid,
        "server_id": resp_server,
        "update_count": raw_count,
        "current_mode_id": mode_id,
        "content_sha256": digest,
        "content_bytes": len(content_bytes),
        "metadata": _extract_metadata(inspect_row),
        "content": content,
    }

    if out_path is not None:
        target_dir = out_path.expanduser().parent
        target_name = out_path.expanduser().name
        if not target_name or target_name in {".", ".."}:
            raise ValueError(f"invalid output path: {out_path}")
        dfd = _open_private_dir(target_dir, create=True)
        full_path = target_dir / target_name
    else:
        target_dir = default_capture_dir() if store_dir is None else store_dir
        target_name = f"{aid}.json"
        dfd = _open_private_dir(target_dir, create=True)
        full_path = target_dir / target_name

    try:
        existing = _parse_existing(_read_regular_at(dfd, target_name))
        if existing is not None and not force:
            old_bytes = existing.get("content_bytes") if isinstance(existing.get("content_bytes"), int) else 0
            old_count = existing.get("update_count") if isinstance(existing.get("update_count"), int) else 0
            old_sha = existing.get("content_sha256")
            if old_bytes > 0 and (len(content_bytes) == 0 or raw_count < old_count):
                return _summary_of(existing, full_path, "preserved_existing")
            if old_sha == digest and old_count == raw_count:
                return _summary_of(existing, full_path, "unchanged")
        payload = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > MAX_CAPTURE_BYTES:
            raise CaptureError(f"serialized capture exceeds {MAX_CAPTURE_BYTES} bytes")
        _atomic_write_at(dfd, target_name, payload)
        return _summary_of(record, full_path, "captured")
    finally:
        os.close(dfd)


def load_capture(agent_id: str, *, store_dir: Optional[Path] = None) -> Dict[str, Any]:
    aid = validate_agent_id(agent_id)
    target_dir = default_capture_dir() if store_dir is None else store_dir
    dfd = _open_private_dir(target_dir, create=False)
    try:
        raw = _read_regular_at(dfd, f"{aid}.json")
        if raw is None:
            raise FileNotFoundError(f"no captured transcript for {aid} in {target_dir}")
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict) or not isinstance(obj.get("content"), str):
            raise CaptureError(f"malformed capture file for {aid}")
        return obj
    finally:
        os.close(dfd)


def list_captures(*, store_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    target_dir = default_capture_dir() if store_dir is None else store_dir
    if not target_dir.exists():
        return []
    dfd = _open_private_dir(target_dir, create=False)
    rows: List[Dict[str, Any]] = []
    try:
        for name in sorted(os.listdir(dfd)):
            if not name.endswith(".json") or name.startswith("."):
                continue
            try:
                raw = _read_regular_at(dfd, name)
                obj = _parse_existing(raw)
            except CaptureError:
                continue
            if not obj or not isinstance(obj.get("agent_id"), str):
                continue
            rows.append(_summary_of(obj, target_dir / name, "stored"))
    finally:
        os.close(dfd)
    return rows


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
) -> Dict[str, Any]:
    """Capture transcripts for all Paseo agents matching the filter."""
    if isinstance(since_hours, bool) or not isinstance(since_hours, int) or not (1 <= since_hours <= 24 * 30):
        raise ValueError("since_hours must be an integer between 1 and 720")
    c = paseo_client.PaseoClient() if client is None else client
    agents = c.mcp.list_agents(
        include_background=include_background,
        include_archived=include_archived,
        cwd=cwd,
        since_hours=since_hours,
    )
    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for row in agents:
        if not isinstance(row, Mapping):
            continue
        aid = row.get("id") or row.get("agentId")
        if not isinstance(aid, str) or not aid:
            continue
        try:
            results.append(
                capture_agent(aid, client=c, store_dir=store_dir, limit=limit, force=force)
            )
        except Exception as exc:
            errors.append({"agent_id": aid, "error": f"{type(exc).__name__}: {exc}"})
    return {
        "total": len(results) + len(errors),
        "captured": sum(1 for r in results if r["status"] == "captured"),
        "unchanged": sum(1 for r in results if r["status"] == "unchanged"),
        "preserved_existing": sum(1 for r in results if r["status"] == "preserved_existing"),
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
    cap.add_argument("--force", action="store_true", help="Overwrite even if new capture has fewer updates")
    cap.add_argument("--json", action="store_true", help="Emit JSON summary")

    bat = sub.add_parser("batch", help="Capture matching Paseo agents (including archived)")
    bat.add_argument("--no-archived", action="store_true", help="Exclude archived agents")
    bat.add_argument("--no-background", action="store_true", help="Exclude background workspaces")
    bat.add_argument("--cwd", default=None, help="Filter agents by working directory")
    bat.add_argument("--since-hours", type=int, default=24 * 7, help="Lookback window in hours (1-720)")
    bat.add_argument("--limit", type=int, default=None, help="Optional per-agent activity limit")
    bat.add_argument("--force", action="store_true", help="Overwrite even if new capture has fewer updates")
    bat.add_argument("--json", action="store_true", help="Emit JSON summary")

    shw = sub.add_parser("show", help="Print a captured transcript from the store")
    shw.add_argument("agent_id", help="Full Paseo agent ID")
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
                    f"errors={len(res['errors'])}"
                )
            return 1 if res["errors"] else 0
        if args.cmd == "show":
            rec = load_capture(args.agent_id, store_dir=args.store_dir)
            if args.json:
                print(json.dumps(rec, ensure_ascii=False, indent=2))
            else:
                sys.stdout.write(rec["content"])
                if rec["content"] and not rec["content"].endswith("\n"):
                    sys.stdout.write("\n")
            return 0
        if args.cmd == "list":
            rows = list_captures(store_dir=args.store_dir)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for r in rows:
                    title = r.get("title") or ""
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
