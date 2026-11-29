# Deterministic handoff pointer and quote verifier (`bin/ade-handoff-verify`)

Zero-LLM verification for Tier 2 handoff documents (`HANDOFF_*.md`), implemented in
[bin/ade_handoff_verify.py](../bin/ade_handoff_verify.py).

## Why

LLM summarizers can emit placeholder pointers (`TBD`, `<path>`, dead line anchors),
false empty sections, or misquoted rulings. `ade-handoff-verify` checks navigability
and transcript fidelity deterministically before a handoff is committed or passed to
`bin/ade-self-session handoff`.

## Checks

1. **Frontmatter (strict by default; opt out via `--no-require-frontmatter`):**
   rejects missing, unterminated, or empty YAML frontmatter blocks, duplicate keys,
   unbalanced scalar quotes, placeholder values (`TBD`, `TODO`, `<...>`, `0000000`),
   and invalid `head_sha` syntax. A `transcript_capture:` field is validated as a local
   pointer only and is **never** trusted as the verification transcript corpus.
2. **Sections (opt out via `--no-require-sections`):** required Tier 2 `##` headings
   must carry non-placeholder content (CommonMark 0–3-space fence classifier starts at
   the body and excludes empty fence delimiters). When an explicit `--transcript` dump
   is substantial (`>= 5` updates or `>= 500` chars), a transcript-backed heuristic
   flags `FALSE_EMPTY_SECTION` if `## The Goal`, `## Where We Are`, or
   `## Evidence & Data` prose claims only `none`/`empty` (opt out via
   `--no-false-empty-check`).
3. **Pointers, wikilinks, and line ranges:** rejects placeholder targets (`TBD`,
   `<path>`, `...`, `path/to/...`); parses Markdown links (including balanced
   parentheses, `<...>` destinations with optional titles, and backslash escapes),
   case-insensitive local `file://` URIs (`""`/`localhost` authority only), optional
   `--strict-paths` backticked paths, and strict single-stem `[[HANDOFF_...]]`
   wikilinks (rejecting path separators/`..`). Precedence: `./` and `../` resolve
   document-relative first, bare relative paths resolve against `--repo-root` first
   then handoff dir. Opens use `O_NONBLOCK | O_NOFOLLOW` under bounded aggregate byte
   budgets; leaf symlinks and special nodes are rejected (intermediate ancestors assume
   trusted directories). Malformed `#L...` / `:...` ranges and oversized line numbers
   are reported as findings.
4. **Quotes and speaker attribution:**
   - **Operator `[ruling]` lines** (including multi-line wrapped Markdown list items):
     checked unconditionally; require an explicit `--transcript` dump with structured
     speaker fields (JSONL with `role=user|human|operator` or JSON with `turns`/`messages`
     arrays) and match per individual operator turn with word boundaries. Flattened
     display-only captures emit `UNVERIFIED_ATTRIBUTION` because assistant text can mimic
     `[User]` headers. Omitting `--transcript` fails with
     `UNVERIFIED_RULING_NO_TRANSCRIPT` unless `--allow-unverified-rulings` is passed.
   - **Quoted blockquotes (`> "..."` / `> Quote: ...`):** checked verbatim (whitespace-
     and curly-quote-normalized, with word boundaries) against the mixed-speaker corpus
     when `--transcript` is supplied.

## CLI

```bash
~/src/djbclark-ade/bin/ade-handoff-verify HANDOFF_file.md \
  --repo-root /path/to/repo \
  --transcript /path/to/structured-transcript.jsonl \
  --json
```

Flags: `--repo-root`, `--handoff-dir`, `--transcript` (repeatable),
`--no-require-frontmatter`, `--no-require-sections`, `--no-false-empty-check`,
`--allow-unverified-rulings`, `--strict-paths`, `--json`.

Exit codes: `0` pass, `1` deterministic verification findings, `2` input/usage error.
