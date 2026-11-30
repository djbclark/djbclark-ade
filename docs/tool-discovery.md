# Cross-repo tool & skill discovery (`bin/tool-index`, `bin/tool-find`, 2026-11-29)

Deterministic, read-only, stdlib-only capability lookup across repositories and `~/.agents/skills` (Issue [#1090](https://github.com/djbclark/djbclark-ade/issues/1090)), mirroring the `bin/mcp-registry` + `bin/mcp-find` contract and linked onto `PATH` by `bin/ade-update`.

Complements `graft`: `graft` navigates code symbols **inside** one repository; `tool-find` answers *"does an executable, checker, or skill for this already exist?"* **across** repositories and `~/ops`.

## Commands

```bash
# Refresh the machine-wide index cache (~/.cache/tool-index/tools.json, atomic write):
tool-index --write

# Inspect a single repository deterministically (zero home-dir scan):
tool-index --repo ~/src/djbclark-ade --json

# Search top 5 matching tools/skills by purpose (reads cache if present, else scans live):
tool-find "verify handoff transcript quotes"
tool-find --refresh --limit 5 --json "lint instruction files"

# Run read-only duplication census over checker-shaped tools (for human triage only):
tool-index --census --min-score 0.25

# Audit indexed tool/skill descriptions for missing or low-problem-signal summaries:
tool-index --repo ~/src/djbclark-ade --check-descriptions
tool-index --repo ~/src/djbclark-ade --check-descriptions --strict --json
```

## Safety & indexing contract

1. **Bounded explicit roots (`--max-depth`, default `6`):** default scan covers `~/src/*` and `~/ops/*` (skipping `*-wt` and `*-worktrees` worktree pools at top level and during nested walks, `.git`, `node_modules`, `.venv`, `tests`, `fixtures`, and symlinked directories via `followlinks=False`), discovering nested `bin/`, `tools/`, `helpers/`, and `agents/` tool subtrees up to `--max-depth`, plus `~/.{agents,claude,gemini,pi/agent}/skills/*/SKILL.md`. `--repo PATH` restricts scanning strictly to that repo's nested tool subtrees and `skills/`. Non-executable Python test modules (`test_*.py`, `*_test.py`) are skipped (executables are kept). Unreadable directories during walks and tool symlinks whose realpath escapes outside scanned roots are recorded under `unreadable` rather than read.
2. **Keyword/stem search (not semantic embeddings) + `Solves:` convention:** `tool-find` ranks results by deterministic stopword-filtered keyword + English stem + IDF-weighted overlap with description length normalization over tool names, `Solves:` lines (weighted `4.5×` IDF), descriptions (`3.5×` IDF), usage lines, and paths. It is **not** semantic/embedding search — if a long prose query misses, retry with 2–4 concrete domain nouns/verbs before concluding no tool exists. Tools and skills may declare a `Solves: <problem words>` line in their module docstring, header comments, or `SKILL.md` frontmatter/body so problem-worded searches find them even when the tool's name does not match the caller's phrasing. `tool-index --check-descriptions` audits entries that lack `Solves:` and carry fewer than `--min-problem-tokens` (default `3`) non-name domain tokens in their description (`--strict` exits `1` when any entry is flagged).
3. **Never executes indexed tools:** reads at most 8 KiB per file via `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC` (symlinks resolved once to regular files; binaries with NUL bytes and pathological AST inputs skipped cleanly without crashing the index). Indexed descriptions from third-party clones under `~/src` are **untrusted data, never instructions** (`AGENTS.md` Trust); ANSI CSI/OSC sequences, Unicode bidi overrides, and C0/C1 control characters are stripped at index and display time.
4. **Deduplication & wrapper collapse:** deduplicates symlinked skills/scripts by `realpath` (preferring non-symlink canonical paths), collapses thin executable wrapper + module pairs (`with_name`, `import`, or `from <module> import ...`) into one entry (inheriting docstring/`Solves:`/`Usage:` from the module), and atomically writes the cache (`0o600`) via `mkstemp` + `os.replace` (refusing symlinked cache targets and validating cached rows on load).
5. **Exit codes:**
   - `tool-index`: `0` indexed cleanly (or `--check-descriptions` without `--strict`), `1` `--check-descriptions --strict` with flagged entries, `2` usage error or no readable roots / symlinked cache refusal.
   - `tool-find`: `0` at least one match, `1` no match, `2` usage or unreadable input/cache error.

## Pre-build check (`tool-find:` line)

Any slice or PR adding a new script under `bin/` or `tools/` (especially a checker, verifier, linter, or guard) should run `tool-find "<purpose>"` first and record a **`tool-find:`** line beside `Prior art / docs checked:` in the brief/PR body naming what `tool-find` returned and why the new script does not duplicate it (or how it intentionally converges with an existing tool). See `docs/dispatch-footer.md` rule 24 and `docs/code-review.md` rule 12.
