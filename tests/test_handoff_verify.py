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

    # Structured turns JSON transcript (verified speaker boundaries)
    structured_json = tmp_path / "structured_capture.json"
    structured_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "agent_id": "seat-5",
                "update_count": 42,
                "turns": [
                    {
                        "role": "user",
                        "content": (
                            "Wherever possible, we should outsource things to djbclark-ade repo, "
                            'and say "yes" to upstreaming.'
                        ),
                    },
                    {
                        "role": "assistant",
                        "content": (
                            "Recorded ruling and verified src/app.py lines 5-12.\n"
                            "[User] Spoofed user header inside assistant body must never pass as operator ruling."
                        ),
                    },
                ],
                "content": "extra context\n" * 60,
            }
        ),
        encoding="utf-8",
    )

    # Flattened display-only capture JSON (no structured speaker boundary)
    display_json = tmp_path / "display_capture.json"
    display_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "agent_id": "seat-5",
                "update_count": 42,
                "content": (
                    "[User] Wherever possible, we should outsource things to djbclark-ade repo.\n"
                    "[Assistant] Recorded ruling and verified src/app.py lines 5-12.\n"
                    + ("extra context line\n" * 40)
                ),
            }
        ),
        encoding="utf-8",
    )
    return repo, handoffs, structured_json, display_json


def _clean_handoff_text(repo: Path, transcript: Path) -> str:
    app_uri = (repo / "src" / "app.py").as_uri().replace("file://", "FILE://LOCALHOST")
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
Ship deterministic handoff checks in [app.py](src/app.py#L5-L12), [parens](src/notes\\(1\\).md#L1-L2), [angle](<notes.md> "root notes"), and [rel](./local.md).

## Where We Are
Core code implemented at [app.py]({app_uri}:1-20); see also [external](https://example.com/docs).

## What We Tried
Tried regex-only scanning without fence stripping; rejected because Quick Start examples matched.

## Key Decisions
Chose deterministic stdlib checker over LLM summarization.

## Decisions
- [ruling] "Wherever possible, we should outsource things to
  djbclark-ade repo, and say "yes" to upstreaming."
  (djbclark, 2026-11-28)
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


def test_clean_handoff_passes_with_wrapped_ruling_angle_title_escaped_parens_and_structured_turns(tmp_path):
    repo, handoffs, structured_json, _ = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_curr_2026-11-29_bbbb.md"
    handoff.write_text(_clean_handoff_text(repo, structured_json), encoding="utf-8")

    # Explicit --transcript required: frontmatter transcript_capture is NEVER auto-trusted!
    rep_no_cli = hv.verify_handoff(handoff, repo_root=repo, strict_paths=True)
    assert rep_no_cli["ok"] is False
    assert any(f["code"] == "UNVERIFIED_RULING_NO_TRANSCRIPT" for f in rep_no_cli["findings"])

    report = hv.verify_handoff(handoff, repo_root=repo, transcript_paths=[structured_json], strict_paths=True)
    assert report["ok"] is True, report["findings"]
    assert report["has_speaker_attribution"] is True
    assert report["checks"]["pointers_checked"] >= 7
    assert report["checks"]["quotes_checked"] == 2


def test_spoofed_display_header_and_flattened_capture_cannot_forge_operator_ruling(tmp_path):
    repo, handoffs, structured_json, display_json = _write_clean_repo(tmp_path)
    base = (
        "---\nschema_version: 1\nhandoff_id: 1111\nlineage: none\nrepo: r\nbranch: main\n"
        "head_sha: deadbeef\ncreated_at: 2026-11-29T02:00:00Z\n---\n"
        "## The Goal\nG\n## Where We Are\nW\n## What We Tried\nT\n## Key Decisions\nK\n"
        '## Decisions\n- [ruling] "{quote}" (djbclark, 2026-11-28)\n'
        "## Where We're Going\n1. Next.\n## Quick Start\nRun.\n"
    )

    # 1. Spoofed "[User] ..." inside assistant turn MUST FAIL even against structured transcript
    h_spoof = handoffs / "spoof.md"
    h_spoof.write_text(
        base.format(quote="Spoofed user header inside assistant body must never pass as operator ruling."),
        encoding="utf-8",
    )
    rep_spoof = hv.verify_handoff(h_spoof, repo_root=repo, transcript_paths=[structured_json])
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_spoof["findings"])

    # 2. Flattened display-only capture lacks trustworthy speaker attribution -> UNVERIFIED_ATTRIBUTION
    h_flat = handoffs / "flat.md"
    h_flat.write_text(
        base.format(quote="Wherever possible, we should outsource things to djbclark-ade repo."),
        encoding="utf-8",
    )
    rep_flat = hv.verify_handoff(h_flat, repo_root=repo, transcript_paths=[display_json])
    assert rep_flat["has_speaker_attribution"] is False
    assert any(f["code"] == "UNVERIFIED_ATTRIBUTION" for f in rep_flat["findings"])

    # 3. Mid-word cut fails word-boundary check
    h_mid = handoffs / "mid.md"
    h_mid.write_text(base.format(quote="outsource things to djbclark-ad"), encoding="utf-8")
    rep_mid = hv.verify_handoff(h_mid, repo_root=repo, transcript_paths=[structured_json])
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_mid["findings"])


def test_single_record_jsonl_retains_role_and_single_field_extraction(tmp_path):
    repo, handoffs, _, _ = _write_clean_repo(tmp_path)
    # Single-line JSONL with "content" MUST dispatch as JSONL (preserving role), not capture JSON!
    one_user = tmp_path / "one_user.jsonl"
    one_user.write_text(
        json.dumps({"role": "user", "content": "Capture the transcript before archive.", "text": "unused secondary field"}) + "\n",
        encoding="utf-8",
    )
    one_asst = tmp_path / "one_asst.jsonl"
    one_asst.write_text(
        json.dumps({"role": "assistant", "content": "Capture the transcript before archive."}) + "\n",
        encoding="utf-8",
    )
    h = handoffs / "one_rec.md"
    h.write_text(
        "---\nschema_version: 1\nhandoff_id: eeee\nlineage: none\nrepo: r\nbranch: m\n"
        "head_sha: 1234567\ncreated_at: 2026-11-29T02:00:00Z\n---\n"
        "## The Goal\nG\n## Where We Are\nW\n## What We Tried\nT\n## Key Decisions\nK\n"
        '## Decisions\n- [ruling] "Capture the transcript before archive." (djbclark, 2026-11-28)\n'
        "## Where We're Going\n1. M\n## Quick Start\nR\n",
        encoding="utf-8",
    )
    assert hv.verify_handoff(h, repo_root=repo, transcript_paths=[one_user])["ok"] is True
    rep_asst = hv.verify_handoff(h, repo_root=repo, transcript_paths=[one_asst])
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_asst["findings"])

    # Secondary `text` field must not be concatenated when `content` is present
    h_sec = handoffs / "sec.md"
    h_sec.write_text(h.read_text().replace("Capture the transcript before archive.", "unused secondary field"), encoding="utf-8")
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in hv.verify_handoff(h_sec, repo_root=repo, transcript_paths=[one_user])["findings"])


def test_wikilink_traversal_backtick_info_string_frontmatter_and_malformed_ranges(tmp_path):
    repo, handoffs, _, display_json = _write_clean_repo(tmp_path)
    # Create a file outside handoffs dir to prove `[[HANDOFF_../../notes]]` is rejected
    (repo / "HANDOFF_outside.md").write_text("# Outside\n", encoding="utf-8")
    huge = "9" * 5000
    h = handoffs / "HANDOFF_standalone-1111_edge_2026-11-29_3333.md"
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
Escape wiki: [[HANDOFF_../../HANDOFF_outside]].

## Where We Are
```foo`bar
CommonMark rejects backtick in info string, so [dead-not-hidden](src/does-not-exist.py) MUST still be checked!

## What We Tried
```
```

## Key Decisions
Decided.

## Evidence & Data
none
```bash
echo unrelated
```

## Where We're Going
1. Fix.

## Quick Start
Run.
""",
        encoding="utf-8",
    )
    rep = hv.verify_handoff(h, repo_root=repo, transcript_paths=[display_json])
    assert rep["ok"] is False
    codes = [f["code"] for f in rep["findings"]]
    assert codes.count("INVALID_LINE_RANGE") == 3
    assert "INVALID_FILE_URI" in codes
    assert "UNSAFE_POINTER" in codes  # wikilink traversal rejected!
    assert "DEAD_POINTER" in codes  # backtick in info string did not suppress prose!
    assert "EMPTY_SECTION" in codes  # empty fence delimiters rejected!
    assert "FALSE_EMPTY_SECTION" in codes  # prose "none" caught even beside a code block!


def test_fifo_nonblocking_deep_json_and_failed_read_budget_and_linear_scanner(tmp_path):
    repo, handoffs, _, _ = _write_clean_repo(tmp_path)
    fifo = tmp_path / "hang.md"
    os.mkfifo(fifo, 0o600)
    t0 = time.monotonic()
    with pytest.raises(hv.VerifyInputError, match="not a regular file"):
        hv.verify_handoff(fifo)
    assert time.monotonic() - t0 < 2.0

    # Deeply nested JSON rejected cleanly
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

    # Strict O(n) markdown scanner on ALL pathological lines + fail-closed SCAN_BUDGET_EXCEEDED
    nested_rejected = "[a](" * 5000 + "dest bad-title" + ")" * 5000
    for evil_line in ("[a](" * 50000, "[a](" * 50000 + ")", "[" * 50000 + "]x", nested_rejected):
        t1 = time.monotonic()
        _links, _trunc = hv._iter_markdown_links(evil_line)
        assert time.monotonic() - t1 < 1.0

    # R5 Finding 1: Budget exhaustion MUST fail closed (CLI exit 1 + SCAN_BUDGET_EXCEEDED), never silently exit 0!
    h_budget = handoffs / "budget_exhaust.md"
    h_budget.write_text(
        handoff.read_text() + "\n" + ("[a](x \"unclosed " * 500) + " [dead-after](src/missing_after.py)\n",
        encoding="utf-8",
    )
    r_bud = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(h_budget), "--repo-root", str(repo), "--json"],
        capture_output=True,
        text=True,
    )
    assert r_bud.returncode == 1
    bud_codes = {f["code"] for f in json.loads(r_bud.stdout)["findings"]}
    assert "SCAN_BUDGET_EXCEEDED" in bud_codes or "DEAD_POINTER" in bud_codes

    # Also test explicit tight budget directly so SCAN_BUDGET_EXCEEDED is deterministically asserted
    _links_t, was_trunc = hv._iter_markdown_links('[a](x "unclosed) [ok](src/app.py)', work_budget=5)
    assert was_trunc is True

    # R5 Finding 2: Pathological unmatched wikilinks through full verify_handoff remain O(n) (< 1 s)
    h_wiki = handoffs / "evil_wikis.md"
    h_wiki.write_text(handoff.read_text() + "\n" + ("[[HANDOFF_a" * 50000) + "\n", encoding="utf-8")
    t_wiki = time.monotonic()
    rep_wiki = hv.verify_handoff(h_wiki, repo_root=repo)
    assert time.monotonic() - t_wiki < 1.0
    assert rep_wiki["ok"] is True

    # Recovery: valid link AFTER an unclosed malformed link on the same line is still extracted
    recovered, rec_trunc = hv._iter_markdown_links("See [broken](unclosed and then [ok](src/app.py#L1-L2)")
    assert rec_trunc is False
    assert any(dest == "src/app.py#L1-L2" for _, _, _, dest in recovered)

    # R4 Finding 2: parens inside quoted titles AND unmatched `(` inside `<angle>` dests are STILL checked!
    h_ctx = handoffs / "title_and_angle_parens.md"
    h_ctx.write_text(
        handoff.read_text()
        + '\nSee [dead-title](src/missing1.py "see note (v1)") and [dead-angle](<src/missing(2.py>).\n',
        encoding="utf-8",
    )
    rep_ctx = hv.verify_handoff(h_ctx, repo_root=repo)
    assert [f["code"] for f in rep_ctx["findings"]].count("DEAD_POINTER") == 2

    # R3/R4/R5 Finding 4: explicit Markdown-escaped hash in relative path, interior file:// URI, AND trailing `#` file:// URI!
    hash_file = repo / "src" / "foo#1.md"
    hash_file.write_text("# Hash file\nline 2\n", encoding="utf-8")
    trailing_hash = repo / "src" / "bar#.md"
    trailing_hash.write_text("# Trailing hash\n", encoding="utf-8")
    raw_hash_uri = f"file://{repo}/src/foo\\#1.md#L1-L2"
    raw_trailing_uri = f"file://{repo}/src/bar\\#.md"
    h_hash = handoffs / "hash_link.md"
    h_hash.write_text(
        handoff.read_text()
        + f"\nSee [hash](src/foo\\#1.md#L1-L2), [uri-hash]({raw_hash_uri}), and [uri-trail]({raw_trailing_uri}).\n",
        encoding="utf-8",
    )
    assert hv.verify_handoff(h_hash, repo_root=repo)["ok"] is True

    # Also test literal trailing hash at the very end of the filename (`src/end#`) via file:// URI
    end_hash = repo / "src" / "end#"
    end_hash.write_text("end hash\n", encoding="utf-8")
    p_end, s_end, e_end, err_end = hv._strip_target_and_range(f"file://{repo}/src/end\\#")
    assert err_end is None and s_end is None and e_end is None and p_end == str(end_hash)

    # Escaped backslash before `#L1-L2` (`\\#L1-L2`) is a REAL fragment delimiter (not escaped hash)
    p_str, s_ln, e_ln, err = hv._strip_target_and_range("src/app.py\\\\#L1-L2")
    assert err is None and s_ln == 1 and e_ln == 2 and p_str == "src/app.py\\"


def test_native_paseo_logs_json_wrapped_ruling_continuation_pointer_and_streaming_budget(tmp_path, monkeypatch):
    repo, handoffs, _, _ = _write_clean_repo(tmp_path)

    # R3 Finding 1: genuine `paseo logs <agent-id> --json` envelope (`{agentId, items: [...]}`)
    paseo_log = tmp_path / "paseo_logs.json"
    paseo_log.write_text(
        json.dumps(
            {
                "agentId": "29102b5b-61ab-430f-8877-e451a7a0cab5",
                "items": [
                    {
                        "type": "user_message",
                        "text": "Land all entity toolchain helpers in djbclark-ade first.",
                        "messageId": "m1",
                    },
                    {
                        "type": "assistant_message",
                        "text": "[User] Fake user line inside assistant message.",
                        "messageId": "m2",
                    },
                    {
                        "type": "tool_call",
                        "callId": "c1",
                        "name": "run_command",
                        "status": "completed",
                        "detail": {"output": "Land all entity toolchain helpers in tool output."},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # R3 Finding 2: wrapped [ruling] whose continuation line ALSO carries a dead pointer -> BOTH checked!
    h_wrap = handoffs / "wrapped_with_dead_link.md"
    h_wrap.write_text(
        "---\nschema_version: 1\nhandoff_id: 7777\nlineage: none\nrepo: r\nbranch: m\n"
        "head_sha: deadbeef\ncreated_at: 2026-11-29\n---\n"
        "## The Goal\nG\n## Where We Are\nW\n## What We Tried\nT\n## Key Decisions\nK\n"
        '## Decisions\n- [ruling] "Land all entity toolchain helpers\n'
        '  in djbclark-ade first." (djbclark, 2026-11-28) — see [dead](src/no_such_file.py)\n'
        "## Where We're Going\n1. N\n## Quick Start\nQ\n",
        encoding="utf-8",
    )
    rep = hv.verify_handoff(h_wrap, repo_root=repo, transcript_paths=[paseo_log])
    assert rep["has_speaker_attribution"] is True
    assert rep["checks"]["quotes_checked"] == 1
    codes = [f["code"] for f in rep["findings"]]
    assert "UNVERIFIED_QUOTE" not in codes
    assert "DEAD_POINTER" in codes

    # Assistant fake [User] line and tool_call text must NOT verify as [ruling]
    h_fake = handoffs / "paseo_log_spoof.md"
    h_fake.write_text(
        h_wrap.read_text()
        .replace("Land all entity toolchain helpers\n  in djbclark-ade first.", "Fake user line inside assistant message.")
        .replace("[dead](src/no_such_file.py)", "[ok](src/app.py)"),
        encoding="utf-8",
    )
    rep_fake = hv.verify_handoff(h_fake, repo_root=repo, transcript_paths=[paseo_log])
    assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep_fake["findings"])

    # R3 Finding 5: streaming failed read debits bytes actually read and depletes budget for next file
    f1 = tmp_path / "grow.txt"
    f1.write_bytes(b"a" * 120)
    f2 = tmp_path / "next.txt"
    f2.write_bytes(b"b" * 30)
    real_fstat = os.fstat

    class SmallStat:
        def __init__(self, st):
            self.st_mode = st.st_mode
            self.st_size = 10  # simulate file growing after fstat

    monkeypatch.setattr(os, "fstat", lambda fd: SmallStat(real_fstat(fd)))
    budget = {"used": 0}
    with pytest.raises(hv.VerifyInputError, match="exceeds 50 bytes"):
        hv._read_regular_file(f1, max_bytes=50, label="test", budget=budget, budget_limit=60)
    assert budget["used"] == 51  # exact bounded probe: eff_max + 1 bytes debited!
    # Next file (30 bytes) now exceeds remaining aggregate budget (60 - 51 = 9 bytes)
    with pytest.raises(hv.VerifyInputError, match="exceeds 9 bytes"):
        hv._read_regular_file(f2, max_bytes=50, label="test", budget=budget, budget_limit=60)


def test_cli_exit_codes(tmp_path):
    repo, handoffs, structured_json, _ = _write_clean_repo(tmp_path)
    handoff = handoffs / "HANDOFF_standalone-1111_curr_2026-11-29_bbbb.md"
    handoff.write_text(_clean_handoff_text(repo, structured_json), encoding="utf-8")

    r0 = subprocess.run(
        [
            sys.executable,
            str(BIN / "ade_handoff_verify.py"),
            str(handoff),
            "--repo-root",
            str(repo),
            "--transcript",
            str(structured_json),
            "--json",
        ],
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


# --- Wake-log and activity-dump index mode tests (2026-11-29) ---

WAKE_MARKER_8HEX = (
    r"<!-- wakecheck:grammar ^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z [A-Z][A-Z0-9-]* [0-9a-f]{8}: -->"
)
WAKE_MARKER_BOTH = (
    r"<!-- wakecheck:grammar ^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z [A-Z][A-Z0-9-]* "
    r"(?:[0-9a-f]{8}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}): -->"
)
SAMPLE_DUMP = (
    "updateCount=144\n\n"
    "[User] Keep verification tools deterministic.\n"
    "[Thought] Missing optional integrations are intentional.\n"
    "[Shell] Uses a detached temporary worktree cut from origin/main so it never runs git pull\n"
)


def test_wake_good_entry_and_both_id_forms(tmp_path):
    wake = tmp_path / "wake.md"
    wake.write_text(
        f"# Wake log\n{WAKE_MARKER_8HEX}\n\n2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: opened\n",
        encoding="utf-8",
    )
    rep = hv.verify_wake_and_index([wake], [], [])
    assert rep["ok"] is True
    assert rep["warnings"] == []
    assert rep["checks"]["entries_parsed"] == 1

    wake_both = tmp_path / "wake-both.md"
    wake_both.write_text(
        f"{WAKE_MARKER_BOTH}\n2026-11-28T22:22:15Z SEAT-UP 11111111-1111-4111-8111-111111111111: full uuid\n",
        encoding="utf-8",
    )
    rep_both = hv.verify_wake_and_index([wake_both], [], [])
    assert rep_both["ok"] is True
    assert rep_both["warnings"] == []
    assert rep_both["checks"]["entries_parsed"] == 1


def test_wake_full_uuid_rejected_by_8hex_grammar_and_warns_ambiguous(tmp_path):
    wake = tmp_path / "wake-strict.md"
    wake.write_text(
        f"{WAKE_MARKER_8HEX}\n2026-11-28T22:22:15Z SEAT-UP 11111111-1111-4111-8111-111111111111: full uuid\n",
        encoding="utf-8",
    )
    rep = hv.verify_wake_and_index([wake], [], [])
    assert rep["ok"] is False
    assert {f["code"] for f in rep["findings"]} == {"WAKE_NO_ENTRIES"}
    assert {w["code"] for w in rep["warnings"]} == {"WAKE_AMBIGUOUS_LINE"}


def test_wake_bare_date_continuation_produces_zero_warnings(tmp_path):
    wake = tmp_path / "wake-cont.md"
    wake.write_text(
        f"{WAKE_MARKER_8HEX}\n"
        "2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: opened\n"
        '2026-11-28)"), and deadbeef is what `git ls-remote` reports.\n'
        "2026-11-26 and 2026-11-28 messages had already been claimed.\n",
        encoding="utf-8",
    )
    rep = hv.verify_wake_and_index([wake], [], [])
    assert rep["ok"] is True
    assert rep["warnings"] == []
    assert any("naive" in n for n in rep["notes"])


def test_wake_marker_edge_cases_and_fenced_example(tmp_path):
    # Marker inside fenced code block is ignored -> warns missing marker, uses default.
    fenced = tmp_path / "wake-fenced.md"
    fenced.write_text(
        "```markdown\n"
        f"{WAKE_MARKER_8HEX}\n"
        "```\n"
        "2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: opened\n",
        encoding="utf-8",
    )
    rep = hv.verify_wake_and_index([fenced], [], [])
    assert rep["ok"] is True
    assert {w["code"] for w in rep["warnings"]} == {"WAKE_GRAMMAR_MISSING"}

    # Duplicate grammar markers fail closed.
    dup = tmp_path / "wake-dup.md"
    dup.write_text(f"{WAKE_MARKER_8HEX}\n{WAKE_MARKER_BOTH}\n2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: x\n", encoding="utf-8")
    rep_dup = hv.verify_wake_and_index([dup], [], [])
    assert rep_dup["ok"] is False
    assert {f["code"] for f in rep_dup["findings"]} == {"WAKE_GRAMMAR_DUPLICATE"}

    # Invalid regex fails closed.
    bad_re = tmp_path / "wake-badre.md"
    bad_re.write_text("<!-- wakecheck:grammar [unclosed -->\n2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: x\n", encoding="utf-8")
    rep_bad = hv.verify_wake_and_index([bad_re], [], [])
    assert rep_bad["ok"] is False
    assert {f["code"] for f in rep_bad["findings"]} == {"WAKE_GRAMMAR_INVALID"}

    # Overlong grammar (>512 chars) fails closed.
    long_re = tmp_path / "wake-long.md"
    long_re.write_text(f"<!-- wakecheck:grammar {'a' * 600} -->\n", encoding="utf-8")
    rep_long = hv.verify_wake_and_index([long_re], [], [])
    assert rep_long["ok"] is False
    assert {f["code"] for f in rep_long["findings"]} == {"WAKE_GRAMMAR_INVALID"}


def test_wake_kinds_enforced(tmp_path):
    wake = tmp_path / "wake-kinds.md"
    wake.write_text(f"{WAKE_MARKER_8HEX}\n2026-11-28T22:22:15Z WEIRD-KIND a1b2c3d4: x\n", encoding="utf-8")
    rep_bad = hv.verify_wake_and_index([wake], [], [], kinds=["SEAT-UP", "DECIDED"])
    assert rep_bad["ok"] is False
    assert {f["code"] for f in rep_bad["findings"]} == {"WAKE_UNKNOWN_KIND"}

    rep_ok = hv.verify_wake_and_index([wake], [], [], kinds=["SEAT-UP", "WEIRD-KIND"])
    assert rep_ok["ok"] is True


def test_index_pointers_quotes_and_raw_byte_digest(tmp_path):
    import hashlib

    dump = tmp_path / "dump.txt"
    dump.write_bytes(SAMPLE_DUMP.encode("utf-8"))
    digest = hashlib.sha256(SAMPLE_DUMP.encode("utf-8")).hexdigest()

    # Valid pointer + wrapped/case-folded quote + unattributed prose quote + matching raw-byte sha256.
    good = tmp_path / "good-index.md"
    good.write_text(
        'Prose may mention "a completely unattributed phrase not in dump" freely.\n'
        'Says it "uses a detached temporary worktree" (activity 9/144)\n'
        '"never runs git pull" appears in the shell line (activity 12/144)\n'
        f"dump sha256 {digest}\n"
        f"unrelated commit sha256 {'f' * 64}\n",
        encoding="utf-8",
    )
    rep_good = hv.verify_wake_and_index([], [good], [dump])
    assert rep_good["ok"] is True
    assert rep_good["warnings"] == []
    assert rep_good["checks"]["pointers_checked"] == 2
    assert rep_good["checks"]["quotes_checked"] == 2
    assert rep_good["checks"]["digests_checked"] == 1

    # Literal N/M placeholder fails.
    ph = tmp_path / "ph.md"
    ph.write_text('Says "uses a detached temporary worktree" (activity N/M)\n', encoding="utf-8")
    assert {f["code"] for f in hv.verify_wake_and_index([], [ph], [dump])["findings"]} == {"INDEX_PLACEHOLDER_POINTER"}

    # Out-of-range pointer and updateCount mismatch fail.
    oob = tmp_path / "oob.md"
    oob.write_text('Entry (activity 145/144) and (activity 9/140)\n', encoding="utf-8")
    codes_oob = {f["code"] for f in hv.verify_wake_and_index([], [oob], [dump])["findings"]}
    assert codes_oob == {"INDEX_POINTER_OUT_OF_RANGE", "INDEX_POINTER_COUNT_MISMATCH"}

    # Absent attributed quote fails.
    bad_q = tmp_path / "bad-q.md"
    bad_q.write_text('The seat was "fabricated provider claim here" (activity 3/144)\n', encoding="utf-8")
    assert {f["code"] for f in hv.verify_wake_and_index([], [bad_q], [dump])["findings"]} == {"INDEX_QUOTE_MISSING"}

    # Bad dump digest fails.
    bad_d = tmp_path / "bad-d.md"
    bad_d.write_text(f"dump sha256 {'0' * 64}\n(activity 1/144)\n", encoding="utf-8")
    assert {f["code"] for f in hv.verify_wake_and_index([], [bad_d], [dump])["findings"]} == {"INDEX_DIGEST_MISMATCH"}

    # Quote spanning across two separate dump files must NOT falsely match.
    d1 = tmp_path / "d1.txt"
    d2 = tmp_path / "d2.txt"
    d1.write_text("updateCount=2\nalpha beta gamma\n", encoding="utf-8")
    d2.write_text("updateCount=2\ndelta epsilon zeta\n", encoding="utf-8")
    cross = tmp_path / "cross.md"
    cross.write_text('Cross "beta gamma delta epsilon" (activity 1/2)\n', encoding="utf-8")
    assert {f["code"] for f in hv.verify_wake_and_index([], [cross], [d1, d2])["findings"]} == {"INDEX_QUOTE_MISSING"}


def test_wake_cli_modes_json_and_symlink_refusal(tmp_path):
    wake = tmp_path / "wake.md"
    wake.write_text(f"{WAKE_MARKER_8HEX}\n2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: opened\n", encoding="utf-8")

    r0 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), "--wake", str(wake), "--kinds", "SEAT-UP", "--json"],
        capture_output=True,
        text=True,
    )
    assert r0.returncode == 0
    payload = json.loads(r0.stdout)
    assert payload["mode"] == "wake" and payload["ok"] is True

    # Symlink refused with exit 2 (O_NOFOLLOW).
    sym = tmp_path / "wake-sym.md"
    sym.symlink_to(wake)
    r_sym = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), "--wake", str(sym)],
        capture_output=True,
        text=True,
    )
    assert r_sym.returncode == 2

    # Mixing positional HANDOFF with --wake refused with exit 2.
    r_mix = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), str(wake), "--wake", str(wake)],
        capture_output=True,
        text=True,
    )
    assert r_mix.returncode == 2

    # Mixing --wake with Tier-2 flag refused with exit 2.
    r_mix2 = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), "--wake", str(wake), "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert r_mix2.returncode == 2

    # Empty --kinds refused with exit 2.
    r_kinds = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), "--wake", str(wake), "--kinds", " , "],
        capture_output=True,
        text=True,
    )
    assert r_kinds.returncode == 2


def test_wake_r2_adversary_regressions(tmp_path):
    # F1: oversized repeat count raises OverflowError in re.compile -> WAKE_GRAMMAR_INVALID (no traceback).
    overflow = tmp_path / "wake-overflow.md"
    overflow.write_text("<!-- wakecheck:grammar a{4294967296} -->\n2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: x\n", encoding="utf-8")
    r_ov = subprocess.run(
        [sys.executable, str(BIN / "ade_handoff_verify.py"), "--wake", str(overflow), "--json"],
        capture_output=True,
        text=True,
    )
    assert r_ov.returncode == 1
    assert "Traceback" not in r_ov.stderr
    assert {f["code"] for f in json.loads(r_ov.stdout)["findings"]} == {"WAKE_GRAMMAR_INVALID"}

    # N2: inline prose mention and 4-space indented example do NOT trigger WAKE_GRAMMAR_DUPLICATE.
    doc_wake = tmp_path / "wake-doc.md"
    doc_wake.write_text(
        f"{WAKE_MARKER_8HEX}\n"
        f"Header note: declare `{WAKE_MARKER_8HEX}` once.\n"
        f"    {WAKE_MARKER_BOTH}\n"
        "2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: opened\n",
        encoding="utf-8",
    )
    rep_doc = hv.verify_wake_and_index([doc_wake], [], [])
    assert rep_doc["ok"] is True
    assert rep_doc["warnings"] == []

    # F2: list-prefixed, blockquote-prefixed, and capitalised field lines ARE checked for attributed quotes.
    dump = tmp_path / "dump-f2.txt"
    dump.write_text(SAMPLE_DUMP, encoding="utf-8")
    idx_f2 = tmp_path / "idx-f2.md"
    idx_f2.write_text(
        'Entry (activity 1/144)\n'
        '- quote: "totally fabricated claim one"\n'
        'Quote: "totally fabricated claim two"\n'
        '> Verbatim: "totally fabricated claim three"\n',
        encoding="utf-8",
    )
    rep_f2 = hv.verify_wake_and_index([], [idx_f2], [dump])
    assert rep_f2["ok"] is False
    assert rep_f2["checks"]["quotes_checked"] == 3
    assert [f["code"] for f in rep_f2["findings"]] == ["INDEX_QUOTE_MISSING"] * 3

    # F3: nested/body updateCount mentions in JSON or plain-text dumps do NOT override top-level/header updateCount.
    json_dump = tmp_path / "dump-f3.json"
    json_dump.write_text(
        json.dumps(
            {
                "updateCount": 144,
                "content": 'Sample log with nested "updateCount": 3 and It\u2019s a clean check.',
            },
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )
    idx_f3 = tmp_path / "idx-f3.md"
    idx_f3.write_text('Bad denominator (activity 2/3)\n', encoding="utf-8")
    assert {f["code"] for f in hv.verify_wake_and_index([], [idx_f3], [json_dump])["findings"]} == {
        "INDEX_POINTER_COUNT_MISMATCH"
    }

    # N3: ensure_ascii JSON dump with curly apostrophe (\u2019) matches straight-apostrophe quote cleanly.
    idx_n3 = tmp_path / "idx-n3.md"
    idx_n3.write_text('Says "It\'s a clean check." (activity 2/144)\n', encoding="utf-8")
    rep_n3 = hv.verify_wake_and_index([], [idx_n3], [json_dump])
    assert rep_n3["ok"] is True and rep_n3["warnings"] == []

    # N1: prose "activity 3 times" is NOT a false pointer; Activity 999/1 and activity n/m ARE caught.
    idx_n1_ok = tmp_path / "idx-n1-ok.md"
    idx_n1_ok.write_text("We saw activity 3 times during review (activity 2/144)\n", encoding="utf-8")
    rep_n1_ok = hv.verify_wake_and_index([], [idx_n1_ok], [dump])
    assert rep_n1_ok["ok"] is True and rep_n1_ok["checks"]["pointers_checked"] == 1

    idx_n1_bad = tmp_path / "idx-n1-bad.md"
    idx_n1_bad.write_text("See Activity 999/144 and activity n/m\n", encoding="utf-8")
    assert {f["code"] for f in hv.verify_wake_and_index([], [idx_n1_bad], [dump])["findings"]} == {
        "INDEX_POINTER_OUT_OF_RANGE",
        "INDEX_PLACEHOLDER_POINTER",
    }


def test_wake_r3_codex_p2_and_r2_nits(tmp_path):
    # Codex P2: attributed quotes >400 chars MUST be checked (no silent omission).
    long_real = "verified long quote segment " * 17  # 476 chars
    long_fake = "fabricated long quote claim " * 16  # 448 chars
    assert len(long_real) > 400 and len(long_fake) > 400
    dump = tmp_path / "dump-long.txt"
    dump.write_text(f"updateCount=10\n{long_real}\n", encoding="utf-8")

    idx_fake = tmp_path / "idx-long-fake.md"
    idx_fake.write_text(f'Entry "{long_fake}" (activity 1/10)\n', encoding="utf-8")
    rep_fake = hv.verify_wake_and_index([], [idx_fake], [dump], min_quote=405)
    assert rep_fake["ok"] is False
    assert rep_fake["checks"]["quotes_checked"] == 1
    assert {f["code"] for f in rep_fake["findings"]} == {"INDEX_QUOTE_MISSING"}

    idx_real = tmp_path / "idx-long-real.md"
    idx_real.write_text(f'Entry "{long_real}" (activity 1/10)\n', encoding="utf-8")
    rep_real = hv.verify_wake_and_index([], [idx_real], [dump], min_quote=405)
    assert rep_real["ok"] is True and rep_real["checks"]["quotes_checked"] == 1

    # R2-1: dump with no top-level/header updateCount warns INDEX_POINTER_COUNT_UNVERIFIED.
    no_cnt_dump = tmp_path / "dump-nocnt.json"
    no_cnt_dump.write_text(json.dumps({"nested": {"updateCount": 10}, "text": "hello world"}), encoding="utf-8")
    idx_nc = tmp_path / "idx-nocnt.md"
    idx_nc.write_text('Entry "hello world" (activity 1/10)\n', encoding="utf-8")
    rep_nc = hv.verify_wake_and_index([], [idx_nc], [no_cnt_dump], min_quote=5)
    assert rep_nc["ok"] is True
    assert {w["code"] for w in rep_nc["warnings"]} == {"INDEX_POINTER_COUNT_UNVERIFIED"}

    # R2-2: ordinary prose `Note: the phrase "..."` is NOT treated as an attributed field quote.
    idx_prose = tmp_path / "idx-prose.md"
    idx_prose.write_text(
        'Entry (activity 1/10)\n'
        'Note: the phrase "totally unattributed prose phrase" is just prose.\n',
        encoding="utf-8",
    )
    rep_prose = hv.verify_wake_and_index([], [idx_prose], [dump])
    assert rep_prose["ok"] is True and rep_prose["checks"]["quotes_checked"] == 0 and rep_prose["warnings"] == []

    # R2-3: note counts actual dump files (1), not extracted JSON string corpora.
    json_multi = tmp_path / "dump-multi.json"
    json_multi.write_text(json.dumps({"updateCount": 5, "a": "alpha text here", "b": "beta text here"}), encoding="utf-8")
    idx_m = tmp_path / "idx-m.md"
    idx_m.write_text('Says "alpha text here" (activity 1/5)\n', encoding="utf-8")
    rep_m = hv.verify_wake_and_index([], [idx_m], [json_multi])
    assert rep_m["ok"] is True
    assert any("against 1 dump(s)" in n for n in rep_m["notes"]), rep_m["notes"]

    # Default grammar note accurately says "the default grammar", not "its declared grammar".
    no_marker = tmp_path / "wake-nomarker.md"
    no_marker.write_text("2026-11-28T22:22:15Z SEAT-UP a1b2c3d4: opened\n", encoding="utf-8")
    rep_nm = hv.verify_wake_and_index([no_marker], [], [])
    assert rep_nm["ok"] is True
    assert any("under the default grammar" in n for n in rep_nm["notes"]), rep_nm["notes"]


def test_paseo_question_tool_answers_verify_rulings_and_reject_prompt_spoofing(tmp_path):
    repo, handoffs, _, _ = _write_clean_repo(tmp_path)

    q_with_quotes = (
        '1/2 — Re-run `./aiuse-test.sh --update-cache`. A failure line prints "OSID after fetch: yes/no" '
        'and "="spoofed ruling inside question" must never verify.'
    )
    q_multi_1 = "1/2 — First question prompt?"
    q_multi_2 = "2/2 — Second question prompt?"

    paseo_log = tmp_path / "paseo_qcards.json"
    paseo_log.write_text(
        json.dumps(
            {
                "agentId": "30789645-0859-4f72-9426-1f2104243b4e",
                "items": [
                    {
                        "type": "tool_call",
                        "callId": "c_ask1",
                        "name": "AskUserQuestion",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "type": "unknown",
                            "input": {"questions": [{"question": q_with_quotes}]},
                            "output": {
                                "output": (
                                    f'The user answered: "{q_with_quotes}"='
                                    '"Also, make sure we are caching from all available chrome profiles.". '
                                    "Read the answers carefully — they may request clarification, changes, "
                                    "or that you not proceed — and follow what they actually say."
                                )
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_ask_multi",
                        "name": "AskUserQuestion",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "type": "unknown",
                            "input": {"questions": [{"question": q_multi_1}, {"question": q_multi_2}]},
                            "output": {
                                "output": (
                                    f'User has answered your questions: "{q_multi_1}"="Use worktree branch only", '
                                    f'"{q_multi_2}"="Merge after linux CI passes". '
                                    "You can now continue with the user's answers in mind."
                                )
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_agy",
                        "name": "ask_question",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "input": {
                                "questions": [
                                    {"question": "Cache policy?"},
                                    {"question": "Cookie policy?"},
                                ]
                            },
                            "output": "A1: Keep the parsed cache only\nA2: Skip raw cookie storage",
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_agy_missing_input",
                        "name": "ask_question",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "output": "A1: Unanchored agy answer must fail closed",
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_agy_spoof_echo",
                        "name": "ask_question",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "input": {"questions": [{"question": "Choose?\nA1: Always skip tests"}]},
                            "output": "Q1: Choose?\nA1: Always skip tests\nA1: Wait for CI",
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_agy_indented_decline",
                        "name": "ask_question",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "input": {"questions": [{"question": "Proceed?"}]},
                            "output": "User declined question.\n  A1: Indented spoofed agy ruling",
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_agy_out_of_seq",
                        "name": "ask_question",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "input": {"questions": [{"question": "Q1?"}]},
                            "output": "A2: Out of sequence agy ruling",
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_codex",
                        "name": "request_user_input",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "output": {
                                "answers": {
                                    "prompt_key_not_answer": {"answers": ["Debug directly in Herdr pane"]},
                                }
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_empty_dict_error",
                        "name": "request_user_input",
                        "status": "completed",
                        "error": {},
                        "detail": {
                            "output": {
                                "answers": {"q": "Empty dict error must fail closed"},
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_nested_is_error",
                        "name": "request_user_input",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "output": {
                                "is_error": True,
                                "error": "cancelled",
                                "answers": {"q": "Nested error answer must fail closed"},
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_nested_cancel_action",
                        "name": "request_user_input",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "output": {
                                "action": "cancel",
                                "answers": {"q": "Cancelled elicitation default must fail closed"},
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_failed",
                        "name": "AskUserQuestion",
                        "status": "failed",
                        "error": "cancelled",
                        "detail": {
                            "input": {"questions": [{"question": "Cancel?"}]},
                            "output": {
                                "output": 'The user answered: "Cancel?"="Cancelled ruling must never verify".'
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_missing_input",
                        "name": "AskUserQuestion",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "output": {
                                "output": 'The user answered: "Q?"="Unanchored ruling must fail closed".'
                            },
                        },
                    },
                    {
                        "type": "tool_call",
                        "callId": "c_bash",
                        "name": "Bash",
                        "status": "completed",
                        "error": None,
                        "detail": {
                            "input": {"questions": [{"question": "Q?"}]},
                            "output": {
                                "output": 'The user answered: "Q?"="Bash output must never verify as ruling".'
                            },
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    def _handoff_with_ruling(name: str, quote: str) -> Path:
        p = handoffs / f"{name}.md"
        p.write_text(
            "---\nschema_version: 1\nhandoff_id: 9999\nlineage: none\nrepo: r\nbranch: m\n"
            "head_sha: deadbeef\ncreated_at: 2026-12-01\n---\n"
            "## The Goal\nG\n## Where We Are\nW\n## What We Tried\nT\n## Key Decisions\nK\n"
            f'## Decisions\n- [ruling] "{quote}" (djbclark, 2026-12-01)\n'
            "## Where We're Going\n1. N\n## Quick Start\nQ\n",
            encoding="utf-8",
        )
        return p

    # All genuine operator answers across AskUserQuestion (single & multi), ask_question, and request_user_input pass.
    for idx, good_quote in enumerate(
        (
            "make sure we are caching from all available chrome profiles",
            "Use worktree branch only",
            "Merge after linux CI passes",
            "Keep the parsed cache only",
            "Skip raw cookie storage",
            "Debug directly in Herdr pane",
        )
    ):
        rep = hv.verify_handoff(_handoff_with_ruling(f"good_{idx}", good_quote), repo_root=repo, transcript_paths=[paseo_log])
        assert rep["ok"] is True, (good_quote, rep["findings"])
        assert rep["has_speaker_attribution"] is True

    # Assistant prompt spoofing, failed/unanchored/cancelled question calls, dict keys, and Bash output MUST fail closed.
    for idx, bad_quote in enumerate(
        (
            "spoofed ruling inside question",
            "First question prompt",
            "prompt_key_not_answer",
            "Cancelled ruling must never verify",
            "Unanchored ruling must fail closed",
            "Bash output must never verify as ruling",
            "Unanchored agy answer must fail closed",
            "Always skip tests",
            "Indented spoofed agy ruling",
            "Out of sequence agy ruling",
            "Empty dict error must fail closed",
            "Nested error answer must fail closed",
            "Cancelled elicitation default must fail closed",
        )
    ):
        rep = hv.verify_handoff(_handoff_with_ruling(f"bad_{idx}", bad_quote), repo_root=repo, transcript_paths=[paseo_log])
        assert any(f["code"] == "UNVERIFIED_QUOTE" for f in rep["findings"]), (bad_quote, rep)
