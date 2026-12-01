"""The `/ade` skill (#1130): structure, folded `ade-update` content, the deprecated alias, and zero invented commands.

Every `~/src/djbclark-ade/bin/<tool> ... --flag` the skill documents must name a real script in `bin/` and a flag that
the script (or its Python module beside it) actually defines; `instruction-lint --check-refs --strict` must be clean on
the skill's own files.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
ADE = ROOT / "skills" / "ade"
SKILL = ADE / "SKILL.md"
ONBOARD = ADE / "references" / "onboard.md"
ALIAS = ROOT / "skills" / "ade-update" / "SKILL.md"
SKILL_FILES = [SKILL, ONBOARD, ALIAS]


def _split(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text()
    assert text.startswith("---\n"), path
    _, fm, body = text.split("---\n", 2)
    return yaml.safe_load(fm), body


def test_frontmatter_follows_the_agent_skills_spec():
    fm, body = _split(SKILL)
    assert fm["name"] == "ade" == ADE.name
    assert 0 < len(fm["description"]) <= 1024  # agentskills.io/specification limit
    for trigger in ("/ade update", "/ade onboard", "/ade doctor", "update the ADE", "are my skills current"):
        assert trigger in fm["description"], trigger
    assert len(body.splitlines()) < 500  # spec and Claude Code docs: keep SKILL.md under 500 lines
    # Arguments are read from the request, not a Claude-only placeholder, so Codex/Pi/Hermes behave the same.
    assert "$ARGUMENTS" not in body


def test_every_subcommand_has_a_section():
    _, body = _split(SKILL)
    for heading in ("## A. Use and find", "## B. Update", "## C. Onboard", "## D. Doctor"):
        assert heading in body, heading


def test_routing_table_points_at_existing_standalone_skills():
    _, body = _split(SKILL)
    for name in ("fan-out", "model-routing", "self-handoff", "tidy", "watch", "steps", "loose", "graft", "mcp-find"):
        assert f"| `{name}` |" in body, name
        assert (ROOT / "skills" / name / "SKILL.md").is_file(), name


def test_update_section_keeps_every_ade_update_rule():
    _, body = _split(SKILL)
    update = body.split("## B. Update", 1)[1].split("## C. Onboard", 1)[0]
    for needle in (
        "bin/ade-update --check", "--json", "--ff-only", "BIN_LINKS", "graft-hooks.cjs", "~/.local/state/ade/applied",
        "`0` current", "`10` behind", "`2` usage", "`3` the branch cannot", "`4` git",
        "skill-everywhere --check NAME", "do not overwrite it", "never overwrite it", "do not stash, reset or merge",
        "report-only", "never read its result through a pipe", "expect exit `0`",
    ):
        assert needle in update, needle


def test_deprecated_alias_redirects_to_ade_update():
    fm, body = _split(ALIAS)
    assert fm["name"] == "ade-update"
    assert fm["description"].startswith("Deprecated alias for /ade update")
    assert len(fm["description"]) < 200  # the alias adds no trigger weight to the skill listing
    assert "[`../ade/SKILL.md`](../ade/SKILL.md)" in body
    assert '"B. Update"' in body and "## B. Update" in SKILL.read_text()
    assert "passing all arguments unchanged" in body


def test_relative_links_resolve_and_stay_one_level_deep():
    for path in (SKILL, ONBOARD, ALIAS):
        for target in re.findall(r"\]\((?!https?:|#)([^)]+)\)", path.read_text()):
            assert (path.parent / target).resolve().is_file(), (path, target)
    nested = [p for p in ADE.rglob("*") if p.is_file() and len(p.relative_to(ADE).parts) > 2]
    assert not nested, nested


def test_skill_everywhere_copy_safe_no_symlinks():
    # skill-everywhere's copy target refuses a skill holding a symlink that leaves it (bin/skill-everywhere header).
    assert not [p for p in ADE.rglob("*") if p.is_symlink()]


_SPAN = re.compile(r"`([^`\n]+)`")
# Tools whose first positional word is a subcommand; an invented one (`ade-install diagnose`) must fail.
_SUBCOMMAND_TOOLS = {"ade-install", "ade-git-guard", "ade_claims.py"}


def _sources(tool: str) -> str:
    texts = [(ROOT / "bin" / tool).read_text()]
    module = ROOT / "bin" / (tool.replace("-", "_").removesuffix(".py") + ".py")
    if module.is_file():
        texts.append(module.read_text())
    if tool == "ade-git-guard":  # `claim ls` runs `ade_claims.py list`
        texts.append((ROOT / "bin" / "ade_claims.py").read_text())
    return "\n".join(texts)


def _bin_commands(text: str):
    """Yield (tool, argv-after-tool) for every backticked command naming a script in bin/, with or without a path."""
    fenced = re.findall(r"^```[a-z]*\n(.*?)^```", text, re.M | re.S)
    for span in _SPAN.findall(text) + [ln for block in fenced for ln in block.splitlines()]:
        words = span.split()
        while words and re.fullmatch(r"[A-Z_]+=\S*", words[0]):  # `VAR=value cmd ...`
            words = words[1:]
        if words and words[0] == "python3":
            words = words[1:]
        if not words:
            continue
        head = words[0]
        if (head.startswith("~/src/djbclark-ade/bin/") or head.startswith("bin/")) and not head.endswith("/"):
            tool = head.rsplit("/", 1)[1]
            assert (ROOT / "bin" / tool).is_file(), ("invented bin path", span)
        elif "/" not in head and (head.endswith(".py") or "-" in head) and (ROOT / "bin" / head).is_file():
            tool = head
        else:
            continue
        yield tool, words[1:]


def test_documented_bin_commands_and_flags_exist():
    seen = 0
    for path in SKILL_FILES:
        for tool, rest in _bin_commands(path.read_text()):
            src = _sources(tool)
            for word in rest:
                flag = re.match(r"(--[a-z][a-z-]*)", word)
                if flag:  # whole-token match: `--check-ref` must not pass on `--check-refs`
                    assert re.search(rf"(?<![\w-]){re.escape(flag.group(1))}(?![\w-])", src), (path.name, tool, word)
                    seen += 1
            if tool in _SUBCOMMAND_TOOLS and rest and re.fullmatch(r"[a-z][a-z-]*", rest[0]):
                sub = rest[0]
                assert re.search(rf"""['"]{sub}['"]|^\s*{sub}\)""", src, re.M), (path.name, tool, sub)
                seen += 1
    assert seen >= 15


def test_digest_and_check_refs_are_documented_as_separate_runs():
    # instruction-lint refuses `--digest` with `--check-refs` (exit 2); the skill must never combine them.
    for path in SKILL_FILES:
        for line in path.read_text().splitlines():
            assert not ("--digest" in line and "--check-refs" in line and "instruction-lint --" in line), line


def test_docs_skills_lists_ade_and_the_alias():
    text = (ROOT / "docs" / "skills.md").read_text()
    assert "| [`ade`](../skills/ade/SKILL.md) |" in text
    assert "| `ade-update` | Deprecated thin alias" in text


def test_instruction_lint_check_refs_is_clean_on_the_skill_files():
    argv = [sys.executable, str(ROOT / "bin" / "instruction-lint"), "--root", str(ROOT), "--check-refs", "--strict",
            *(str(p) for p in SKILL_FILES)]
    r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
