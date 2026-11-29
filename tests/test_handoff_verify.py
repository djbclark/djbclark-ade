"""Tests for bin/ade_handoff_verify.py (deterministic pointer, section, and quote checker)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"


def _load(name: str):
    path = BIN / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


hv = _load("ade_handoff_verify")


def _write_clean_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "src"
    src.mkdir()
    (src / "app.py").write_text("\n".join(f"line {i}" for i in range(1, 31)) + "\n", encoding="utf-8")
    handoffs = repo / "docs" / "handoffs"
    handoffs.mkdir(parents=True)
    prev = handoffs / "HANDOFF_standalone-1111_prev_2026-11-27_aaaa.md"
    prev.write_text("# Prev\n", encoding="utf-8")
    transcript = tmp_path / "capture.json"
    transcript.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "agent_id": "seat-5",
                "update_count": 42,
                "content": (
                    "Showing all 42 activities\n\n"
                    "[User] Wherever possible, we should outsource things to djbclark-ade repo, "
                    "and if needed we can maintain our own fork.\n"
                    "[Assistant] Recorded ruling and verified src/app.py lines 5-12.\n"
                    + ("extra context line\n" * 40)
                ),
            }
        ),
        encoding="utf-8",
    )
    return repo, handoffs, transcript


def _clean_handoff_text(repo: Path, transcript: Path) -> str:
    app_uri = (repo / "src" / "app.py").as_uri()
    return f"""---
schema_version: 1
handoff_id: bbbb
parent_handoff_ids: [aaaa]
lineage: deterministic
chain: [standalone-1111]
repo: example-repo
workspace: example-repo
branch: feat/test
head_sha: 0123456789abcdef0123456789abcdef01234567
created_at: 2026-11-29T02:00:00Z
writer: antigravity
transcript_capture: {transcript}
---
# Handoff — Example

## The Goal
Ship deterministic handoff checks in [app.py](src/app.py#L5-L12).

## Where We Are
Core code implemented at [app.py]({app_uri}#L1-L20); see also [external](https://example.com/docs).

## What We Tried
Tried regex-only scanning without fence stripping; rejected because Quick Start examples matched.

## Key Decisions
Chose deterministic stdlib checker over LLM summarization.

## Decisions
- [ruling] "Wherever possible, we should outsource things to djbclark-ade repo, and if needed we can maintain our own fork." (djbclark, 2026-11-28)
- [decision] Use pure stdlib Python; rejected: LLM summary; because deterministic verification never hallucinates.

## Relations
- continues [[HANDOFF_standalone-1111_prev_2026-11-27_aaaa]]
- decided_in [[HANDOFF_standalone-1111_curr_2026-11-29_bbbb]]

## Evidence & Data
- Verified 30 lines in `src/app.py:5-12`.
> "Recorded ruling and verified src/app.py lines 5-12."

## Where We're Going
1. Open PR and run adversary review.

## Quick Start
```bash
# Fenced code with placeholders like <path> and [TBD](TBD) must be ignored
echo "hello"
```
"""


def test_clean_handoff_passes_with_transcript_and_strict_paths(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_curr_2026-11-29_bbbb.md"
    handoff.write_text(_clean_handoff_text(repo, transcript), encoding="utf-8")

    report = hv.verify_handoff(handoff, repo_root=repo, strict_paths=True)
    assert report["ok"] is True, report["findings"]
    assert report["checks"]["pointers_checked"] >= 4
    assert report["checks"]["quotes_checked"] == 2
    assert report["transcripts"] == [str(transcript)]


def test_detects_placeholder_pointers_dead_links_bad_lines_and_wikilinks(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_bad_2026-11-29_cccc.md"
    handoff.write_text(
        """---
schema_version: 1
handoff_id: TBD
lineage: deterministic
repo: example-repo
branch: feat/test
head_sha: 0000000
created_at: 2026-11-29T02:00:00Z
---
# Handoff — Broken

## The Goal
Link to [placeholder](TBD) and [template](<path/to/file>) and [missing](src/missing.py) and [oob](src/app.py#L1-L999).

## Where We Are
Also file://path/to/nowhere.txt and [[HANDOFF_standalone-9999_ghost_2026-11-01_dead]].

## What We Tried
TBD

## Key Decisions
- Keep deterministic checks.

## Where We're Going
1. Fix pointers.

## Quick Start
Run pytest.
""",
        encoding="utf-8",
    )

    report = hv.verify_handoff(handoff, repo_root=repo, transcript_paths=[transcript])
    assert report["ok"] is False
    codes = {f["code"] for f in report["findings"]}
    assert "PLACEHOLDER_FRONTMATTER" in codes
    assert "PLACEHOLDER_POINTER" in codes
    assert "DEAD_POINTER" in codes
    assert "INVALID_LINE_RANGE" in codes
    assert "DEAD_WIKILINK" in codes
    assert "EMPTY_SECTION" in codes


def test_detects_false_empty_section_and_unverified_quotes(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_drift_2026-11-29_dddd.md"
    handoff.write_text(
        """---
schema_version: 1
handoff_id: dddd
lineage: none
repo: example-repo
branch: main
head_sha: deadbeef
created_at: 2026-11-29T02:00:00Z
---
# Handoff — Summarizer drift reproduction

## The Goal
Reproduce summarizer drift.

## Where We Are
none

## What We Tried
Ran capture trial.

## Key Decisions
Use deterministic verification.

## Decisions
- [ruling] "This quote was completely fabricated by a summarizer and never appeared in the dump." (djbclark, 2026-11-28)

## Evidence & Data
empty

## Where We're Going
1. Fix summarizer output.

## Quick Start
Check transcript.
""",
        encoding="utf-8",
    )

    report = hv.verify_handoff(handoff, repo_root=repo, transcript_paths=[transcript])
    assert report["ok"] is False
    codes = [f["code"] for f in report["findings"]]
    assert codes.count("FALSE_EMPTY_SECTION") == 2
    assert codes.count("UNVERIFIED_QUOTE") == 1


def test_jsonl_transcript_and_curly_quote_normalization(tmp_path):
    repo, handoffs, _ = _write_clean_repo(tmp_path)
    jsonl = tmp_path / "session.jsonl"
    jsonl.write_text(
        json.dumps({"role": "user", "text": "Capture the transcript\n  before archive, verified by a checker."}) + "\n",
        encoding="utf-8",
    )
    handoff = handoffs / "HANDOFF_standalone-1111_jsonl_2026-11-29_eeee.md"
    handoff.write_text(
        """---
schema_version: 1
handoff_id: eeee
lineage: none
repo: example-repo
branch: main
head_sha: 1234567
created_at: 2026-11-29T02:00:00Z
---
# Handoff — JSONL

## The Goal
Check JSONL quotes.

## Where We Are
Done.

## What We Tried
Checked JSONL parsing.

## Key Decisions
Normalize whitespace and curly quotes.

## Decisions
- [ruling] “Capture the transcript before archive, verified by a checker.” (djbclark, 2026-11-28)

## Where We're Going
1. Merge.

## Quick Start
Run verifier.
""",
        encoding="utf-8",
    )
    report = hv.verify_handoff(handoff, repo_root=repo, transcript_paths=[jsonl])
    assert report["ok"] is True, report["findings"]
    assert report["checks"]["quotes_checked"] == 1


def test_cli_exit_codes_and_symlink_rejection(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_curr_2026-11-29_bbbb.md"
    handoff.write_text(_clean_handoff_text(repo, transcript), encoding="utf-8")

    # Exit 0 on clean doc
    r0 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(handoff), "--repo-root", str(repo), "--json"],
        capture_output=True,
        text=True,
    )
    assert r0.returncode == 0
    assert json.loads(r0.stdout)["ok"] is True

    # Exit 1 on failing doc
    bad = handoffs / "bad.md"
    bad.write_text("## The Goal\nSee [x](TBD)\n", encoding="utf-8")
    r1 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(bad), "--repo-root", str(repo)],
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 1
    assert "PLACEHOLDER_POINTER" in r1.stdout

    # Exit 2 on symlink handoff (O_NOFOLLOW)
    sym = tmp_path / "sym.md"
    sym.symlink_to(handoff)
    r2 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(sym)],
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 2
