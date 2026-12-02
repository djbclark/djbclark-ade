#!/usr/bin/env python3
"""Deterministic Paseo transcript capture via the loopback daemon.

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
import codecs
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
import tempfile
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_paseo_client as paseo_client  # noqa: E402

SCHEMA_VERSION = 1
CHUNKED_SCHEMA_VERSION = 2
_CHUNKED_PREFIX = b'{"schema_version":2,'
_CHUNKED_SUFFIX = b',"content_chunks":[\n'
_CHUNK_BYTES = 65536
_MAX_CHUNK_LINE_BYTES = 6 * _CHUNK_BYTES + 32
ENV_MAX_BYTES = "ADE_TRANSCRIPT_CAPTURE_MAX_BYTES"
ENV_CAPTURE_DIR = "ADE_TRANSCRIPT_CAPTURE_DIR"
MAX_CAPTURE_BYTES = 16 * 1024 * 1024
MAX_LIMIT = 100_000
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ANSI_ESC_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


class CaptureError(RuntimeError):
    """Raised when transcript capture or store verification fails."""


class CaptureFileError(CaptureError):
    """The destination could not be opened or failed the file safety checks."""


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


@contextlib.contextmanager
def _open_capture_at(dfd: int, filename: str) -> Iterator[Optional[BinaryIO]]:
    """Open a private regular file relative to dfd without blocking on FIFOs."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(filename, flags, dir_fd=dfd)
    except FileNotFoundError:
        yield None
        return
    except OSError as exc:
        raise CaptureFileError(f"cannot read capture file {filename}: {exc.strerror or exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise CaptureFileError(f"capture file is not a regular file: {filename}")
        if st.st_uid != os.getuid():
            raise CaptureFileError(f"capture file is not owned by current user: {filename}")
        if st.st_mode & 0o077:
            raise CaptureFileError(
                f"capture file has unsafe permissions ({oct(stat.S_IMODE(st.st_mode))}): {filename}"
            )
        yield stream


def _atomic_write_at(dfd: int, filename: str, data: bytes | Iterable[bytes]) -> None:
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
        for chunk in (data,) if isinstance(data, bytes) else data:
            view = memoryview(chunk)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise CaptureError(f"short write to {tmp_name}")
                view = view[n:]
        os.fsync(fd)
    except BaseException:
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


def _validate_existing_metadata(
    obj: Any,
    *,
    expected_agent_id: Optional[str],
    expected_server_id: Optional[str],
) -> None:
    if not isinstance(obj, dict):
        raise CaptureError("existing capture file is not a JSON object")
    if not isinstance(obj.get("agent_id"), str) or (
        expected_agent_id is not None and obj["agent_id"] != expected_agent_id
    ):
        raise CaptureError(
            f"existing capture belongs to different agent_id ({obj.get('agent_id')!r} != {expected_agent_id!r})"
        )
    if expected_server_id is not None and obj.get("server_id") not in (None, expected_server_id):
        raise CaptureError(
            f"existing capture belongs to different server_id ({obj.get('server_id')!r} != {expected_server_id!r})"
        )
    uc = obj.get("update_count")
    if isinstance(uc, bool) or not isinstance(uc, int) or uc < 0:
        raise CaptureError("existing capture has invalid update_count")
    lim = obj.get("limit")
    if lim is not None and (isinstance(lim, bool) or not isinstance(lim, int) or lim < 1):
        raise CaptureError("existing capture has invalid limit")


@contextlib.contextmanager
def _verified_capture_at(
    dfd: int,
    filename: str,
    *,
    expected_agent_id: Optional[str] = None,
    expected_server_id: Optional[str] = None,
) -> Iterator[Optional[tuple[Dict[str, Any], Callable[[], Iterator[str]]]]]:
    """Check the stored content hash using bounded reads for chunked captures."""
    with _open_capture_at(dfd, filename) as stream:
        if stream is None:
            yield None
            return
        try:
            obj, chunks = _decode_capture(stream, filename)
            _validate_existing_metadata(
                obj, expected_agent_id=expected_agent_id, expected_server_id=expected_server_id,
            )
            digest = hashlib.sha256()
            size = 0
            for chunk in chunks():
                raw = chunk.encode("utf-8")
                digest.update(raw)
                size += len(raw)
            if obj.get("content_bytes") != size or obj.get("content_sha256") != digest.hexdigest():
                raise CaptureError("existing capture failed content_bytes/content_sha256 integrity check")
        except (UnicodeError, ValueError) as exc:
            raise CaptureError("existing capture file is not valid UTF-8 JSON") from exc
        yield obj, chunks


def _decode_capture(
    stream: BinaryIO, filename: str,
) -> tuple[Dict[str, Any], Callable[[], Iterator[str]]]:
    first = stream.readline(_MAX_CHUNK_LINE_BYTES)
    if first.startswith(_CHUNKED_PREFIX):
        if not first.endswith(_CHUNKED_SUFFIX):
            raise CaptureError("invalid chunked capture metadata")
        obj = json.loads(first.removesuffix(_CHUNKED_SUFFIX) + b"}")
        content_start = stream.tell()

        def chunks() -> Iterator[str]:
            stream.seek(content_start)
            yield from _read_content_chunks(stream)

        return obj, chunks

    stream.seek(0)
    if os.fstat(stream.fileno()).st_size > MAX_CAPTURE_BYTES:
        raise CaptureFileError(f"capture file exceeds {MAX_CAPTURE_BYTES} bytes: {filename}")
    raw = stream.read(MAX_CAPTURE_BYTES + 1)
    if len(raw) > MAX_CAPTURE_BYTES:
        raise CaptureFileError(f"capture file exceeds {MAX_CAPTURE_BYTES} bytes: {filename}")
    obj = json.loads(raw.decode("utf-8"))
    content = obj.pop("content", None) if isinstance(obj, dict) else None
    if not isinstance(content, str):
        raise CaptureError("existing capture has non-string content")

    def legacy_chunks() -> Iterator[str]:
        # Preserve TTY sanitization across the original content for v1 files.
        yield content

    return obj, legacy_chunks


def _read_content_chunks(stream: BinaryIO) -> Iterator[str]:
    separator = b""
    while True:
        line = stream.readline(_MAX_CHUNK_LINE_BYTES + 1)
        if line == b"]}\n" and not stream.read(1):
            return
        if len(line) > _MAX_CHUNK_LINE_BYTES or not line.endswith(b"\n") or not line.startswith(separator):
            raise CaptureError("invalid chunk in existing capture")
        chunk = json.loads(line[len(separator):])
        if not isinstance(chunk, str):
            raise CaptureError("invalid chunk in existing capture")
        yield chunk
        separator = b","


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


def _stream_activity(
    pages: Iterator[tuple[List[Dict[str, Any]], Optional[str], bool]],
    spool: BinaryIO,
) -> tuple[List[tuple[int, int]], int, Optional[str], bool]:
    spans = []
    count = 0
    mode = None
    has_older = False
    for entries, page_mode, page_has_older in pages:
        has_older = page_has_older
        count += len(entries)
        if page_mode is not None:
            mode = page_mode
        start = spool.tell()
        for line in paseo_client.iter_curated_timeline_lines(entries):
            if spool.tell() != start:
                spool.write(b"\n")
            for offset in range(0, len(line), _CHUNK_BYTES):
                spool.write(line[offset:offset + _CHUNK_BYTES].encode("utf-8"))
            del line
        if spool.tell() != start:
            spans.append((start, spool.tell()))
        del entries
    return spans, count, mode, has_older


def _activity_chunks(
    spool: BinaryIO, spans: List[tuple[int, int]], header: str,
) -> Iterator[str]:
    yield header + "\n\n"
    if not spans:
        yield "No activity to display."
    for index, (start, end) in enumerate(reversed(spans)):
        if index:
            yield "\n"
        spool.seek(start)
        decoder = codecs.getincrementaldecoder("utf-8")()
        while start < end:
            piece = spool.read(min(end - start, _CHUNK_BYTES))
            if not piece:
                raise CaptureError("truncated timeline spool")
            start += len(piece)
            yield decoder.decode(piece, final=start == end)


def _serialize_activity(
    record: Dict[str, Any], chunks: Callable[[], Iterator[str]], max_bytes: Optional[int],
) -> Iterable[bytes]:
    digest = hashlib.sha256()
    size = escaped_size = 0
    for chunk in chunks():
        raw = chunk.encode("utf-8")
        digest.update(raw)
        size += len(raw)
        if max_bytes is not None and size > max_bytes:
            raise CaptureError(f"curated capture exceeded {max_bytes} byte cap")
        escaped_size += len(json.dumps(chunk, ensure_ascii=False).encode("utf-8")) - 2
    record.update(content_bytes=size, content_sha256=digest.hexdigest())
    metadata = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(metadata) + escaped_size + len(b',"content":""}\n') > MAX_CAPTURE_BYTES:
        record["schema_version"] = CHUNKED_SCHEMA_VERSION
        metadata = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(metadata) + len(_CHUNKED_SUFFIX) > _MAX_CHUNK_LINE_BYTES:
            raise CaptureError("chunked capture metadata exceeds its size limit")
        return _encode_content(metadata[:-1], chunks(), chunked=True)
    return _encode_content(metadata[:-1], chunks(), chunked=False)


def _encode_content(metadata: bytes, chunks: Iterator[str], *, chunked: bool) -> Iterator[bytes]:
    if chunked:
        yield metadata + _CHUNKED_SUFFIX
        separator = b""
        for chunk in chunks:
            yield separator + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n"
            separator = b","
        yield b"]}\n"
    else:
        yield metadata + b',"content":"'
        for chunk in chunks:
            yield json.dumps(chunk, ensure_ascii=False).encode("utf-8")[1:-1]
        yield b'"}\n'


def _fetch_mcp_activity(
    c: Any, aid: str, sid: Optional[str], limit: Optional[int],
) -> tuple[str, int, Optional[str], Optional[str]]:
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
    mode_id = activity.get("currentModeId")
    raw_resp_server = activity.get("serverId")
    if sid is not None and isinstance(raw_resp_server, str) and raw_resp_server and raw_resp_server != sid:
        raise CaptureError(f"get_agent_activity returned mismatched serverId ({raw_resp_server!r} != {sid!r})")
    resp_server = raw_resp_server if isinstance(raw_resp_server, str) and raw_resp_server else sid

    return content, raw_count, mode_id if isinstance(mode_id, str) else None, resp_server


def _capture_max_bytes(max_bytes: Optional[int]) -> Optional[int]:
    if max_bytes is None and ENV_MAX_BYTES in os.environ:
        try:
            max_bytes = int(os.environ[ENV_MAX_BYTES])
        except ValueError as exc:
            raise ValueError(f"{ENV_MAX_BYTES} must be a positive integer") from exc
    paseo_client.validate_timeline_max_bytes(max_bytes)
    return max_bytes


def capture_agent(
    agent_id: str,
    *,
    client: Optional[Any] = None,
    store_dir: Optional[Path] = None,
    out_path: Optional[Path] = None,
    limit: Optional[int] = None,
    max_bytes: Optional[int] = None,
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
    cap = _capture_max_bytes(max_bytes)
    c = paseo_client.PaseoClient() if client is None else client
    with contextlib.ExitStack() as stack:
        stream_pages = getattr(c, "iter_agent_timeline_pages", None)
        use_ws = sid is None and stream_pages and not getattr(getattr(c, "target", None), "mcp_only", False)
        if use_ws:
            spool = stack.enter_context(tempfile.TemporaryFile())
            pages = stack.enter_context(contextlib.closing(stream_pages(aid, limit=limit, max_bytes=cap)))
            spans, count, mode, has_older = _stream_activity(pages, spool)
            resp_server = None
            header = paseo_client.timeline_activity_header(count, limit, has_older)

            def chunks() -> Iterator[str]:
                yield from _activity_chunks(spool, spans, header)

        else:
            content, count, mode, resp_server = _fetch_mcp_activity(c, aid, sid, limit)

            def chunks() -> Iterator[str]:
                for offset in range(0, len(content), _CHUNK_BYTES // 4):
                    yield content[offset:offset + _CHUNK_BYTES // 4]

        inspect_row: Optional[Mapping[str, Any]] = None
        if sid is None:
            try:
                inspect_row = c.inspect_agent(aid, cli_shape=False)
            except Exception:  # noqa: BLE001 - inspect is optional metadata
                inspect_row = None
        record = {
            "schema_version": SCHEMA_VERSION,
            "captured_at": now_fn(),
            "agent_id": aid,
            "server_id": resp_server,
            "update_count": count,
            "limit": limit,
            "current_mode_id": mode,
            "metadata": _extract_metadata(inspect_row),
        }
        payload = _serialize_activity(record, chunks, cap)
        return _publish_capture(
            record, payload if use_ws else b"".join(payload), store_dir=store_dir, out_path=out_path, sid=sid,
            force=force, lock_timeout=lock_timeout,
        )


def _publish_capture(
    record: Dict[str, Any],
    payload: bytes | Iterable[bytes],
    *,
    store_dir: Optional[Path],
    out_path: Optional[Path],
    sid: Optional[str],
    force: bool,
    lock_timeout: Optional[float],
) -> Dict[str, Any]:
    aid = record["agent_id"]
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
            try:
                with _verified_capture_at(
                    dfd, target_name, expected_agent_id=aid, expected_server_id=sid,
                ) as previous:
                    existing = previous[0] if previous else None
                del previous
            except CaptureFileError:
                raise
            except CaptureError:
                if not force:
                    raise
                existing = None
            if existing is not None and not force:
                if _is_coverage_downgrade(
                    existing, new_limit=record["limit"], new_count=record["update_count"],
                    new_bytes=record["content_bytes"],
                ):
                    return _summary_of(existing, full_path, "preserved_existing")
                if all(
                    existing.get(key) == record[key]
                    for key in ("content_sha256", "update_count", "limit")
                ):
                    return _summary_of(existing, full_path, "unchanged")
            _atomic_write_at(dfd, target_name, payload)
            return _summary_of(record, full_path, "captured")
    finally:
        os.close(dfd)


@contextlib.contextmanager
def _open_stored_capture(
    agent_id: str, server_id: Optional[str], store_dir: Optional[Path],
) -> Iterator[tuple[Dict[str, Any], Callable[[], Iterator[str]]]]:
    aid = validate_agent_id(agent_id)
    sid = validate_server_id(server_id)
    target_dir = default_capture_dir() if store_dir is None else store_dir
    dfd = _open_dir(target_dir, create=False, require_private=True)
    try:
        with _verified_capture_at(
            dfd, capture_filename(aid, server_id=sid), expected_agent_id=aid,
            expected_server_id=sid,
        ) as capture:
            if capture is None:
                raise FileNotFoundError(f"no captured transcript for {aid} in {target_dir}")
            yield capture
    finally:
        os.close(dfd)


def load_capture(
    agent_id: str,
    *,
    server_id: Optional[str] = None,
    store_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return the full capture as a dict for callers that need it in memory."""
    with _open_stored_capture(agent_id, server_id, store_dir) as (record, chunks):
        return {**record, "content": "".join(chunks())}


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
                with _verified_capture_at(dfd, name) as capture:
                    if capture is not None:
                        rows.append(_summary_of(capture[0], target_dir / name, "stored"))
                del capture
            except CaptureError:
                continue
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
    max_bytes: Optional[int] = None,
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
    cap = _capture_max_bytes(max_bytes)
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
                capture_agent(aid, client=c, store_dir=store_dir, limit=limit, max_bytes=cap, force=force)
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
        description="Capture and inspect Paseo agent transcripts.",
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

    for command in (cap, bat):
        command.add_argument(
            "--max-bytes", type=int, help=f"Positive per-agent byte cap (overrides {ENV_MAX_BYTES})",
        )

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
                max_bytes=args.max_bytes,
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
                max_bytes=args.max_bytes,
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
            with _open_stored_capture(args.agent_id, args.server_id, args.store_dir) as (record, chunks):
                if args.json:
                    metadata = json.dumps(record, ensure_ascii=False, indent=2).removesuffix("\n}")
                    sys.stdout.write(metadata + ',\n  "content": "')
                    for chunk in chunks():
                        sys.stdout.write(json.dumps(chunk, ensure_ascii=False)[1:-1])
                    print('"\n}')
                else:
                    sanitize = not args.raw and sys.stdout.isatty()
                    last = ""
                    for chunk in chunks():
                        text = _sanitize_for_tty(chunk) if sanitize else chunk
                        sys.stdout.write(text)
                        last = text[-1:] or last
                    if last and last != "\n":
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
