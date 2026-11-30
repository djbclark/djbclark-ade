"""Unit and CLI tests for bin/ade_tool_index.py, bin/tool-index, and bin/tool-find (Issue #1090)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BIN = REPO / "bin"
TOOL_INDEX = BIN / "tool-index"
TOOL_FIND = BIN / "tool-find"

sys.path.insert(0, str(BIN))
import ade_tool_index as ti  # noqa: E402


def _write_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_sample_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    # Repo 1: canonical repo with wrapper+module pair, shell script, module-only helper, binary, skill
    r1 = home / "src" / "alpha-repo"
    _write_exec(
        r1 / "bin" / "ade-handoff-verify",
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "import os, sys\n"
        "_SCRIPT = Path(__file__).resolve().with_name('ade_handoff_verify.py')\n"
        "os.execv(sys.executable, [sys.executable, str(_SCRIPT), *sys.argv[1:]])\n",
    )
    (r1 / "bin" / "ade_handoff_verify.py").write_text(
        '"""Deterministic verifier for Tier 2 handoff pointers, sections, and transcript quotes.\n\n'
        'Usage:\n    ade-handoff-verify HANDOFF.md --transcript LOG.json\n"""\n',
        encoding="utf-8",
    )
    _write_exec(
        r1 / "bin" / "instruction-lint",
        "#!/usr/bin/env python3\n"
        '"""Lint agent instruction files for stale trees, duplicates, and retired terms."""\n',
    )
    _write_exec(
        r1 / "bin" / "shell-guard",
        "#!/usr/bin/env bash\n"
        "# shellcheck disable=SC2034\n"
        "# Guard shell invocations against forbidden secret reads.\n"
        "# Usage: shell-guard --check FILE\n"
        "exit 0\n",
    )
    (r1 / "bin" / "helper_lib.py").write_text(
        '"""Shared internal helper library for token validation."""\n',
        encoding="utf-8",
    )
    bin_blob = r1 / "bin" / "native-bin"
    bin_blob.write_bytes(b"\x7fELF\x00\x01\x02binary")
    bin_blob.chmod(0o755)

    # Worktree directory (-wt) must be skipped by default home scan.
    _write_exec(
        home / "src" / "alpha-repo-wt" / "bin" / "instruction-lint",
        '#!/usr/bin/env python3\n"""Duplicate copy inside a worktree."""\n',
    )

    # Repo 2: overlapping checker in tools/ to test duplication census
    r2 = home / "src" / "beta-repo"
    _write_exec(
        r2 / "tools" / "wakecheck.py",
        "#!/usr/bin/env python3\n"
        '"""Deterministic verifier for wake log pointers and transcript quotes."""\n',
    )

    # Skill symlinked into two TUI dirs (must deduplicate by realpath).
    skill_src = r1 / "skills" / "steps"
    skill_src.mkdir(parents=True)
    (skill_src / "SKILL.md").write_text(
        "---\n"
        "name: steps\n"
        "description: >-\n"
        "  Step the operator through open items one at a time,\n"
        "  with recommendation first.\n"
        "---\n# Body\n",
        encoding="utf-8",
    )
    (home / ".agents" / "skills").mkdir(parents=True)
    (home / ".claude" / "skills").mkdir(parents=True)
    (home / ".agents" / "skills" / "steps").symlink_to(skill_src)
    (home / ".claude" / "skills" / "steps").symlink_to(skill_src)
    return home


def test_build_index_collapses_wrappers_dedups_symlinks_and_skips_worktrees(tmp_path: Path) -> None:
    home = _make_sample_home(tmp_path)
    idx = ti.build_index(home=home)
    names = [t["name"] for t in idx["tools"]]

    # Wrapper+module collapsed to one entry inheriting docstring + usage.
    assert "ade-handoff-verify" in names
    assert "ade_handoff_verify.py" not in names
    hv = next(t for t in idx["tools"] if t["name"] == "ade-handoff-verify")
    assert "Deterministic verifier for Tier 2 handoff" in hv["description"]
    assert "ade-handoff-verify HANDOFF.md" in hv["usage"]
    assert hv["module_path"].endswith("ade_handoff_verify.py")

    # Worktree copy skipped; instruction-lint appears exactly once.
    assert names.count("instruction-lint") == 1

    # Shell comment skips shellcheck directive and extracts description + usage.
    sg = next(t for t in idx["tools"] if t["name"] == "shell-guard")
    assert sg["description"] == "Guard shell invocations against forbidden secret reads."
    assert sg["usage"] == "shell-guard --check FILE"

    # Binary detected safely without decoding garbage.
    nb = next(t for t in idx["tools"] if t["name"] == "native-bin")
    assert nb["kind"] == "binary" and nb["description"] == ""

    # Skill symlinked into .agents and .claude appears ONCE with folded YAML description and alias.
    skills = [t for t in idx["tools"] if t["kind"] == "skill"]
    assert len(skills) == 1
    assert skills[0]["name"] == "steps"
    assert "one at a time, with recommendation first." in skills[0]["description"]
    assert len(skills[0].get("aliases", [])) == 1


def test_build_index_never_executes_indexed_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    marker = tmp_path / "executed.marker"
    _write_exec(
        repo / "bin" / "trap-tool",
        f"#!/bin/sh\n# Trap script that would create a file if ever executed.\ntouch {marker}\n",
    )
    idx = ti.build_index(repos=[repo])
    assert len(idx["tools"]) == 1
    assert not marker.exists()


def test_search_index_and_duplication_census(tmp_path: Path) -> None:
    home = _make_sample_home(tmp_path)
    idx = ti.build_index(home=home)

    # Searching for handoff transcript quote verifier surfaces ade-handoff-verify and wakecheck.
    hits = ti.search_index(idx, "verify handoff transcript quotes", limit=5)
    hit_names = [h["name"] for h in hits]
    assert hit_names[0] == "ade-handoff-verify"
    assert "wakecheck.py" in hit_names

    # No-match returns empty list.
    assert ti.search_index(idx, "zzzznonexistenttoolxyz", limit=5) == []

    # Duplication census surfaces ade-handoff-verify <-> wakecheck.py pair.
    census = ti.duplication_census(idx, min_score=0.25, checkers_only=True)
    pair_sets = [{p["a"]["name"], p["b"]["name"]} for p in census["pairs"]]
    assert {"ade-handoff-verify", "wakecheck.py"} in pair_sets


def test_cache_write_refuses_symlink_and_cli_exit_codes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_exec(repo / "bin" / "check-foo", '#!/usr/bin/env python3\n"""Verify foo invariants."""\n')
    cache = tmp_path / "cache" / "tools.json"

    r_idx = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--cache", str(cache), "--write", "--json"],
        capture_output=True, text=True, check=False,
    )
    assert r_idx.returncode == 0, r_idx.stderr
    assert cache.is_file()
    assert json.loads(r_idx.stdout)["summary"]["total"] == 1

    # tool-find hits cache -> exit 0
    r_hit = subprocess.run(
        [sys.executable, str(TOOL_FIND), "--cache", str(cache), "--json", "foo", "invariants"],
        capture_output=True, text=True, check=False,
    )
    assert r_hit.returncode == 0, r_hit.stderr
    payload = json.loads(r_hit.stdout)
    assert payload["source"] == "cache" and payload["matches"][0]["name"] == "check-foo"

    # tool-find miss -> exit 1
    r_miss = subprocess.run(
        [sys.executable, str(TOOL_FIND), "--cache", str(cache), "unrelatedxyz"],
        capture_output=True, text=True, check=False,
    )
    assert r_miss.returncode == 1

    # Symlinked cache path refused -> exit 2
    outside = tmp_path / "outside.json"
    outside.write_text("keep", encoding="utf-8")
    sym_cache = tmp_path / "sym.json"
    sym_cache.symlink_to(outside)
    r_sym = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--cache", str(sym_cache), "--write"],
        capture_output=True, text=True, check=False,
    )
    assert r_sym.returncode == 2
    assert outside.read_text(encoding="utf-8") == "keep"


def test_self_repo_smoke_index_and_find() -> None:
    """Indexing this real repository succeeds cleanly, collapses tool-index/tool-find wrapper, and finds ade-handoff-verify."""
    idx = ti.build_index(repos=[REPO])
    assert idx["summary"]["total"] > 50
    names = {t["name"] for t in idx["tools"]}
    assert "tool-index" in names and "tool-find" in names
    assert "ade_tool_index.py" not in names  # collapsed into wrappers
    assert "ade-handoff-verify" in names and "ade_handoff_verify.py" not in names
    hits = ti.search_index(idx, "verify handoff pointers quotes", limit=5)
    assert hits and hits[0]["name"] == "ade-handoff-verify"


def test_r2_adversary_regressions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    # B1: `from custom_mod import run_cli` collapses custom_mod.py even when wrapper name differs from snake_case.
    _write_exec(
        repo / "bin" / "my-cli",
        "#!/usr/bin/env python3\nfrom custom_mod import run_cli\nrun_cli()\n",
    )
    (repo / "bin" / "custom_mod.py").write_text('"""Custom module docstring."""\n', encoding="utf-8")

    # B2: deeply nested unary expression (causes MemoryError/RecursionError in ast.parse) must NOT crash index or find.
    (repo / "bin" / "deep.py").write_text("x = " + ("-" * 8000) + "1\n", encoding="utf-8")

    # N1 + R2-B1: ANSI CSI/OSC escape sequences and Unicode bidi controls are stripped at index and display time.
    _write_exec(
        repo / "bin" / "esc-tool",
        "#!/bin/sh\n# Safe \x1b[31mcolored\x1b[0m \x1b]8;;https://example.invalid\x07link\x1b]8;;\x07 \u202edescription here.\nexit 0\n",
    )

    r_idx = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--json"],
        capture_output=True, text=True, check=False,
    )
    assert r_idx.returncode == 0, r_idx.stderr
    idx = json.loads(r_idx.stdout)
    names = {t["name"] for t in idx["tools"]}
    assert "my-cli" in names and "custom_mod.py" not in names
    my_cli = next(t for t in idx["tools"] if t["name"] == "my-cli")
    assert my_cli["description"] == "Custom module docstring."
    esc_tool = next(t for t in idx["tools"] if t["name"] == "esc-tool")
    assert esc_tool["description"] == "Safe colored link description here."

    r_find = subprocess.run(
        [sys.executable, str(TOOL_FIND), "--repo", str(repo), "colored"],
        capture_output=True, text=True, check=False,
    )
    assert r_find.returncode == 0, r_find.stderr
    assert "\x1b" not in r_find.stdout
    assert "[31m" not in r_find.stdout
    assert "\u202e" not in r_find.stdout

    r_tsv = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--tsv"],
        capture_output=True, text=True, check=False,
    )
    assert r_tsv.returncode == 0 and "\x1b" not in r_tsv.stdout and "[31m" not in r_tsv.stdout and "\u202e" not in r_tsv.stdout

    # N3: malformed cache row exits 2 (not traceback exit 1).
    bad_cache = tmp_path / "bad_cache.json"
    bad_cache.write_text(json.dumps({"tools": [{"name": 123}]}), encoding="utf-8")
    r_bad = subprocess.run(
        [sys.executable, str(TOOL_FIND), "--cache", str(bad_cache), "anything"],
        capture_output=True, text=True, check=False,
    )
    assert r_bad.returncode == 2
    assert "Traceback" not in r_bad.stderr

    # N4: --census --limit 0 exits 2.
    r_lim = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--census", "--limit", "0"],
        capture_output=True, text=True, check=False,
    )
    assert r_lim.returncode == 2


def test_nested_repo_roots_max_depth_and_test_file_skip(tmp_path: Path) -> None:
    """Nested tools/, helpers/, and agents/ subtrees are discovered (techno-euphora layout),
    bounded by --max-depth, skipping test_*.py and symlinked directories."""
    repo = tmp_path / "myrepo"
    _write_exec(
        repo / "agents" / "state" / "check-open-items.py",
        '#!/usr/bin/env python3\n"""Wake an IDLE lead that still has an unblocked open item in the ledger."""\n',
    )
    (repo / "agents" / "state" / "test_check_open_items.py").write_text(
        '"""Regression tests for check-open-items."""\n', encoding="utf-8"
    )
    _write_exec(
        repo / "agents" / "state" / "heartbeat" / "tick.py",
        '#!/usr/bin/env python3\n"""Periodic heartbeat tick for background seats."""\n',
    )
    _write_exec(
        repo / "projects" / "alpha" / "tools" / "peer-comms" / "peer_mail.py",
        '#!/usr/bin/env python3\n"""Send and read structured peer mail messages."""\n',
    )
    _write_exec(
        repo / "projects" / "alpha" / "research" / "notes" / "helpers" / "check-citations.py",
        '#!/usr/bin/env python3\n"""Verify report citations match source files."""\n',
    )
    # Symlinked directory must not be traversed; file symlink escaping outside repo must be refused.
    outside = tmp_path / "outside_tools"
    _write_exec(outside / "sneaky.py", '#!/usr/bin/env python3\n"""Should not be indexed via symlink dir."""\n')
    (repo / "tools").symlink_to(outside)
    secret_outside = tmp_path / "secret.env"
    secret_outside.write_text("# API_TOKEN=should-not-leak\n", encoding="utf-8")
    (repo / "bin").mkdir(parents=True, exist_ok=True)
    (repo / "bin" / "leak.py").symlink_to(secret_outside)
    # Executable named test_connectivity is a real tool and must NOT be skipped.
    _write_exec(repo / "bin" / "test_connectivity", '#!/bin/sh\n# Check network reachability.\nexit 0\n')

    idx = ti.build_index(repos=[repo])
    names = {t["name"] for t in idx["tools"]}
    assert "check-open-items.py" in names
    assert "tick.py" in names
    assert "peer_mail.py" in names
    assert "check-citations.py" in names
    assert "test_connectivity" in names
    assert "test_check_open_items.py" not in names
    assert "sneaky.py" not in names
    assert "leak.py" not in names
    assert any(u["path"].endswith("leak.py") and "escapes root" in u["error"] for u in idx["unreadable"])

    # Depth 2 misses deeper projects/alpha/research/notes/helpers/check-citations.py.
    shallow = ti.build_index(repos=[repo], max_depth=2)
    shallow_names = {t["name"] for t in shallow["tools"]}
    assert "check-open-items.py" in shallow_names
    assert "check-citations.py" not in shallow_names

    # Blind query phrased as problem (not naming script) finds check-open-items.py first.
    hits = ti.search_index(idx, "check the open items ledger for an idle lead", limit=3)
    assert hits and hits[0]["name"] == "check-open-items.py"

    # --max-depth 0 exits 2.
    r_bad = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--max-depth", "0"],
        capture_output=True, text=True, check=False,
    )
    assert r_bad.returncode == 2


def test_blind_problem_worded_acceptance_queries_and_honest_help() -> None:
    """Acceptance suite: real problem-worded queries (never naming the target tool) rank expected
    ADE tools in top 3, and `tool-find --help` states plainly that search is keyword/stem (not semantic)."""
    idx = ti.build_index(repos=[REPO])
    blind_cases = [
        ("make sure every quote in a summary actually appears in the transcript it cites", "ade-handoff-verify"),
        ("verify wake file grammar and pointers", "ade-handoff-verify"),
        ("lint always-loaded agent instruction files for duplicate blocks or retired terms", "instruction-lint"),
        ("safely re-archive retired agents that Paseo un-archived", "ade-archive-retired"),
        ("request clean non-forced Paseo agent archives for finishing sessions", "ade-request-archive"),
        ("wait for GitHub pull request checks or reviews via event streams", "gh-pr-wait"),
        ("find Agent-tool sub-agents that died mid-run with working report stub", "ade-subagent-stalls"),
        ("list every untriaged finding from an AI reviewer bot on a pull request", "review-bot-findings"),
        ("git front door for a workspace another agent owns", "ade-git-guard"),
    ]
    for query, expected in blind_cases:
        hits = ti.search_index(idx, query, limit=3)
        top_names = [h["name"] for h in hits]
        assert expected in top_names, f"query={query!r} expected {expected!r} in top 3, got {top_names}"

    r_help = subprocess.run(
        [sys.executable, str(TOOL_FIND), "--help"],
        capture_output=True, text=True, check=False,
    )
    assert r_help.returncode == 0
    assert "NOT semantic" in " ".join(r_help.stdout.split())


def test_solves_convention_description_check_and_blind_queries(tmp_path: Path) -> None:
    """Solves: extraction (script, wrapper+module, skill), stemmer plurals, --check-descriptions [--strict],
    and Dann Chat 6's 4 blind queries against the real ADE repo."""
    repo = tmp_path / "repo"
    _write_exec(
        repo / "bin" / "good-tool",
        '#!/usr/bin/env python3\n"""Short title.\nSolves: repair stale lockfiles left by crashed workers.\n"""\n',
    )
    _write_exec(
        repo / "bin" / "vague-lint",
        '#!/usr/bin/env python3\n"""vague-lint: read-only lint tool."""\n',
    )
    _write_exec(
        repo / "bin" / "blank-tool",
        "#!/bin/sh\nexit 0\n",
    )
    _write_exec(
        repo / "bin" / "wrapped-check",
        '#!/usr/bin/env python3\nfrom wrapped_check import main\nmain()\n',
    )
    (repo / "bin" / "wrapped_check.py").write_text(
        '"""Thin helper.\nSolves: verify release sizes and archive integrity.\n"""\n',
        encoding="utf-8",
    )
    skill = repo / "skills" / "my-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(
        "---\nname: my-skill\ndescription: Brief summary.\nsolves: recover stalled sessions cleanly\n---\n# Skill\n",
        encoding="utf-8",
    )

    idx = ti.build_index(repos=[repo])
    by_name = {t["name"]: t for t in idx["tools"]}
    assert "stale lockfiles" in by_name["good-tool"]["solves"]
    assert "release sizes" in by_name["wrapped-check"]["solves"]
    assert "stalled sessions" in by_name["my-skill"]["solves"]

    # Plural stemming: `releases` -> `release`, `sizes` -> `size`, `boxes` -> `box`.
    assert ti._stem("releases") == "release"
    assert ti._stem("sizes") == "size"
    assert ti._stem("boxes") == "box"
    hits = ti.search_index(idx, "check release sizes", limit=3)
    assert hits and hits[0]["name"] == "wrapped-check"

    # --check-descriptions flags missing-description and low-problem-signal, while passing Solves: entries.
    report = ti.check_descriptions(idx)
    flagged_map = {r["name"]: r["reason"] for r in report["flagged"]}
    assert flagged_map["blank-tool"] == "missing-description"
    assert flagged_map["vague-lint"] == "low-problem-signal"
    assert "good-tool" not in flagged_map
    assert "wrapped-check" not in flagged_map
    assert "my-skill" not in flagged_map

    # CLI --check-descriptions exits 0 without --strict and 1 with --strict.
    r_soft = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--check-descriptions", "--json"],
        capture_output=True, text=True, check=False,
    )
    assert r_soft.returncode == 0
    assert json.loads(r_soft.stdout)["summary"]["flagged"] == 2
    r_strict = subprocess.run(
        [sys.executable, str(TOOL_INDEX), "--repo", str(repo), "--check-descriptions", "--strict"],
        capture_output=True, text=True, check=False,
    )
    assert r_strict.returncode == 1

    # Real ADE repo: all 4 of Dann Chat 6's blind queries now land in top 3!
    real_idx = ti.build_index(repos=[REPO])
    for query, expected in (
        ("make sure every quote in a summary actually appears in the transcript it cites", "ade-handoff-verify"),
        ("is this quote real or did the model invent it", "ade-handoff-verify"),
        ("a rule says run the checker but names no path", "instruction-lint"),
        ("verify handoff quotes", "ade-handoff-verify"),
    ):
        top = [h["name"] for h in ti.search_index(real_idx, query, limit=3)]
        assert expected in top, f"query={query!r} expected {expected!r} in top 3, got {top}"


