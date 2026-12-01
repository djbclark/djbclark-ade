"""Python: `ruff check`, correctness rules only. Module of `bin/ade-lint`; `bin/py-lint` shares its discovery.

A file with a ruff config of its own in the repo (`.ruff.toml`, `ruff.toml`, or a `pyproject.toml` with a
`[tool.ruff]` table, in its directory or above, up to the repo root) is checked with ruff's native discovery, so the
repo's rules and excludes apply. Every other file is checked with `config/lint/ruff-default.toml`.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from ade_lint import core

DEFAULT_CONFIG = Path(os.path.realpath(__file__)).parents[2] / "config" / "lint" / "ruff-default.toml"
RUFF_CHOICES = (("ruff",), ("uvx", "ruff"))
OWN_CONFIG_NAMES = (".ruff.toml", "ruff.toml")


def select(root: Path, tracked: Sequence[str]) -> list[str]:
    """The tracked python files: `*.py`, plus extensionless python-shebang scripts."""
    return [rel for rel in tracked
            if rel.endswith(".py") or ("." not in Path(rel).name and b"python" in core.shebang_line(root / rel))]


def tracked_python_files(root: Path) -> list[str]:
    return select(root, core.tracked_files(root))


def ruff_command(find: Callable[[str], str | None] | None = None) -> list[str] | None:
    """argv prefix for ruff: ruff itself, else `uvx ruff`, else None. `find(name)` gives the program to run;
    by default the bare name when it is on PATH."""
    find = find or (lambda name: name if shutil.which(name) else None)
    for program, *rest in RUFF_CHOICES:
        found = find(program)
        if found:
            return [found, *rest]
    return None


def _pyproject(path: Path) -> dict:
    try:
        import tomllib
    except ImportError as e:  # pragma: no cover - Python 3.10 or older
        raise core.LintError(f"reading {path} needs Python 3.11 or newer") from e
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, ValueError) as e:
        raise core.LintError(f"cannot read {path}: {e}") from e


def _table(data: object, key: str) -> dict:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


def _directory_facts(directory: Path) -> tuple[bool, str | None]:
    """(this directory holds a ruff config, the `requires-python` of its pyproject.toml or None)."""
    own = any((directory / name).is_file() for name in OWN_CONFIG_NAMES)
    pyproject = directory / "pyproject.toml"
    if not pyproject.is_file():
        return own, None
    data = _pyproject(pyproject)
    requires = _table(data, "project").get("requires-python")
    own = own or "ruff" in _table(data, "tool")
    return own, requires if isinstance(requires, str) else None


def target_version(requires_python: str) -> str | None:
    """ruff's `--target-version` for the lower bound of a `requires-python` string (3.x only), else None."""
    minors = [int(m) for m in re.findall(r"(?:>=|~=|==|>)\s*3\.(\d+)", requires_python)]
    return f"py3{max(7, max(minors))}" if minors else None


def plan(root: Path, files: Sequence[str]) -> tuple[list[str], dict[str | None, list[str]]]:
    """Split `files` into (those under a ruff config of the repo's own, the rest grouped by target version).

    `--config FILE` turns off ruff's reading of `requires-python`, so the default group passes it on: without it a
    repo on a newer Python gets false "undefined name" findings for builtins its version has.
    """
    cache: dict[Path, tuple[bool, str | None]] = {}
    own: list[str] = []
    default: dict[str | None, list[str]] = {}
    for rel in files:
        parents = [root / p for p in Path(rel).parents]  # nearest first, the repo root last
        for directory in parents:
            if directory not in cache:
                cache[directory] = _directory_facts(directory)
        if any(cache[d][0] for d in parents):
            own.append(rel)
            continue
        requires = next((cache[d][1] for d in parents if cache[d][1] is not None), None)
        default.setdefault(target_version(requires) if requires else None, []).append(rel)
    return own, default


def check(root: Path, files: Sequence[str]) -> int:
    ruff = ruff_command(lambda name: core.find_tool(name, root))
    if ruff is None:
        print("ade-lint: python: neither `ruff` nor `uvx` is on PATH (outside the target repo); install ruff "
              "(`uv tool install ruff`) or run through `uv run --no-project --with ruff python`", file=sys.stderr)
        return core.NO_TOOL
    own, default = plan(root, files)
    # A gate reads: no cache (a repo's config can point `cache-dir` anywhere) and no fixes (it can set `fix = true`).
    base = [*ruff, "check", "--no-cache", "--no-fix", "--no-fix-only"]
    runs = []
    if own:
        # `--force-exclude`: the repo's excludes apply to the files named on the command line too.
        runs.append(([*base, "--force-exclude"], own))
    for version, group in sorted(default.items(), key=lambda item: item[0] or ""):
        pinned = ["--target-version", version] if version else []
        runs.append(([*base, "--config", str(DEFAULT_CONFIG), *pinned], group))
    print(f"ade-lint: python: {len(own)} file(s) under the repo's own ruff config, "
          f"{len(files) - len(own)} under the shipped default", file=sys.stderr, flush=True)
    result = core.CLEAN
    for argv, group in runs:
        for batch in core.batches(group):
            rc = core.run_tool([*argv, "--", *batch], root)
            if rc == 1:
                result = max(result, core.FINDINGS)
            elif rc != 0:
                print(f"ade-lint: python: ruff could not check (exit {rc})", file=sys.stderr, flush=True)
                result = max(result, core.FAILED)
    return result
