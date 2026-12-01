"""Shared parts of `bin/ade-lint`: result codes, the target repo and its tracked files, and safe tool execution.

The target repo is data. Nothing here runs a program that lives inside it: tools are resolved from absolute PATH
entries outside the repo, and git runs with `core.fsmonitor` off (`git ls-files` otherwise runs the command named in
the repo's own git config).
"""
from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path

# Result of one language check, and the dispatcher's exit status (the highest one wins).
CLEAN = 0
FINDINGS = 1
FAILED = 2  # a check could not run: bad target, git or tool failure, unreadable input
NO_TOOL = 3  # a tool the repo's files need is not available

GIT_TIMEOUT = 120
TOOL_TIMEOUT = 900
BATCH_CHARS = 100_000  # file names per tool invocation, well under ARG_MAX
# Repository-location variables that would make git answer about another repo than the target (git hooks set them).
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                     "GIT_NAMESPACE")


class LintError(Exception):
    """A check that could not run. Never to be read as "nothing found"."""

    def __init__(self, message: str, code: int = FAILED):
        super().__init__(message)
        self.code = code


def inside(path: str, root: Path) -> bool:
    """True when `path`, as written or with symlinks resolved, is `root` or below it. Compares inodes, so letter case
    cannot hide it."""
    for here in (Path(os.path.abspath(path)), Path(os.path.realpath(path))):
        for candidate in (here, *here.parents):
            try:
                if os.path.samefile(candidate, root):
                    return True
            except OSError:
                continue
    return False


def safe_path_entries(avoid: Path) -> list[str]:
    """PATH entries a tool may come from: absolute, and not inside `avoid` (a relative entry means "the cwd")."""
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return [e for e in entries if os.path.isabs(e) and not inside(e, avoid)]


def find_tool(name: str, avoid: Path) -> str | None:
    """Absolute path of executable `name`, never one that lives (or resolves to a file) inside `avoid`."""
    for entry in safe_path_entries(avoid):
        candidate = os.path.join(entry, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK) and not inside(candidate, avoid):
            return candidate
    return None


def _git(directory: Path, *args: str, avoid: Path | None = None) -> bytes:
    git = find_tool("git", avoid or directory)
    if git is None:
        raise LintError("git is not on PATH", NO_TOOL)
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARS}
    argv = [git, "-C", str(directory), "-c", "core.fsmonitor=false", *args]
    try:
        p = subprocess.run(argv, env=env, capture_output=True, timeout=GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LintError(f"git {args[0]} in {directory} did not run: {e}") from e
    if p.returncode != 0:
        detail = p.stderr.decode("utf-8", "replace").strip()
        raise LintError(f"git {args[0]} in {directory} failed (exit {p.returncode}): {detail}")
    return p.stdout


def repo_root(directory: Path) -> Path:
    """The top of the git work tree holding `directory`."""
    # Before git can say where the top is, the git we run must already come from outside it.
    here = directory.resolve()
    top = next((d for d in (here, *here.parents) if (d / ".git").exists()), here)
    out = os.fsdecode(_git(directory, "rev-parse", "--show-toplevel", avoid=top)).removesuffix("\n")
    if not out:
        raise LintError(f"{directory} is not in a git work tree")
    return Path(out)


def tracked_files(root: Path) -> list[str]:
    """Repo-relative paths of tracked regular files on disk. Symlinks, submodules and deleted files are left out."""
    files: set[str] = set()
    for raw in _git(root, "ls-files", "-z").split(b"\0"):
        if not raw:
            continue
        rel = os.fsdecode(raw)
        try:
            mode = os.lstat(root / rel).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            raise LintError(f"cannot stat tracked file {rel}: {e}") from e
        if stat.S_ISREG(mode):
            files.add(rel)
    return sorted(files)


def shebang_line(path: Path) -> bytes:
    """The `#!` line of a script, else empty. An unreadable file is an error: it might be a script to check."""
    try:
        with path.open("rb") as fh:
            first = fh.readline(256)
    except OSError as e:
        raise LintError(f"cannot read {path}: {e}") from e
    return first if first.startswith(b"#!") else b""


def batches(files: Sequence[str], limit: int = BATCH_CHARS) -> Iterator[list[str]]:
    """`files` in order, cut so that one command line never grows past `limit` characters of file names."""
    batch: list[str] = []
    size = 0
    for name in files:
        if batch and size + len(name) + 1 > limit:
            yield batch
            batch, size = [], 0
        batch.append(name)
        size += len(name) + 1
    if batch:
        yield batch


def run_tool(argv: Sequence[str], root: Path) -> int:
    """Run a linter at the repo root, its output going straight to ours. The child's PATH is the safe one, so a tool
    that starts a helper (by name) cannot pick one up from the repo either. Returns the tool's exit status."""
    env = {**os.environ, "PATH": os.pathsep.join(safe_path_entries(root))}
    try:
        return subprocess.run(list(argv), cwd=root, env=env, timeout=TOOL_TIMEOUT, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LintError(f"{argv[0]} did not run: {e}") from e
