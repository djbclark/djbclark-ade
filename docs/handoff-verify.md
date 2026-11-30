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

## Wake-log and activity-dump index mode (2026-11-29)

`ade-handoff-verify` (also linked onto `~/.local/bin/ade-handoff-verify` by `bin/ade-update`)
also verifies append-only continuation/wake logs and Paseo activity-dump indexes deterministically
via `--wake` and `--index` (mutually exclusive with positional Tier 2 `HANDOFF` mode):

```bash
ade-handoff-verify \
  --wake docs/wake-log.md \
  --index docs/dump-index.md \
  --dump /path/to/activity-dump.txt \
  --kinds SEAT-UP,DECIDED \
  --json
```

Checks (all read-only, using the same `O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC` bounded file I/O and
CommonMark fence classifier as Tier 2 mode):

1. **Declared per-file grammar (`--wake`):** reads a single standalone
   `<!-- wakecheck:grammar REGEX -->` marker line outside fenced code blocks (`0–3` leading spaces,
   `1..512` chars; inline prose mentions and 4-space indented code blocks are ignored; trusted
   repo-authored config, never untrusted external input). Missing marker warns
   (`WAKE_GRAMMAR_MISSING`) and falls back to the default timestamp/kind/id grammar; duplicate,
   uncompilable, or overflowing markers fail (`WAKE_GRAMMAR_DUPLICATE`, `WAKE_GRAMMAR_INVALID`);
   zero matched entries fail (`WAKE_NO_ENTRIES`). **Precision rule:** only a line beginning with a
   full ISO timestamp (`YYYY-MM-DDTHH:MM:SS[Z]`) rejected by the declared grammar emits
   `WAKE_AMBIGUOUS_LINE` — wrapped continuations starting with a bare date never warn, so a clean
   run has zero warnings.
2. **Allowed KIND tokens (`--kinds A,B`, applies to `--wake`):** rejects entries whose second
   whitespace-delimited token (trailing `:` stripped) is outside the allowlist (`WAKE_UNKNOWN_KIND`).
3. **Activity pointers (`--index` + `--dump`):** checks every case-insensitive `activity <n>/<m>`
   or `activity N/M` pointer outside fences (ignoring ordinary prose like `activity 3 times`),
   rejecting literal `N/M` placeholders (`INDEX_PLACEHOLDER_POINTER`), out-of-range `n < 1` or
   `n > m` (`INDEX_POINTER_OUT_OF_RANGE`), and denominators disagreeing with the supplied dumps'
   top-level JSON `updateCount`/`update_count` or header `updateCount` (`INDEX_POINTER_COUNT_MISMATCH`).
   When `--dump` is supplied and pointers are checked but no dump provides a readable count, emits
   `INDEX_POINTER_COUNT_UNVERIFIED` (warning, never silent); with mixed dumps where only some yield
   a count, pointers are checked against the extracted counts.
4. **Attributed quotes only (`--index` + `--dump`, `--min-quote N`, default `12`):** verifies
   complete single-line double-quoted strings (bounded only by the file size cap, no arbitrary
   400-char ceiling) on lines carrying an `activity <n>/<m>` pointer or a Markdown `key: "value"`
   field (value opening with `"` immediately after `key: `, including list `- key: "..."`,
   blockquote `> Quote: "..."`, and mixed-case keys) against each dump individually (whitespace,
   newline, smart-quote, JSON-escape, and case normalized; presence is checked anywhere within a
   single dump, never matching across different dump files). Ordinary prose lines (such as
   `Note: the phrase "..." is prose`) are not checked.
5. **Dump digests (`--index` + `--dump`):** verifies any 64-hex SHA-256 on a non-fenced line
   mentioning `dump` against the exact raw-byte SHA-256 of each supplied `--dump` file
   (`INDEX_DIGEST_MISMATCH`). Note: `--dump` is only used when `--index` is supplied.

Exit codes match Tier 2 mode: `0` pass (warnings do not fail), `1` one or more errors, `2` invalid
CLI flags, mixed modes, symlink/special-file refusal, or over-budget/unreadable input.
