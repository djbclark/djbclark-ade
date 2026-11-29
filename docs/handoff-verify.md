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
   - **Operator `[ruling]` lines** (including multi-line wrapped Markdown list items,
     while still running pointer checks on every continuation line): checked
     unconditionally; require an explicit `--transcript` dump with structured speaker
     fields and match per individual operator turn with word boundaries. Supported
     structured inputs:
     - Native `paseo logs <agent-id> --json` (`{agentId, items: [{type: "user_message"|"assistant_message", text}]}`; only `user_message` establishes operator attribution, never `assistant_message` or `tool_call`).
     - Structured JSONL (`.jsonl` with `role=user|human|operator` and message body field).
     - Structured JSON with `turns`/`messages` arrays.
     Flattened display-only captures emit `UNVERIFIED_ATTRIBUTION` because assistant
     text can mimic `[User]` headers. Omitting `--transcript` fails with
     `UNVERIFIED_RULING_NO_TRANSCRIPT` unless `--allow-unverified-rulings` is passed.
     **Caller trust requirement:** callers must select `<agent-id>` and export the
     transcript independently of the handoff being checked, and keep exported JSON files
     private outside public repositories.
   - **Quoted blockquotes (`> "..."` / `> Quote: ...`):** checked verbatim (whitespace-
     and curly-quote-normalized, with word boundaries) against the mixed-speaker corpus
     when `--transcript` is supplied.

## CLI

```bash
# Export genuine structured turns into a unique private 0700 temp dir (0600 file),
# fail immediately if mktemp fails, verify only on export success, and clean up on exit:
(
  umask 077 &&
    d=$(mktemp -d "${TMPDIR:-/tmp}/ade-handoff-log.XXXXXX") &&
    trap 'rm -rf "$d"' EXIT &&
    paseo logs <agent-id> --json > "$d/log.json" &&
    ~/src/djbclark-ade/bin/ade-handoff-verify HANDOFF_file.md \
      --repo-root /path/to/repo \
      --transcript "$d/log.json" \
      --json
)
```

Flags: `--repo-root`, `--handoff-dir`, `--transcript` (repeatable),
`--no-require-frontmatter`, `--no-require-sections`, `--no-false-empty-check`,
`--allow-unverified-rulings`, `--strict-paths`, `--json`.

Exit codes: `0` pass, `1` deterministic verification findings, `2` input/usage error.
