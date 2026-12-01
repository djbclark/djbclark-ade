"""Read Claude Code transcripts and associate them with retained Paseo agents."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import uuid

from jsonl_session import open_regular

AGENT = "claude"
ROOT = Path.home() / ".claude/projects"
PASEO_ROOT = Path.home() / ".paseo/agents"
METADATA_BYTES = 512 * 1024
METADATA_SCAN_BYTES = 256 * 1024 * 1024
METADATA_SCAN_FILES = 30_000
RECORD_BYTES = 8 * 1024 * 1024
TRANSCRIPT_BYTES = 128 * 1024 * 1024
MESSAGE_CHARS = 256 * 1024
TRANSCRIPT_CHARS = 16 * 1024 * 1024
TRANSCRIPT_RECORDS = 100_000


@contextmanager
def _directory(path, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _source_files(root, suffix):
    """Yield open regular files under a pinned root and project directory."""
    try:
        with _directory(root) as root_fd, os.scandir(root_fd) as buckets:
            for bucket in buckets:
                try:
                    with _directory(bucket.name, dir_fd=root_fd) as bucket_fd, os.scandir(bucket_fd) as files:
                        for entry in files:
                            if not entry.name.endswith(suffix):
                                continue
                            try:
                                with open_regular(entry.name, dir_fd=bucket_fd) as fh:
                                    yield root / bucket.name / entry.name, fh
                            except OSError:
                                continue
                except OSError:
                    continue
    except FileNotFoundError:
        return


def _uuid(value):
    if isinstance(value, str):
        try:
            return str(uuid.UUID(value)) == value
        except ValueError:
            pass
    return False


def _paseo_session_id(data):
    for key in ("persistence", "runtimeInfo"):
        block = data.get(key)
        sid = block.get("sessionId") if isinstance(block, dict) else None
        if _uuid(sid):
            return sid
    return None


def _agents(root):
    result = {}
    total_bytes = 0
    for number, (_, fh) in enumerate(_source_files(root, ".json"), 1):
        if number > METADATA_SCAN_FILES:
            raise ValueError("Paseo metadata exceeds scan file budget")
        try:
            raw = fh.read(METADATA_BYTES + 1)
        except OSError:
            continue
        total_bytes += len(raw)
        if total_bytes > METADATA_SCAN_BYTES:
            raise ValueError("Paseo metadata exceeds scan byte budget")
        try:
            if len(raw) > METADATA_BYTES:
                continue
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or data.get("provider") != "claude":
                continue
            sid = _paseo_session_id(data)
            agent_id = data.get("id")
            if sid is None or not _uuid(agent_id):
                continue
            fields = tuple(data.get(key) or "" for key in ("updatedAt", "title", "cwd"))
            if any(not isinstance(value, str) for value in fields):
                continue
            if any(len(value.encode("utf-8")) > limit
                   for value, limit in zip(fields, (64, 512, 4096), strict=False)):
                continue
            updated, title, cwd = fields
            candidate = (updated, agent_id, title, cwd)
            if candidate > result.get(sid, ("", "", "", "")):
                result[sid] = candidate
        except (OSError, ValueError, RecursionError):
            continue
    return result


def _read(path, fh, agent, snapshot):
    cwd, title = agent[3], agent[2]
    messages, records, total_bytes, total_chars = [], 0, 0, 0
    if snapshot.st_size > TRANSCRIPT_BYTES:
        raise ValueError("Claude transcript exceeds byte budget")
    while raw := fh.readline(RECORD_BYTES + 1):
        records += 1
        total_bytes += len(raw)
        if (len(raw) > RECORD_BYTES or total_bytes > TRANSCRIPT_BYTES
                or records > TRANSCRIPT_RECORDS):
            raise ValueError("Claude transcript exceeds record or byte budget")
        if not raw.strip():
            continue
        entry = json.loads(raw.decode("utf-8"))
        if not isinstance(entry, dict):
            raise ValueError("Claude session record is not a JSON object")
        role = entry.get("type")
        message = entry.get("message")
        if role not in ("user", "assistant") or not isinstance(message, dict):
            continue
        if not cwd and isinstance(entry.get("cwd"), str):
            cwd = entry["cwd"]
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(block["text"] for block in content
                             if isinstance(block, dict) and block.get("type") == "text"
                             and isinstance(block.get("text"), str))
        else:
            continue
        text = text.strip()
        if text:
            total_chars += len(text)
            if len(text) > MESSAGE_CHARS or total_chars > TRANSCRIPT_CHARS:
                raise ValueError("Claude transcript exceeds indexed text budget")
            messages.append((role, text))
    current = os.fstat(fh.fileno())
    named = path.stat(follow_symlinks=False)
    if (current.st_size, current.st_mtime_ns) != (snapshot.st_size, snapshot.st_mtime_ns):
        raise ValueError("Claude transcript changed during refresh")
    if (named.st_dev, named.st_ino) != (snapshot.st_dev, snapshot.st_ino):
        raise ValueError("Claude transcript moved during refresh")
    if not title:
        title = " ".join(next((text for role, text in messages if role == "user"), "").split())[:80]
    return cwd, title, messages


def sessions():
    root = Path(os.environ.get("CLAUDE_PROJECTS_DIR", ROOT)).expanduser().absolute()
    paseo_root = Path(os.environ.get("PASEO_AGENTS_DIR", PASEO_ROOT)).expanduser()
    agents = _agents(paseo_root)
    for path, fh in _source_files(root, ".jsonl"):
        sid = path.stem
        if not _uuid(sid):
            continue
        snapshot = os.fstat(fh.fileno())
        agent = agents.get(sid, ("", "", "", ""))
        fingerprint = json.dumps([snapshot.st_dev, snapshot.st_ino, snapshot.st_size,
                                  snapshot.st_mtime_ns, agent])
        yield {"key": f"claude:{path}", "sid": sid,
               "fp": hashlib.sha256(fingerprint.encode("ascii")).hexdigest(),
               "mtime": snapshot.st_mtime, "paseo_id": agent[1], "paseo_updated": agent[0],
               "load": lambda p=path, f=fh, a=agent, s=snapshot: _read(p, f, a, s)}
