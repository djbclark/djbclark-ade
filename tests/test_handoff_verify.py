"""Tests for bin/ade_handoff_verify.py (deterministic pointer, section, and quote checker)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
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
    (src / "notes(1).md").write_text("# Notes\nline 2\n", encoding="utf-8")
    (repo / "notes.md").write_text("# Root notes\n", encoding="utf-8")
    handoffs = repo / "docs" / "handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "local.md").write_text("# Local relative\n", encoding="utf-8")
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
                    'and say "yes" to upstreaming.\n'
                    "[Assistant] Recorded ruling and verified src/app.py lines 5-12. "
                    "Assistant-only phrase that operator never said.\n"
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
Ship deterministic handoff checks in [app.py](src/app.py#L5-L12), [parens](src/notes(1).md#L1-L2), [angle](<notes.md>), and [rel](./local.md).

## Where We Are
Core code implemented at [app.py]({app_uri}:1-20); see also [external](https://example.com/docs).

## What We Tried
Tried regex-only scanning without fence stripping; rejected because Quick Start examples matched.

## Key Decisions
Chose deterministic stdlib checker over LLM summarization.

## Decisions
- [ruling] "Wherever possible, we should outsource things to djbclark-ade repo, and say "yes" to upstreaming." (djbclark, 2026-11-28)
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


def test_clean_handoff_passes_with_balanced_parens_angle_dest_and_speaker_attribution(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_curr_2026-11-29_bbbb.md"
    handoff.write_text(_clean_handoff_text(repo, transcript), encoding="utf-8")

    report = hv.verify_handoff(handoff, repo_root=repo, strict_paths=True)
    assert report["ok"] is True, report["findings"]
    assert report["has_speaker_attribution"] is True
    assert report["checks"]["pointers_checked"] >= 7
    assert report["checks"]["quotes_checked"] == 2


def test_ruling_requires_operator_speaker_word_boundaries_and_transcript(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)

    # 1. Assistant-only phrase MUST FAIL as a [ruling] (P1 #2)
    h_asst = handoffs / "HANDOFF_standalone-1111_asst_2026-11-29_1111.md"
    h_asst.write_text(
        """---
schema_version: 1
handoff_id: 1111
lineage: none
repo: r
branch: main
head_sha: deadbeef
created_at: 2026-11-29T02:00:00Z
---
## The Goal
Goal.
## Where We Are
State.
## What We Tried
Tried.
## Key Decisions
Decided.
## Decisions
- [ruling] "Assistant-only phrase that operator never said." (djbclark, 2026-11-28)
## Where We're Going
1. Next.
## Quick Start
Run.
""",
        encoding="utf-8",
    )
    rep_asst = hv.verify_handoff(h_asst, repo_root=repo, transcript_paths=[transcript])
    assert rep_asst["ok"] is False
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_asst["findings"])

    # 2. Mid-word slice MUST FAIL word-boundary check ("outsource things to djbclark-ad")
    h_mid = handoffs / "HANDOFF_standalone-1111_mid_2026-11-29_2222.md"
    h_mid.write_text(
        h_asst.read_text().replace(
            "Assistant-only phrase that operator never said.",
            "outsource things to djbclark-ad",
        ),
        encoding="utf-8",
    )
    rep_mid = hv.verify_handoff(h_mid, repo_root=repo, transcript_paths=[transcript])
    assert rep_mid["ok"] is False
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_mid["findings"])

    # 3. Missing --transcript with [ruling] fails cleanly (P2 #3)
    rep_no_t = hv.verify_handoff(h_asst, repo_root=repo)
    assert rep_no_t["ok"] is False
    assert any(f["code"] == "UNVERIFIED_RULING_NO_TRANSCRIPT" for f in rep_no_t["findings"])

    # 4. Unattributed plain-text dump cannot verify operator [ruling] (P1 #2)
    plain = tmp_path / "plain.txt"
    plain.write_text("Assistant-only phrase that operator never said.\n", encoding="utf-8")
    rep_plain = hv.verify_handoff(h_asst, repo_root=repo, transcript_paths=[plain])
    assert rep_plain["ok"] is False
    assert any(f["code"] == "UNVERIFIED_ATTRIBUTION" for f in rep_plain["findings"])


def test_strict_frontmatter_missing_empty_unterminated_duplicates_and_quotes(tmp_path):
    repo, handoffs, _ = _write_clean_repo(tmp_path)

    # Missing frontmatter block
    h_missing = handoffs / "no_fm.md"
    h_missing.write_text("## The Goal\nOk\n", encoding="utf-8")
    r_m = hv.verify_handoff(h_missing, repo_root=repo, require_sections=False)
    assert "MISSING_FRONTMATTER_BLOCK" in {f["code"] for f in r_m["findings"]}
    assert "MISSING_FRONTMATTER" in {f["code"] for f in r_m["findings"]}

    # Unterminated frontmatter
    h_unt = handoffs / "unterm.md"
    h_unt.write_text("---\nschema_version: 1\n## The Goal\nOk\n", encoding="utf-8")
    r_u = hv.verify_handoff(h_unt, repo_root=repo, require_sections=False)
    assert "UNTERMINATED_FRONTMATTER" in {f["code"] for f in r_u["findings"]}

    # Empty frontmatter
    h_emp = handoffs / "empty_fm.md"
    h_emp.write_text("---\n---\n## The Goal\nOk\n", encoding="utf-8")
    r_e = hv.verify_handoff(h_emp, repo_root=repo, require_sections=False)
    assert "EMPTY_FRONTMATTER" in {f["code"] for f in r_e["findings"]}
    assert "MISSING_FRONTMATTER" in {f["code"] for f in r_e["findings"]}

    # Duplicate key + unbalanced quote
    h_dup = handoffs / "dup_fm.md"
    h_dup.write_text(
        '---\nschema_version: 1\nhandoff_id: aaaa\nhandoff_id: bbbb\nlineage: "broken\nrepo: r\nbranch: m\nhead_sha: deadbeef\ncreated_at: 2026-11-29\n---\n',
        encoding="utf-8",
    )
    r_d = hv.verify_handoff(h_dup, repo_root=repo, require_sections=False)
    codes = {f["code"] for f in r_d["findings"]}
    assert "DUPLICATE_FRONTMATTER_KEY" in codes
    assert "MALFORMED_FRONTMATTER_VALUE" in codes


def test_malformed_line_refs_huge_ints_nonlocal_file_uri_and_empty_fences(tmp_path):
    repo, handoffs, _ = _write_clean_repo(tmp_path)
    h = handoffs / "HANDOFF_standalone-1111_edge_2026-11-29_3333.md"
    huge = "9" * 5000
    h.write_text(
        f"""---
schema_version: 1
handoff_id: 3333
lineage: none
repo: r
branch: main
head_sha: deadbeef
created_at: 2026-11-29T02:00:00Z
---
## The Goal
Bad refs: [malformed](src/app.py#L12-L), [huge](src/app.py#L{huge}), [col](src/app.py:12-), [remote](file://evil.example/etc/passwd).

## Where We Are
    ```
Indented 4 spaces is NOT a CommonMark fence, so [dead-still-caught](src/does-not-exist.py) must be checked!

## What We Tried
```
```

## Key Decisions
Decided.

## Where We're Going
1. Fix.

## Quick Start
Run.
""",
        encoding="utf-8",
    )
    rep = hv.verify_handoff(h, repo_root=repo)
    assert rep["ok"] is False
    codes = [f["code"] for f in rep["findings"]]
    assert codes.count("INVALID_LINE_RANGE") == 3
    assert "INVALID_FILE_URI" in codes
    assert "DEAD_POINTER" in codes  # indented 4 spaces did not hide prose!
    assert "EMPTY_SECTION" in codes  # empty ```\n``` block counted as empty section!


def test_fifo_nonblocking_and_symlink_and_deep_json_rejected(tmp_path):
    repo, handoffs, _ = _write_clean_repo(tmp_path)
    fifo = tmp_path / "hang.md"
    os.mkfifo(fifo, 0o600)
    t0 = time.monotonic()
    with pytest.raises(hv.VerifyInputError, match="not a regular file"):
        hv.verify_handoff(fifo)
    assert time.monotonic() - t0 < 2.0

    # Deeply nested JSON transcript raises VerifyInputError (CLI exit 2), never uncaught RecursionError
    deep_json = tmp_path / "deep.json"
    deep_json.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    handoff = handoffs / "HANDOFF_standalone-1111_ok_2026-11-29_4444.md"
    handoff.write_text(
        "---\nschema_version: 1\nhandoff_id: 4444\nlineage: none\nrepo: r\nbranch: m\nhead_sha: deadbeef\ncreated_at: 2026-11-29\n---\n"
        "## The Goal\nG\n## Where We Are\nW\n## What We Tried\nT\n## Key Decisions\nK\n## Where We're Going\n1. N\n## Quick Start\nQ\n",
        encoding="utf-8",
    )
    with pytest.raises(hv.VerifyInputError):
        hv.verify_handoff(handoff, repo_root=repo, transcript_paths=[deep_json])

    # Symlink target in markdown link rejected as UNSAFE_POINTER
    sym_target = repo / "src" / "sym.py"
    sym_target.symlink_to(repo / "src" / "app.py")
    h_sym = handoffs / "HANDOFF_standalone-1111_sym_2026-11-29_5555.md"
    h_sym.write_text(handoff.read_text() + "\nSee [sym](src/sym.py).\n", encoding="utf-8")
    rep_sym = hv.verify_handoff(h_sym, repo_root=repo)
    assert any(f["code"] == "UNSAFE_POINTER" for f in rep_sym["findings"])


def test_jsonl_speaker_attribution_ignores_metadata_and_assistant(tmp_path):
    repo, handoffs, _ = _write_clean_repo(tmp_path)
    jsonl = tmp_path / "session.jsonl"
    jsonl.write_text(
        json.dumps({"role": "user", "text": "Capture the transcript\n  before archive, verified by a checker.", "meta": "secret metadata phrase"})
        + "\n"
        + json.dumps({"role": "assistant", "text": "Assistant reply text that is not an operator ruling."})
        + "\n",
        encoding="utf-8",
    )
    h = handoffs / "HANDOFF_standalone-1111_jsonl_2026-11-29_eeee.md"
    h.write_text(
        """---
schema_version: 1
handoff_id: eeee
lineage: none
repo: example-repo
branch: main
head_sha: 1234567
created_at: 2026-11-29T02:00:00Z
---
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
    report = hv.verify_handoff(h, repo_root=repo, transcript_paths=[jsonl])
    assert report["ok"] is True, report["findings"]
    assert report["checks"]["quotes_checked"] == 1

    # Metadata phrase must NOT pass as a ruling
    h_meta = handoffs / "HANDOFF_standalone-1111_meta_2026-11-29_ffff.md"
    h_meta.write_text(h.read_text().replace("Capture the transcript before archive, verified by a checker.", "secret metadata phrase"), encoding="utf-8")
    rep_meta = hv.verify_handoff(h_meta, repo_root=repo, transcript_paths=[jsonl])
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_meta["findings"])


def test_cli_exit_codes(tmp_path):
    repo, handoffs, transcript = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_curr_2026-11-29_bbbb.md"
    handoff.write_text(_clean_handoff_text(repo, transcript), encoding="utf-8")

    r0 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(handoff), "--repo-root", str(repo), "--json"],
        capture_output=True,
        text=True,
    )
    assert r0.returncode == 0
    assert json.loads(r0.stdout)["ok"] is True

    bad = handoffs / "bad.md"
    bad.write_text("## The Goal\nSee [x](TBD)\n", encoding="utf-8")
    r1 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(bad), "--repo-root", str(repo)],
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 1
    assert "PLACEHOLDER_POINTER" in r1.stdout

    sym = tmp_path / "sym.md"
    sym.symlink_to(handoff)
    r2 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(sym)],
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 2
