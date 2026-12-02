#!/usr/bin/env python3
"""UserPromptSubmit hook: warn a woken predecessor that it has already handed off.

When `ade-self-session handoff` spawns a successor and `finish` later stalls or blocks
(or before `finish` archives the predecessor), an operator approval or peer message can
wake the predecessor tab. Because Claude Code surfaces `UserPromptSubmit` stdout directly
to the model as a system reminder before any tool call runs, this hook reads
`$ADE_SELF_SESSION_STATE/handoff-$PASEO_AGENT_ID.json` (O(1), no subprocess, no network)
and immediately warns the predecessor not to run host writes, deploys, or edits without
coordinating with its successor or getting explicit operator confirmation.

Always exits 0 and swallows unexpected errors: a hook bug must never block a prompt.
"""
# ruff: noqa: BLE001
from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

MAX_RECORD_BYTES = 256 * 1024
ACTIVE_HANDOFF_STATUSES = frozenset({
    "awaiting-ack",
    "ack-pending-turn",
    "acknowledged",
    "archive-unknown",
    "archived",
})
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _state_dir(env: dict[str, str]) -> Path:
    raw = (env.get("ADE_SELF_SESSION_STATE") or "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".local/state/djbclark-ade/self-session"


def _paseo_home(env: dict[str, str]) -> str:
    raw = (env.get("PASEO_HOME") or "").strip()
    p = Path(raw) if raw else (Path.home() / ".paseo")
    try:
        return str(p.expanduser().resolve())
    except OSError:
        return str(p.expanduser())


def _read_regular_json(path: Path) -> dict[str, Any] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_RECORD_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, MAX_RECORD_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_RECORD_BYTES:
                return None
        data = json.loads(b"".join(chunks).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None
    finally:
        os.close(fd)


def build_warning(env: dict[str, str]) -> str | None:
    my_id = (env.get("PASEO_AGENT_ID") or "").strip()
    if not my_id or not UUID_RE.fullmatch(my_id):
        return None
    rec_path = _state_dir(env) / f"handoff-{my_id}.json"
    record = _read_regular_json(rec_path)
    if not record:
        return None
    if record.get("kind") != "handoff" or record.get("predecessor") != my_id:
        return None
    status = str(record.get("status") or "").strip()
    if status not in ACTIVE_HANDOFF_STATUSES:
        return None
    successor = str(record.get("successor") or "").strip()
    if not successor or successor == my_id or not UUID_RE.fullmatch(successor):
        return None
    rec_home = str(record.get("home") or "").strip()
    if rec_home:
        try:
            rec_home_norm = str(Path(rec_home).expanduser().resolve())
        except OSError:
            rec_home_norm = rec_home
        if rec_home_norm != _paseo_home(env):
            return None
    token = str(record.get("token") or "").strip() or "?"
    my_short = my_id[:7]
    succ_short = successor[:7]
    return (
        f"[handed-off-predecessor-guard] STOP — THIS SESSION {my_short} ({my_id}) HAS ALREADY HANDED OFF "
        f"TO SUCCESSOR {succ_short} ({successor}) (status={status}, token={token}, record={rec_path}).\n"
        f"Do NOT start new project edits, commits, deploys, or host writes without first checking with "
        f"successor {succ_short} ({successor}) or receiving explicit operator confirmation to override the handoff. "
        f"If you were woken by an operator approval meant for the active lead, tell the operator this is the "
        f"handed-off predecessor tab and relay/coordinate with {succ_short} ({successor}) rather than duplicating work."
    )


def main() -> int:
    try:
        # Drain hook stdin without failing if empty or non-JSON.
        if not sys.stdin.isatty():
            sys.stdin.read(65536)
        msg = build_warning(dict(os.environ))
        if msg:
            print(msg)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
