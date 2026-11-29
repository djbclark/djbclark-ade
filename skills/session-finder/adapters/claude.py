"""Read Claude Code transcripts and associate them with retained Paseo agents."""
import json
import os
from pathlib import Path
import uuid

from jsonl_session import open_regular, records

AGENT = "claude"
ROOT = Path.home() / ".claude/projects"
PASEO_ROOT = Path.home() / ".paseo/agents"


def _agents(root):
    result = {}
    for path in root.glob("*/*.json"):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            with open_regular(path) as fh:
                data = json.load(fh)
            runtime = data.get("runtimeInfo") or {}
            if data.get("provider") != "claude" or not isinstance(runtime, dict):
                continue
            sid = runtime.get("sessionId")
            if not isinstance(sid, str):
                continue
            # A native session should map to the most recently updated agent.
            candidate = (str(data.get("updatedAt") or ""), str(data.get("id") or ""),
                         str(data.get("title") or ""), str(data.get("cwd") or ""),
                         str(data.get("archivedAt") or ""))
            if candidate > result.get(sid, ("", "", "", "", "")):
                result[sid] = candidate
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return result


def _read(path, agent):
    cwd, title = agent[3], agent[2]
    messages = []
    for entry in records(path):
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
        if text.strip():
            messages.append((role, text.strip()))
    if not title:
        title = " ".join(next((text for role, text in messages if role == "user"), "").split())[:80]
    return cwd, title, messages


def sessions():
    root = Path(os.environ.get("CLAUDE_PROJECTS_DIR", ROOT)).expanduser()
    paseo_root = Path(os.environ.get("PASEO_AGENTS_DIR", PASEO_ROOT)).expanduser()
    agents = _agents(paseo_root)
    for path in root.glob("*/*.jsonl"):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            sid = str(uuid.UUID(path.stem))
            if sid != path.stem:
                continue
            stat = path.stat()
        except (OSError, ValueError):
            continue
        agent = agents.get(sid, ("", "", "", "", ""))
        yield {"key": f"claude:{path.resolve()}", "sid": sid,
               "fp": json.dumps([stat.st_size, stat.st_mtime_ns, agent]),
               "mtime": stat.st_mtime, "paseo_id": agent[1],
               "load": lambda p=path, a=agent: _read(p, a)}
