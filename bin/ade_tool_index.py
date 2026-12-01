"""Deterministic, read-only cross-repo tool & skill indexer, finder, and duplication census (Issue #1090).

Stdlib-only, never executes any indexed file, never makes network calls.
Follows the exit-code and `--json` conventions of `bin/mcp-registry` and `bin/mcp-find`.
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

SCHEMA_VERSION = 1
MAX_HEAD_BYTES = 8192
MAX_CACHE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_DEPTH = 6
DEFAULT_CACHE_REL = Path(".cache/tool-index/tools.json")
CACHE_ENV = "ADE_TOOL_INDEX_CACHE"

EXIT_OK = 0
EXIT_NO_MATCH = 1
EXIT_ERROR = 2

_SKIP_WALK_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "target", "dist", "build",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "tests", "test", "fixtures", "vendor", "third_party", "Pods",
})
_TOOL_DIR_NAMES = frozenset({"bin", "tools", "helpers"})
_NESTED_SUBTREE_NAMES = frozenset({"tools", "helpers", "agents"})

_CHECKER_RE = re.compile(r"\b(?:verify|verifier|check|checker|lint|linter|guard|gate|audit|scan|scanner|validate)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_USAGE_RE = re.compile(r"^\s*(?:[#/*-]+\s*)?usage\s*:\s*(.*)$", re.IGNORECASE)
_SOLVES_RE = re.compile(r"^\s*(?:[#/*-]+\s*)?solves\s*:\s*(.*)$", re.IGNORECASE)
_META_FILLER_TOKENS = frozenset({"issue", "issues", "pr", "prs", "todo", "fixme", "note", "helper", "helpers", "wrapper", "utility", "utilities"})
_FM_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_PY_EXEC_REF_RE = re.compile(
    r"""with_name\(\s*["']([^"'\n]+)["']\s*\)|from\s+([A-Za-z_][A-Za-z0-9_]*)(?:\.[A-Za-z0-9_.]*)?\s+import\b|import\s+([A-Za-z_][A-Za-z0-9_]*)"""
)
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BIDI_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_WS_RE = re.compile(r"\s+")

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for",
    "from", "has", "have", "in", "into", "is", "it", "its", "no", "not", "of",
    "on", "one", "only", "or", "out", "over", "run", "runs", "script", "scripts",
    "that", "the", "their", "this", "to", "tool", "tools", "under", "use", "used",
    "using", "via", "when", "with", "without", "ade", "bin", "cli", "py", "sh",
    "file", "files", "path", "paths", "read", "write", "mode", "json", "exit",
})

_QUERY_STOPWORDS = frozenset({
    "a", "actually", "all", "already", "also", "an", "and", "any", "appear", "appears",
    "are", "as", "at", "be", "being", "but", "by", "can", "could", "did", "do", "does",
    "every", "for", "from", "get", "has", "have", "how", "if", "in", "into", "is", "it",
    "its", "just", "make", "me", "my", "no", "not", "of", "on", "one", "only", "or",
    "other", "out", "real", "run", "says", "should", "so", "some", "sure", "than",
    "that", "the", "their", "them", "there", "these", "they", "this", "to", "up",
    "use", "used", "using", "want", "was", "we", "were", "what", "when", "where",
    "which", "who", "why", "will", "with", "without", "would", "you", "your",
})

_STEM_ALIASES = {
    "verifier": "verif", "verifiers": "verif", "verify": "verif", "verifies": "verif", "verified": "verif", "verifying": "verif",
    "validator": "valid", "validators": "valid", "validate": "valid", "validates": "valid", "validated": "valid", "validation": "valid",
    "checker": "check", "checkers": "check", "checks": "check", "checked": "check", "checking": "check",
    "linter": "lint", "linters": "lint", "lints": "lint", "linting": "lint",
    "scanner": "scan", "scanners": "scan", "scans": "scan", "scanning": "scan", "scanned": "scan",
    "summary": "summar", "summaries": "summar", "summarize": "summar", "summarizes": "summar", "summarized": "summar",
    "quote": "quot", "quotes": "quot", "quoted": "quot", "quoting": "quot",
    "cite": "cit", "cites": "cit", "cited": "cit", "citing": "cit", "citation": "cit", "citations": "cit",
    "transcript": "transcript", "transcripts": "transcript",
    "duplicate": "duplic", "duplicates": "duplic", "duplication": "duplic", "dedup": "duplic",
    "collision": "collis", "collisions": "collis",
    "archive": "archiv", "archived": "archiv", "archiving": "archiv", "unarchive": "archiv",
    "handoff": "handoff", "handoffs": "handoff",
    "pointer": "point", "pointers": "point",
    "ledger": "ledg", "ledgers": "ledg",
    "rule": "rul", "rules": "rul", "ruling": "rul", "rulings": "rul",
    "invent": "invent", "invented": "invent", "invents": "invent",
}


def _stem(tok: str) -> str:
    """Lightweight deterministic English stemmer for keyword search (stdlib-only, no NLP deps)."""
    if tok in _STEM_ALIASES:
        return _STEM_ALIASES[tok]
    if len(tok) > 5 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 5 and tok.endswith("ied"):
        return tok[:-3] + "y"
    if len(tok) > 6 and tok.endswith("ing"):
        return tok[:-3]
    if len(tok) > 5 and tok.endswith("ers"):
        return tok[:-3]
    if len(tok) > 4 and tok.endswith("ed"):
        return tok[:-2]
    if len(tok) > 4 and tok.endswith(("sses", "zzes", "ches", "shes", "xes")):
        return tok[:-2]
    if len(tok) > 4 and tok.endswith("es"):
        return tok[:-1]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok

_SKIP_COMMENT_PREFIXES = (
    "#!",
    "# -*-",
    "# coding:",
    "# shellcheck",
    "# ruff:",
    "# type:",
    "# noqa",
    "# pylint:",
    "# fmt:",
    "// eslint",
    "// @ts-",
    "/* eslint",
)


class ToolIndexError(RuntimeError):
    """Raised on unreadable inputs, invalid cache, or usage errors (exit 2)."""


def default_cache_path(env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    raw = (e.get(CACHE_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / DEFAULT_CACHE_REL


def _read_head_bytes(path: Path, *, max_bytes: int = MAX_HEAD_BYTES) -> tuple[bytes | None, bool, str | None]:
    """Safely read up to `max_bytes` from a regular file (resolving symlinks once, never blocking on FIFOs).

    Returns `(data_or_None, is_executable, error_reason_or_None)`.
    """
    try:
        lst = os.lstat(path)
    except OSError as exc:
        return None, False, f"lstat failed: {exc.strerror or exc}"

    target = path
    if stat.S_ISLNK(lst.st_mode):
        try:
            target = Path(os.path.realpath(path))
            tst = os.lstat(target)
        except OSError as exc:
            return None, False, f"dangling or unreadable symlink: {exc.strerror or exc}"
        if not stat.S_ISREG(tst.st_mode):
            return None, False, "symlink target is not a regular file"
    elif not stat.S_ISREG(lst.st_mode):
        return None, False, "not a regular file"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.fspath(target), flags)
    except OSError as exc:
        return None, False, f"open failed: {exc.strerror or exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, False, "not a regular file"
        executable = bool(st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
        chunks: list[bytes] = []
        total = 0
        while total < max_bytes:
            chunk = os.read(fd, max_bytes - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks), executable, None
    except OSError as exc:
        return None, False, f"read failed: {exc.strerror or exc}"
    finally:
        os.close(fd)


def _extract_usage(lines: Sequence[str]) -> str:
    for idx, line in enumerate(lines[:100]):
        m = _USAGE_RE.match(line)
        if m:
            rest = m.group(1).strip()
            if rest:
                return rest[:240]
            if idx + 1 < len(lines):
                nxt = lines[idx + 1].lstrip("#/* \t").strip()
                if nxt:
                    return nxt[:240]
    return ""


def _extract_solves(lines: Sequence[str]) -> str:
    for idx, line in enumerate(lines[:100]):
        m = _SOLVES_RE.match(line)
        if m:
            rest = m.group(1).strip()
            if rest:
                return rest[:240]
            if idx + 1 < len(lines):
                nxt = lines[idx + 1].lstrip("#/* \t").strip()
                if nxt:
                    return nxt[:240]
    return ""


def _extract_python_docstring(text: str) -> str:
    try:
        tree = ast.parse(text)
        doc = ast.get_docstring(tree)
        if doc:
            return doc
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        pass
    # Truncated 8 KiB head fallback: scan past shebang/comments/blank lines for leading triple-quoted literal.
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s or s.startswith("#"):
            i += 1
            continue
        break
    if i >= len(lines):
        return ""
    rest = "\n".join(lines[i:])
    m = re.match(r'^(?:[rRuUfFbB]{0,2})("""|\'\'\')', rest)
    if not m:
        return ""
    quote = m.group(1)
    body = rest[m.end():]
    end = body.find(quote)
    return body[:end] if end != -1 else body


def _extract_skill_frontmatter(text: str) -> tuple[str, str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return "", "", _extract_solves(lines)
    fm_lines: list[str] = []
    body_start = len(lines)
    for idx, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            body_start = idx + 1
            break
        fm_lines.append(line)
    name = ""
    desc = ""
    solves = ""
    i = 0
    while i < len(fm_lines):
        m = _FM_KEY_RE.match(fm_lines[i])
        if not m:
            i += 1
            continue
        key = m.group(1).lower()
        val = m.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            block: list[str] = []
            i += 1
            while i < len(fm_lines) and (fm_lines[i].startswith((" ", "\t")) or not fm_lines[i].strip()):
                if fm_lines[i].strip():
                    block.append(fm_lines[i].strip())
                i += 1
            val = " ".join(block)
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            i += 1
        if key == "name" and not name:
            name = val.strip()
        elif key == "description" and not desc:
            desc = val.strip()
        elif key == "solves" and not solves:
            solves = val.strip()
    if not solves:
        solves = _extract_solves(lines[body_start:])
    return name, desc[:400], solves[:240]


def _extract_comment_description(lines: Sequence[str]) -> str:
    for line in lines[:40]:
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if any(low.startswith(p) for p in _SKIP_COMMENT_PREFIXES):
            continue
        if s.startswith("#"):
            body = s.lstrip("#").strip()
            if body and not set(body) <= set("-=_*#"):
                return body[:300]
            continue
        if s.startswith("//"):
            body = s.lstrip("/").strip()
            if body and not set(body) <= set("-=_*/"):
                return body[:300]
            continue
        if s.startswith("/*") or s.startswith("*"):
            body = s.lstrip("/*").rstrip("*/").strip()
            if body and not set(body) <= set("-=_*/"):
                return body[:300]
            continue
        # Reached code before any descriptive comment.
        break
    return ""


def _first_non_empty_line(text: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s:
            return s[:300]
    return ""


def _parse_tool_metadata(path: Path, raw: bytes, executable: bool) -> dict[str, Any]:
    if b"\x00" in raw:
        return {
            "kind": "binary" if executable else "file",
            "executable": executable,
            "shebang": "",
            "description": "",
            "solves": "",
            "usage": "",
            "wrapper_refs": [],
            "line_count_head": 0,
        }
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    shebang = lines[0].strip() if lines and lines[0].startswith("#!") else ""
    is_python = path.suffix == ".py" or "python" in shebang.lower()
    usage = _extract_usage(lines)
    solves = ""
    description = ""
    wrapper_refs: list[str] = []

    if is_python:
        doc = _extract_python_docstring(text)
        if doc:
            doc_lines = doc.splitlines()
            description = _first_non_empty_line(doc)
            solves = _extract_solves(doc_lines)
            if not usage:
                usage = _extract_usage(doc_lines)
        if not description:
            description = _extract_comment_description(lines)
        if not solves:
            solves = _extract_solves(lines)
        for m in _PY_EXEC_REF_RE.finditer(text):
            ref = m.group(1) or m.group(2) or m.group(3)
            if ref:
                wrapper_refs.append(ref)
    else:
        description = _extract_comment_description(lines)
        solves = _extract_solves(lines)

    kind = "script" if executable else ("module" if path.suffix in (".py", ".mjs", ".js", ".ts") else "file")
    return {
        "kind": kind,
        "executable": executable,
        "shebang": _sanitize_display(shebang)[:160],
        "description": _sanitize_display(description)[:300],
        "solves": _sanitize_display(solves)[:240],
        "usage": _sanitize_display(usage)[:240],
        "wrapper_refs": wrapper_refs,
        "line_count_head": len(lines),
    }


def _discover_repo_tool_dirs(
    repo: Path,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    unreadable_out: list[dict[str, str]] | None = None,
) -> list[Path]:
    """Walk `repo` safely (followlinks=False, bounded to `max_depth`) to find nested bin/, tools/, helpers/, and agents/ tool dirs."""
    found: list[Path] = []
    repo_str = os.fspath(repo)

    def _on_walk_err(exc: OSError) -> None:
        if unreadable_out is not None:
            unreadable_out.append({"path": str(exc.filename or repo_str), "error": str(exc.strerror or exc)})

    try:
        for dirpath, dirnames, _ in os.walk(repo_str, topdown=True, onerror=_on_walk_err, followlinks=False):
            rel = os.path.relpath(dirpath, repo_str)
            parts = () if rel == "." else tuple(Path(rel).parts)
            depth = len(parts)
            if depth > 0:
                name = parts[-1]
                # Collect any bin/, tools/, helpers/ directory, or any directory inside tools/, helpers/, or agents/.
                if name in _TOOL_DIR_NAMES or any(p in _NESTED_SUBTREE_NAMES for p in parts):
                    found.append(Path(dirpath))
            if depth >= max_depth:
                dirnames[:] = []
                continue
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SKIP_WALK_DIRS
                and not d.startswith(".")
                and not d.endswith(("-wt", "-worktrees"))
                and not os.path.islink(os.path.join(dirpath, d))
            )
    except OSError as exc:
        _on_walk_err(exc)
    return found


def _default_roots(
    home: Path,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    unreadable_out: list[dict[str, str]] | None = None,
) -> tuple[list[Path], list[Path]]:
    tool_dirs: list[Path] = []
    for parent_name in ("src", "ops"):
        parent = home / parent_name
        if not parent.is_dir():
            continue
        try:
            children = sorted(parent.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if child.name.startswith(".") or child.name.endswith(("-wt", "-worktrees")):
                continue
            if not child.is_dir():
                continue
            tool_dirs.extend(_discover_repo_tool_dirs(child, max_depth=max_depth, unreadable_out=unreadable_out))

    skill_dirs: list[Path] = []
    for rel in (
        Path(".agents/skills"),
        Path(".claude/skills"),
        Path(".gemini/skills"),
        Path(".pi/agent/skills"),
    ):
        cand = home / rel
        if cand.is_dir():
            skill_dirs.append(cand)
    return tool_dirs, skill_dirs


def _repo_roots(
    repos: Sequence[Path],
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    unreadable_out: list[dict[str, str]] | None = None,
) -> tuple[list[Path], list[Path]]:
    tool_dirs: list[Path] = []
    skill_dirs: list[Path] = []
    for repo in repos:
        r = repo.expanduser()
        if not r.is_dir():
            raise ToolIndexError(f"--repo directory does not exist: {r}")
        tool_dirs.extend(_discover_repo_tool_dirs(r, max_depth=max_depth, unreadable_out=unreadable_out))
        sk = r / "skills"
        if sk.is_dir():
            skill_dirs.append(sk)
    return tool_dirs, skill_dirs


def _snake_module_name(name: str) -> str:
    base = name[:-3] if name.endswith(".py") else name
    return base.replace("-", "_") + ".py"


def _path_within_any(real_path: str, allowed_roots: Sequence[str]) -> bool:
    for root in allowed_roots:
        if real_path == root or real_path.startswith(root + os.sep):
            return True
    return False


def build_index(
    *,
    repos: Sequence[Path] = (),
    tool_dirs: Sequence[Path] = (),
    skill_dirs: Sequence[Path] = (),
    home: Path | None = None,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> dict[str, Any]:
    """Scan explicit roots read-only, dedup by realpath, collapse wrappers+modules, return deterministic index."""
    if max_depth < 1:
        raise ToolIndexError("--max-depth must be >= 1")
    eff_home = (home or Path.home()).expanduser()
    resolved_tool_dirs: list[Path] = []
    resolved_skill_dirs: list[Path] = []
    allowed_tool_roots: list[str] = []
    unreadable: list[dict[str, str]] = []

    if repos:
        rt, rs = _repo_roots(repos, max_depth=max_depth, unreadable_out=unreadable)
        resolved_tool_dirs.extend(rt)
        resolved_skill_dirs.extend(rs)
        allowed_tool_roots.extend(os.path.realpath(r.expanduser()) for r in repos)
    for d in tool_dirs:
        p = d.expanduser()
        if not p.is_dir():
            raise ToolIndexError(f"--root directory does not exist: {p}")
        resolved_tool_dirs.append(p)
        allowed_tool_roots.append(os.path.realpath(p))
    for d in skill_dirs:
        p = d.expanduser()
        if not p.is_dir():
            raise ToolIndexError(f"--skills-dir directory does not exist: {p}")
        resolved_skill_dirs.append(p)
    if not repos and not tool_dirs and not skill_dirs:
        resolved_tool_dirs, resolved_skill_dirs = _default_roots(eff_home, max_depth=max_depth, unreadable_out=unreadable)
        for parent_name in ("src", "ops"):
            cand = eff_home / parent_name
            if cand.is_dir():
                allowed_tool_roots.append(os.path.realpath(cand))

    if not resolved_tool_dirs and not resolved_skill_dirs:
        raise ToolIndexError("no readable tool or skill roots found")

    # Dedup roots by realpath while preserving order.
    seen_roots: set[str] = set()
    uniq_tool_dirs: list[Path] = []
    for d in resolved_tool_dirs:
        rp = os.path.realpath(d)
        if rp not in seen_roots:
            seen_roots.add(rp)
            uniq_tool_dirs.append(d)

    seen_skill_roots: set[str] = set()
    uniq_skill_dirs: list[Path] = []
    for d in resolved_skill_dirs:
        rp = os.path.realpath(d)
        if rp not in seen_skill_roots:
            seen_skill_roots.add(rp)
            uniq_skill_dirs.append(d)

    by_realpath: dict[str, dict[str, Any]] = {}

    for tdir in uniq_tool_dirs:
        try:
            entries = sorted(tdir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            unreadable.append({"path": str(tdir), "error": str(exc)})
            continue

        dir_entries: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if entry.name.startswith(".") or entry.name == "__pycache__" or entry.suffix in (".pyc", ".pyo"):
                continue
            try:
                if entry.is_dir():
                    continue
            except OSError:
                continue
            if entry.is_symlink():
                try:
                    rp_check = os.path.realpath(entry)
                except OSError as exc:
                    unreadable.append({"path": str(entry), "error": str(exc)})
                    continue
                if allowed_tool_roots and not _path_within_any(rp_check, allowed_tool_roots):
                    unreadable.append({"path": str(entry), "error": "symlink target escapes root"})
                    continue
            raw, executable, err = _read_head_bytes(entry)
            if err is not None or raw is None:
                unreadable.append({"path": str(entry), "error": err or "unreadable"})
                continue
            if (
                not executable
                and entry.suffix == ".py"
                and (entry.name.startswith("test_") or entry.stem.endswith("_test"))
            ):
                continue
            try:
                meta = _parse_tool_metadata(entry, raw, executable)
            except Exception as exc:  # noqa: BLE001 - a tool whose metadata cannot be parsed is listed as unreadable and the index continues
                unreadable.append({"path": str(entry), "error": f"parse error: {type(exc).__name__}"})
                continue
            if meta["kind"] == "file":
                # Ignore non-executable non-module data files (README.md, .json fixtures, etc.).
                continue
            rp = os.path.realpath(entry)
            dir_entries[entry.name] = {
                "name": entry.name,
                "path": str(entry),
                "realpath": rp,
                "is_symlink": entry.is_symlink(),
                "root": str(tdir),
                "kind": meta["kind"],
                "executable": meta["executable"],
                "description": meta["description"],
                "solves": meta["solves"],
                "usage": meta["usage"],
                "wrapper_refs": meta["wrapper_refs"],
                "line_count_head": meta["line_count_head"],
                "module_path": "",
                "aliases": [],
            }

        # Wrapper-plus-module collapse within the same directory.
        collapsed_modules: set[str] = set()
        for ename, rec in dir_entries.items():
            if not rec["executable"] or ename.endswith(".py"):
                continue
            candidate_mods: list[str] = []
            snake = _snake_module_name(ename)
            if snake in dir_entries:
                candidate_mods.append(snake)
            for ref in rec["wrapper_refs"]:
                ref_file = ref if ref.endswith(".py") else f"{ref}.py"
                if ref_file in dir_entries and ref_file not in candidate_mods:
                    candidate_mods.append(ref_file)
            for mod_name in candidate_mods:
                mod = dir_entries[mod_name]
                if mod["name"] == ename:
                    continue
                is_wrapper = (
                    rec["line_count_head"] <= 40
                    or mod_name in rec["wrapper_refs"]
                    or mod_name[:-3] in rec["wrapper_refs"]
                )
                if not is_wrapper:
                    continue
                if not rec["module_path"]:
                    rec["module_path"] = mod["path"]
                if not rec["description"] and mod["description"]:
                    rec["description"] = mod["description"]
                if not rec["solves"] and mod["solves"]:
                    rec["solves"] = mod["solves"]
                if not rec["usage"] and mod["usage"]:
                    rec["usage"] = mod["usage"]
                collapsed_modules.add(mod_name)

        for ename, rec in dir_entries.items():
            if ename in collapsed_modules:
                continue
            rp = rec["realpath"]
            if rp in by_realpath:
                existing = by_realpath[rp]
                # Prefer non-symlink canonical path as primary.
                if existing["is_symlink"] and not rec["is_symlink"]:
                    old_path = existing["path"]
                    existing["path"] = rec["path"]
                    existing["is_symlink"] = False
                    if old_path not in existing["aliases"]:
                        existing["aliases"].append(old_path)
                elif rec["path"] != existing["path"] and rec["path"] not in existing["aliases"]:
                    existing["aliases"].append(rec["path"])
            else:
                by_realpath[rp] = rec

    # Index SKILL.md entries across skill roots (realpath-deduplicated).
    for sdir in uniq_skill_dirs:
        try:
            children = sorted(sdir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            unreadable.append({"path": str(sdir), "error": str(exc)})
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            skill_md = child / "SKILL.md"
            try:
                if not skill_md.exists():
                    continue
            except OSError:
                continue
            raw, _, err = _read_head_bytes(skill_md)
            if err is not None or raw is None or b"\x00" in raw:
                unreadable.append({"path": str(skill_md), "error": err or "binary SKILL.md"})
                continue
            text = raw.decode("utf-8", errors="replace")
            fm_name, fm_desc, fm_solves = _extract_skill_frontmatter(text)
            sname = _sanitize_display(fm_name) or child.name
            fm_desc = _sanitize_display(fm_desc)[:400]
            fm_solves = _sanitize_display(fm_solves)[:240]
            rp = os.path.realpath(skill_md)
            if rp in by_realpath:
                existing = by_realpath[rp]
                if existing["is_symlink"] and not child.is_symlink():
                    old_path = existing["path"]
                    existing["path"] = str(skill_md)
                    existing["is_symlink"] = False
                    if old_path not in existing["aliases"]:
                        existing["aliases"].append(old_path)
                elif str(skill_md) != existing["path"] and str(skill_md) not in existing["aliases"]:
                    existing["aliases"].append(str(skill_md))
            else:
                by_realpath[rp] = {
                    "name": sname,
                    "path": str(skill_md),
                    "realpath": rp,
                    "is_symlink": child.is_symlink() or skill_md.is_symlink(),
                    "root": str(sdir),
                    "kind": "skill",
                    "executable": False,
                    "description": fm_desc,
                    "solves": fm_solves,
                    "usage": "",
                    "module_path": "",
                    "aliases": [],
                }

    tools: list[dict[str, Any]] = []
    for rec in by_realpath.values():
        entry_out: dict[str, Any] = {
            "name": rec["name"],
            "kind": rec["kind"],
            "executable": rec["executable"],
            "path": rec["path"],
            "description": rec["description"],
        }
        if rec.get("solves"):
            entry_out["solves"] = rec["solves"]
        if rec["usage"]:
            entry_out["usage"] = rec["usage"]
        if rec["module_path"]:
            entry_out["module_path"] = rec["module_path"]
        if rec["aliases"]:
            entry_out["aliases"] = sorted(set(rec["aliases"]))
        tools.append(entry_out)

    tools.sort(key=lambda t: (t["kind"], t["name"].lower(), t["path"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "roots": {
            "tools": [str(p) for p in uniq_tool_dirs],
            "skills": [str(p) for p in uniq_skill_dirs],
        },
        "summary": {
            "total": len(tools),
            "scripts": sum(1 for t in tools if t["kind"] == "script"),
            "modules": sum(1 for t in tools if t["kind"] == "module"),
            "skills": sum(1 for t in tools if t["kind"] == "skill"),
            "binaries": sum(1 for t in tools if t["kind"] == "binary"),
            "unreadable": len(unreadable),
        },
        "unreadable": unreadable,
        "tools": tools,
    }


def write_cache(index: dict[str, Any], cache_path: Path) -> None:
    """Atomically write index JSON to `cache_path`, refusing symlinked targets."""
    target = cache_path.expanduser()
    if target.is_symlink():
        raise ToolIndexError(f"refusing to overwrite symlinked cache path: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.is_symlink():
        raise ToolIndexError(f"refusing symlinked cache directory: {target.parent}")
    fd, tmp_name = tempfile.mkstemp(prefix=".tools.json.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, str(target))
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def load_cache(cache_path: Path) -> dict[str, Any] | None:
    """Load cached index JSON safely (O_NOFOLLOW, size bounded), returning None if absent."""
    target = cache_path.expanduser()
    if not target.exists() and not target.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(os.fspath(target), flags)
    except OSError as exc:
        raise ToolIndexError(f"cannot open cache {target}: {exc.strerror or exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CACHE_BYTES:
            raise ToolIndexError(f"cache {target} is not a valid regular file under {MAX_CACHE_BYTES} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, MAX_CACHE_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_CACHE_BYTES:
                raise ToolIndexError(f"cache {target} exceeds size cap")
        data = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
            raise ToolIndexError(f"cache {target} has unexpected schema")
        for row in data["tools"]:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("name"), str)
                or not isinstance(row.get("kind"), str)
                or not isinstance(row.get("path"), str)
            ):
                raise ToolIndexError(f"cache {target} contains a malformed tool row")
        return data
    except (ValueError, UnicodeDecodeError) as exc:
        raise ToolIndexError(f"cache {target} is invalid JSON: {exc}") from exc
    finally:
        os.close(fd)


def _tokenize(text: str, *, drop_stopwords: bool = False) -> list[str]:
    # Split camelCase before extracting alphanumeric tokens.
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    raw_tokens = [tok.lower() for tok in _TOKEN_RE.findall(spaced)]
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if len(tok) < 2:
            continue
        if drop_stopwords and (tok in _STOPWORDS or tok.isdigit()):
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def search_index(
    index: dict[str, Any],
    query: str,
    *,
    limit: int = 5,
    kind: str = "all",
) -> list[dict[str, Any]]:
    """Rank tools in `index` by deterministic keyword, stem, and IDF-weighted overlap (not semantic search)."""
    q_clean = query.strip().lower()
    if not q_clean:
        raise ToolIndexError("query must not be empty")
    raw_q_tokens = _tokenize(q_clean)
    filtered_q_tokens = [t for t in raw_q_tokens if t not in _QUERY_STOPWORDS]
    q_tokens = filtered_q_tokens or raw_q_tokens or [q_clean]

    # Build deduplicated (raw_token, stem) query terms.
    q_terms: list[tuple[str, str]] = []
    seen_stems: set[str] = set()
    for qt in q_tokens:
        st = _stem(qt)
        if st not in seen_stems:
            seen_stems.add(st)
            q_terms.append((qt, st))

    # Pre-tokenize candidate corpus to compute IDF over stemmed terms so rare domain terms
    # (e.g. "quote", "transcript", "ledger") outrank generic filler words in long skill descriptions.
    candidates: list[tuple[dict[str, Any], str, str, set[str], set[str], set[str], set[str], set[str], set[str], set[str], set[str], set[str], set[str]]] = []
    df: dict[str, int] = {}
    for item in index.get("tools", []):
        if not isinstance(item, dict):
            continue
        if kind != "all" and item.get("kind") != kind:
            continue
        name = str(item.get("name") or "")
        name_low = name.lower()
        desc = str(item.get("description") or "")
        solves = str(item.get("solves") or "")
        usage = str(item.get("usage") or "")
        path_s = str(item.get("path") or "")

        name_tokens = set(_tokenize(name))
        desc_tokens = set(_tokenize(desc))
        solves_tokens = set(_tokenize(solves))
        usage_tokens = set(_tokenize(usage))
        path_tokens = set(_tokenize(path_s))

        name_stems = {_stem(t) for t in name_tokens}
        desc_stems = {_stem(t) for t in desc_tokens}
        solves_stems = {_stem(t) for t in solves_tokens}
        usage_stems = {_stem(t) for t in usage_tokens}
        path_stems = {_stem(t) for t in path_tokens}

        doc_stems = name_stems | desc_stems | solves_stems | usage_stems | path_stems
        for st in doc_stems:
            df[st] = df.get(st, 0) + 1
        candidates.append((
            item, name_low, path_s,
            name_tokens, desc_tokens, solves_tokens, usage_tokens, path_tokens,
            name_stems, desc_stems, solves_stems, usage_stems, path_stems,
        ))

    total_docs = max(1, len(candidates))

    def idf(st: str) -> float:
        return math.log(1.0 + (total_docs + 1.0) / (df.get(st, 0) + 1.0))

    total_q_idf = sum(idf(st) for _, st in q_terms) or 1.0

    scored: list[tuple[float, str, str, dict[str, Any]]] = []
    for (
        item, name_low, path_s,
        name_tokens, desc_tokens, solves_tokens, usage_tokens, path_tokens,
        name_stems, desc_stems, solves_stems, usage_stems, path_stems,
    ) in candidates:
        score = 0.0
        matched: list[str] = []
        matched_idf = 0.0
        if name_low == q_clean:
            score += 100.0
        elif name_low.startswith(q_clean):
            score += 40.0
        elif q_clean in name_low:
            score += 25.0

        # Mild length normalization so verbose multi-sentence skill descriptions do not drown out crisp script docstrings.
        desc_norm = 1.0 / (1.0 + 0.015 * max(0, len(desc_stems) - 18))

        for qt, qst in q_terms:
            w = idf(qst)
            hit = False
            if qt in name_tokens or qst in name_stems or any(nt.startswith(qt) for nt in name_tokens if len(qt) >= 3):
                score += 6.0 * w
                hit = True
            if qt in solves_tokens or qst in solves_stems or any(st.startswith(qt) for st in solves_tokens if len(qt) >= 4):
                score += 4.5 * w
                hit = True
            if qt in desc_tokens or qst in desc_stems or any(dt.startswith(qt) for dt in desc_tokens if len(qt) >= 4):
                score += 3.5 * w * desc_norm
                hit = True
            if qt in usage_tokens or qst in usage_stems:
                score += 2.0 * w
                hit = True
            if qt in path_tokens or qst in path_stems:
                score += 1.2 * w
                hit = True
            if hit:
                matched.append(qt)
                matched_idf += w

        if score <= 0.0:
            continue
        if matched:
            # Reward matching multiple distinct high-IDF concepts from the query.
            score += 12.0 * (matched_idf / total_q_idf)
            if len(matched) >= 2:
                score += 3.0 * (len(matched) - 1)
        if item.get("executable"):
            score += 2.0
        elif item.get("kind") == "skill":
            score += 0.5

        row = {
            **item,
            "score": round(score, 2),
            "matched_tokens": matched,
        }
        scored.append((-score, name_low, path_s, row))

    scored.sort(key=lambda tup: (tup[0], tup[1], tup[2]))
    return [row for _, _, _, row in scored[: max(1, limit)]]


def duplication_census(
    index: dict[str, Any],
    *,
    min_score: float = 0.25,
    checkers_only: bool = True,
    limit: int = 30,
) -> dict[str, Any]:
    """Emit ranked candidate pairs of potentially overlapping tools for human triage (never mutates)."""
    if not (0.0 < min_score <= 1.0):
        raise ToolIndexError("--min-score must be in (0.0, 1.0]")
    candidates: list[tuple[dict[str, Any], set[str]]] = []
    for item in index.get("tools", []):
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "skill":
            continue
        text_for_filter = f"{item.get('name', '')} {item.get('description', '')}"
        if checkers_only and not _CHECKER_RE.search(text_for_filter):
            continue
        toks = set(_tokenize(text_for_filter, drop_stopwords=True))
        if len(toks) < 2:
            continue
        candidates.append((item, toks))

    pairs: list[dict[str, Any]] = []
    for i in range(len(candidates)):
        a_item, a_toks = candidates[i]
        for j in range(i + 1, len(candidates)):
            b_item, b_toks = candidates[j]
            inter = a_toks & b_toks
            if len(inter) < 2:
                continue
            union = a_toks | b_toks
            score = len(inter) / len(union)
            if score < min_score:
                continue
            pairs.append({
                "score": round(score, 3),
                "shared_tokens": sorted(inter),
                "a": {
                    "name": a_item["name"],
                    "kind": a_item["kind"],
                    "path": a_item["path"],
                    "description": a_item.get("description", ""),
                },
                "b": {
                    "name": b_item["name"],
                    "kind": b_item["kind"],
                    "path": b_item["path"],
                    "description": b_item.get("description", ""),
                },
                "triage": "pending",
            })

    pairs.sort(key=lambda p: (-p["score"], p["a"]["name"].lower(), p["b"]["name"].lower()))
    return {
        "schema_version": SCHEMA_VERSION,
        "checkers_only": checkers_only,
        "min_score": min_score,
        "candidates_considered": len(candidates),
        "pairs_found": len(pairs),
        "pairs": pairs[: max(1, limit)],
    }


def check_descriptions(
    index: dict[str, Any],
    *,
    min_problem_tokens: int = 3,
    limit: int = 50,
) -> dict[str, Any]:
    """Audit indexed scripts/modules/skills for missing or low-problem-signal descriptions (read-only).

    An entry passes when it declares a non-empty `Solves:` line OR its description contains at least
    `min_problem_tokens` non-stopword, non-numeric, non-self-name domain tokens.
    """
    if min_problem_tokens < 1:
        raise ToolIndexError("--min-problem-tokens must be >= 1")
    checked = 0
    with_solves = 0
    missing_description = 0
    low_problem_signal = 0
    flagged: list[dict[str, Any]] = []

    for item in index.get("tools", []):
        if not isinstance(item, dict):
            continue
        if item.get("kind") not in ("script", "module", "skill"):
            continue
        checked += 1
        desc = str(item.get("description") or "").strip()
        solves = str(item.get("solves") or "").strip()
        if solves:
            with_solves += 1
            continue
        if not desc:
            missing_description += 1
            flagged.append({
                "reason": "missing-description",
                "name": item["name"],
                "kind": item["kind"],
                "path": item["path"],
                "description": "",
                "problem_tokens": [],
            })
            continue
        name_stems = {_stem(t) for t in _tokenize(str(item.get("name") or ""))}
        desc_toks = _tokenize(desc, drop_stopwords=True)
        problem_toks = [
            t for t in desc_toks
            if t not in _META_FILLER_TOKENS and _stem(t) not in name_stems
        ]
        if len(problem_toks) < min_problem_tokens:
            low_problem_signal += 1
            flagged.append({
                "reason": "low-problem-signal",
                "name": item["name"],
                "kind": item["kind"],
                "path": item["path"],
                "description": desc,
                "problem_tokens": problem_toks,
            })

    flagged.sort(key=lambda r: (0 if r["reason"] == "missing-description" else 1, r["name"].lower(), r["path"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "min_problem_tokens": min_problem_tokens,
        "summary": {
            "checked": checked,
            "with_solves": with_solves,
            "flagged": len(flagged),
            "missing_description": missing_description,
            "low_problem_signal": low_problem_signal,
        },
        "flagged": flagged[: max(1, limit)],
    }


def _sanitize_display(text: Any) -> str:
    """Strip ANSI CSI/OSC sequences, Unicode bidi/format controls, and C0/C1 control chars."""
    s = str(text or "")
    s = _ANSI_OSC_RE.sub("", s)
    s = _ANSI_CSI_RE.sub("", s)
    s = _BIDI_RE.sub("", s)
    s = _CTRL_RE.sub(" ", s)
    return _WS_RE.sub(" ", s).strip()


def _format_tsv(index: dict[str, Any]) -> str:
    lines = ["kind\texec\tname\tpath\tdescription"]
    for t in index["tools"]:
        desc = _sanitize_display(t.get("description") or "").replace("\t", " ")
        lines.append(
            f"{_sanitize_display(t['kind'])}\t{'1' if t.get('executable') else '0'}\t"
            f"{_sanitize_display(t['name'])}\t{_sanitize_display(t['path'])}\t{desc}"
        )
    return "\n".join(lines)


def main_index(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="tool-index",
        description="Deterministically index executables and skills across repos/ops by purpose (read-only).",
    )
    p.add_argument("--repo", type=Path, action="append", default=[], help="Index a single repository (nested bin/, tools/, helpers/, agents/, skills/); repeatable")
    p.add_argument("--root", type=Path, action="append", default=[], help="Explicit tool directory to scan; repeatable")
    p.add_argument("--skills-dir", type=Path, action="append", default=[], help="Explicit skills directory to scan; repeatable")
    p.add_argument("--max-depth", type=int, default=DEFAULT_MAX_DEPTH, help=f"Maximum nested directory walk depth per repo (default: {DEFAULT_MAX_DEPTH})")
    p.add_argument("--cache", type=Path, default=None, help="Cache JSON path (default: ~/.cache/tool-index/tools.json)")
    p.add_argument("--write", action="store_true", help="Atomically write index JSON to --cache")
    p.add_argument("--tsv", action="store_true", help="Emit tab-separated view on stdout")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON on stdout")
    p.add_argument("--census", action="store_true", help="Run read-only duplication census over indexed tools")
    p.add_argument("--check-descriptions", action="store_true", help="Audit tool/skill descriptions for missing or low-problem-signal summaries (`Solves:` convention)")
    p.add_argument("--min-problem-tokens", type=int, default=3, help="Minimum non-name domain tokens when `Solves:` is absent (default: 3)")
    p.add_argument("--strict", action="store_true", help="With --check-descriptions, exit 1 if any entry is flagged")
    p.add_argument("--all-tools", action="store_true", help="With --census, include all tools (not just checker-shaped ones)")
    p.add_argument("--min-score", type=float, default=0.25, help="Minimum Jaccard similarity for --census (default: 0.25)")
    p.add_argument("--limit", type=int, default=30, help="Maximum candidate pairs for --census or flagged entries for --check-descriptions (default: 30)")
    args = p.parse_args(argv)

    if args.limit < 1:
        print("tool-index: --limit must be >= 1", file=sys.stderr)
        return EXIT_ERROR
    if args.max_depth < 1:
        print("tool-index: --max-depth must be >= 1", file=sys.stderr)
        return EXIT_ERROR
    if args.min_problem_tokens < 1:
        print("tool-index: --min-problem-tokens must be >= 1", file=sys.stderr)
        return EXIT_ERROR

    try:
        index = build_index(repos=args.repo, tool_dirs=args.root, skill_dirs=args.skills_dir, max_depth=args.max_depth)
        if args.write:
            write_cache(index, args.cache or default_cache_path())
        if args.check_descriptions:
            report = check_descriptions(
                index,
                min_problem_tokens=args.min_problem_tokens,
                limit=args.limit,
            )
            if args.as_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                s = report["summary"]
                print(
                    f"tool-index descriptions: checked={s['checked']}, with_solves={s['with_solves']}, "
                    f"flagged={s['flagged']} (missing={s['missing_description']}, low_signal={s['low_problem_signal']})"
                )
                for row in report["flagged"]:
                    desc_s = _sanitize_display(row.get("description")) or "(no description)"
                    print(f"  [{row['reason']}] {_sanitize_display(row['name'])}  {_sanitize_display(row['path'])}")
                    print(f"        {desc_s[:100]}")
            return EXIT_NO_MATCH if (args.strict and report["summary"]["flagged"] > 0) else EXIT_OK
        if args.census:
            report = duplication_census(
                index,
                min_score=args.min_score,
                checkers_only=not args.all_tools,
                limit=args.limit,
            )
            if args.as_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(
                    f"tool-index census: {report['candidates_considered']} candidate(s), "
                    f"{report['pairs_found']} pair(s) >= {report['min_score']}"
                )
                for row in report["pairs"]:
                    print(
                        f"  {row['score']:.2f}  {_sanitize_display(row['a']['name'])} <-> "
                        f"{_sanitize_display(row['b']['name'])}  [{', '.join(row['shared_tokens'][:6])}]"
                    )
                    print(
                        f"        a: {_sanitize_display(row['a']['path'])} — "
                        f"{_sanitize_display(row['a']['description'])[:90]}"
                    )
                    print(
                        f"        b: {_sanitize_display(row['b']['path'])} — "
                        f"{_sanitize_display(row['b']['description'])[:90]}"
                    )
            return EXIT_OK

        if args.as_json:
            print(json.dumps(index, ensure_ascii=False, indent=2))
        elif args.tsv:
            print(_format_tsv(index))
        else:
            s = index["summary"]
            print(
                f"tool-index: {s['total']} entries "
                f"(scripts={s['scripts']}, modules={s['modules']}, skills={s['skills']}, "
                f"binaries={s['binaries']}, unreadable={s['unreadable']})"
            )
            if args.write:
                print(f"cache written: {args.cache or default_cache_path()}")
        return EXIT_OK
    except (ToolIndexError, OSError, ValueError) as exc:
        print(f"tool-index: {exc}", file=sys.stderr)
        return EXIT_ERROR


def main_find(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="tool-find",
        description=(
            "Deterministic keyword and stem search over indexed tool/skill names, descriptions, "
            "usage lines, and paths (read-only, stdlib-only — NOT semantic/embedding search; "
            "if a long prose query misses, retry with 2–4 concrete domain nouns/verbs)."
        ),
    )
    p.add_argument("query", nargs="+", help="Purpose keywords or tool name to search for")
    p.add_argument("--limit", type=int, default=5, help="Maximum results to return (default: 5)")
    p.add_argument(
        "--kind",
        choices=("all", "script", "module", "skill", "binary"),
        default="all",
        help="Filter results by entry kind (default: all)",
    )
    p.add_argument("--repo", type=Path, action="append", default=[], help="Search within specific repo(s) directly")
    p.add_argument("--root", type=Path, action="append", default=[], help="Explicit tool directory to scan")
    p.add_argument("--skills-dir", type=Path, action="append", default=[], help="Explicit skills directory to scan")
    p.add_argument("--max-depth", type=int, default=DEFAULT_MAX_DEPTH, help=f"Maximum nested directory walk depth per repo (default: {DEFAULT_MAX_DEPTH})")
    p.add_argument("--cache", type=Path, default=None, help="Cache JSON path (default: ~/.cache/tool-index/tools.json)")
    p.add_argument("--refresh", action="store_true", help="Ignore existing cache and scan fresh")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON on stdout")
    args = p.parse_args(argv)

    query_str = " ".join(args.query).strip()
    if not query_str:
        print("tool-find: query must not be empty", file=sys.stderr)
        return EXIT_ERROR
    if args.limit < 1:
        print("tool-find: --limit must be >= 1", file=sys.stderr)
        return EXIT_ERROR
    if args.max_depth < 1:
        print("tool-find: --max-depth must be >= 1", file=sys.stderr)
        return EXIT_ERROR

    try:
        use_direct = bool(args.repo or args.root or args.skills_dir or args.refresh or args.max_depth != DEFAULT_MAX_DEPTH)
        index = None if use_direct else load_cache(args.cache or default_cache_path())
        source = "cache"
        if index is None:
            index = build_index(repos=args.repo, tool_dirs=args.root, skill_dirs=args.skills_dir, max_depth=args.max_depth)
            source = "live"
        matches = search_index(index, query_str, limit=args.limit, kind=args.kind)
    except (ToolIndexError, OSError, ValueError) as exc:
        print(f"tool-find: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.as_json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "query": query_str,
                    "source": source,
                    "matches": matches,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        if not matches:
            print(f"tool-find: no matches for {query_str!r} (source={source})")
        else:
            for m in matches:
                desc = _sanitize_display(m.get("description")) or "(no description)"
                kind_s = _sanitize_display(m.get("kind"))
                name_s = _sanitize_display(m.get("name"))
                path_s = _sanitize_display(m.get("path"))
                print(f"[{kind_s:6s}] {name_s}  ({m['score']})  {path_s}")
                print(f"         {desc}")
                if m.get("solves"):
                    print(f"         solves: {_sanitize_display(m['solves'])}")
                if m.get("usage"):
                    print(f"         usage: {_sanitize_display(m['usage'])}")
    return EXIT_OK if matches else EXIT_NO_MATCH
