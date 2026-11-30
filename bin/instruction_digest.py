"""Deterministic SHA-256 digest of active agent instruction files (Issue #1106).

Pure stdlib, read-only, zero subprocesses. Computes per-file SHA-256 hashes and one
combined SHA-256 over the active global (`~`) and repository instruction files so any
seat or handoff record can prove which ruleset was in force without a central authority.
"""
from __future__ import annotations

import glob
import hashlib
import os
import stat
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
READ_CAP = 2 << 20  # 2 MiB per file cap (matches bin/instruction-lint)


def _read_regular_bytes(path: str) -> tuple[bytes | None, str | None]:
    """Read up to READ_CAP bytes from a regular file (following symlinks via realpath).

    Returns (bytes, None) on success or (None, reason) when skipped/unreadable.
    """
    try:
        st = os.stat(path)
    except OSError as exc:
        return None, f"stat failed: {type(exc).__name__}"
    if not stat.S_ISREG(st.st_mode):
        return None, "not a regular file"
    if st.st_size > READ_CAP:
        return None, f"exceeds {READ_CAP} byte cap"
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
    except OSError as exc:
        return None, f"open failed: {type(exc).__name__}"
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, "not a regular file"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, READ_CAP + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > READ_CAP:
                return None, f"exceeds {READ_CAP} byte cap"
            chunks.append(chunk)
        return b"".join(chunks), None
    except OSError as exc:
        return None, f"read failed: {type(exc).__name__}"
    finally:
        os.close(fd)


def _collect_dir_candidates(base_dir: str, scope: str, prefix: str) -> list[tuple[str, str, str, str]]:
    """Return ordered `(scope, label, abs_path, base_real)` candidates for default instruction files under `base_dir`."""
    base_real = os.path.realpath(base_dir)
    out: list[tuple[str, str, str, str]] = []
    for name in DEFAULT_FILES:
        abs_path = os.path.join(base_dir, name)
        if os.path.lexists(abs_path):
            out.append((scope, f"{prefix}{name}", abs_path, base_real))
    mdc_glob = os.path.join(glob.escape(base_dir), ".cursor", "rules", "*.mdc")
    for abs_path in sorted(glob.glob(mdc_glob)):
        rel = os.path.relpath(abs_path, base_dir).replace(os.sep, "/")
        out.append((scope, f"{prefix}{rel}", abs_path, base_real))
    return out


def _within_base(real_path: str, base_real: str) -> bool:
    return real_path == base_real or real_path.startswith(base_real.rstrip(os.sep) + os.sep)


def _is_instruction_filename(real_path: str) -> bool:
    base = os.path.basename(real_path)
    return base in DEFAULT_FILES or base.endswith(".mdc")


def compute_instruction_digest(
    root: str | os.PathLike[str],
    *,
    home: str | os.PathLike[str] | None = None,
    include_home: bool = True,
    extra_files: list[str] | None = None,
) -> dict[str, Any]:
    """Compute per-file and combined SHA-256 digests over active instruction files.

    Two checkouts or worktrees of the same repository with identical home and repo
    instruction file contents produce the exact same `combined_sha256` (hashed over
    `(scope, label, file_sha256)` rather than worktree paths). Deduplication by realpath
    is scoped per `(scope, realpath)` so home symlinks into a primary checkout never drop
    the repo-scope file relative to a worktree. Default-collected symlinks whose realpath
    escapes their scope root (`~` for home, `--root` for repo) are allowed only when the
    target basename is itself an instruction-file name (`AGENTS.md`, `CLAUDE.md`,
    `GEMINI.md`, or `*.mdc`, e.g. shared sibling `~/src/cfengine-all/AGENTS.md`); all
    other out-of-root targets (secrets, keys, device nodes) are skipped fail-closed.
    """
    abs_root = os.path.abspath(os.path.expanduser(str(root)))
    if not os.path.isdir(abs_root):
        raise ValueError(f"root is not a directory: {abs_root}")

    candidates: list[tuple[str, str, str, str | None]] = []
    if extra_files:
        for raw in extra_files:
            expanded = os.path.abspath(os.path.expanduser(raw))
            if not os.path.exists(expanded):
                raise ValueError(f"file does not exist: {raw}")
            if os.path.isdir(expanded):
                raise ValueError(f"is a directory: {raw}")
            try:
                rel = os.path.relpath(expanded, abs_root).replace(os.sep, "/")
                label = os.path.realpath(expanded) if (rel == ".." or rel.startswith("../")) else rel
            except ValueError:
                label = os.path.realpath(expanded)
            candidates.append(("explicit", label, expanded, None))
    else:
        if include_home:
            abs_home = os.path.abspath(os.path.expanduser(str(home) if home is not None else "~"))
            if os.path.isdir(abs_home) and os.path.realpath(abs_home) != os.path.realpath(abs_root):
                candidates.extend(_collect_dir_candidates(abs_home, "home", "~/"))
        candidates.extend(_collect_dir_candidates(abs_root, "repo", ""))

    seen_real: dict[tuple[str, str], str] = {}
    entries: list[dict[str, Any]] = []
    skipped: list[str] = []

    for scope, label, abs_path, base_real in candidates:
        if not os.path.exists(abs_path):
            skipped.append(f"{label}: broken link")
            continue
        real = os.path.realpath(abs_path)
        if base_real is not None and not _within_base(real, base_real) and not _is_instruction_filename(real):
            skipped.append(f"{label}: target outside {scope} root")
            continue
        dedup_key = (scope, real)
        if dedup_key in seen_real:
            skipped.append(f"{label}: same file as {seen_real[dedup_key]}")
            continue
        data, err = _read_regular_bytes(real)
        if data is None:
            if extra_files:
                raise ValueError(f"cannot read {label}: {err}")
            skipped.append(f"{label}: {err}")
            continue
        seen_real[dedup_key] = label
        digest = hashlib.sha256(data).hexdigest()
        entries.append({
            "scope": scope,
            "label": label,
            "path": real,
            "sha256": digest,
            "bytes": len(data),
        })

    entries.sort(key=lambda e: (e["scope"], e["label"]))
    combined = hashlib.sha256()
    for e in entries:
        combined.update(f"{e['scope']}:{e['label']}\0{e['sha256']}\n".encode("utf-8"))

    return {
        "schema_version": SCHEMA_VERSION,
        "root": abs_root,
        "combined_sha256": combined.hexdigest(),
        "file_count": len(entries),
        "files": entries,
        "skipped": skipped,
    }
