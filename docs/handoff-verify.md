# Deterministic handoff pointer and quote verifier (`bin/ade-handoff-verify`)

Zero-LLM verification for Tier 2 handoff documents (`HANDOFF_*.md`), implemented in
[bin/ade_handoff_verify.py](../bin/ade_handoff_verify.py).

## Why

LLM summarizers can emit placeholder pointers (`TBD`, `<path>`, dead line anchors),
false empty sections, or misquoted rulings. `ade-handoff-verify` checks navigability
and transcript fidelity deterministically before a handoff is committed or passed to
`bin/ade-self-session handoff`.

## Checks

1. **Frontmatter:** required keys present, non-empty, no placeholder values (`TBD`,
   `TODO`, `<...>`, `0000000`), and valid `head_sha` hex format.
2. **Sections:** required Tier 2 `##` headings present and non-placeholder; flags
   `FALSE_EMPTY_SECTION` when substantive sections claim `none`/`empty` despite a
   substantial transcript dump (`>= 5` updates or `>= 500` chars).
3. **Pointers & line ranges:** rejects placeholder targets (`TBD`, `<path>`, `...`,
   `path/to/...`); resolves local Markdown links, `file://` URLs, `[[HANDOFF_...]]`
   wikilinks, and (with `--strict-paths`) backticked file paths; validates `#Lstart-Lend`
   and `:start-end` line bounds against the actual target file.
4. **Transcript quotes:** when `--transcript PATH` (repeatable; accepts
   `ade-transcript-capture` JSON, JSONL, or plain text) or frontmatter
   `transcript_capture:` is provided, verifies every `- [ruling] "..."` quote and
   quoted blockquote (`> "..."` or `> Quote: ...`) appears verbatim (whitespace- and
   curly-quote-normalized) in the transcript corpus.

## CLI

```bash
~/src/djbclark-ade/bin/ade-handoff-verify HANDOFF_file.md \
  --repo-root /path/to/repo \
  --transcript ~/.local/state/djbclark-ade/transcript-captures/<agent-id>.json \
  --json
```

Exit codes: `0` pass, `1` deterministic verification findings, `2` input/usage error.
