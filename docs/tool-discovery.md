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
```

## Safety & indexing contract

1. **Fixed explicit roots:** default scan covers `~/src/*/bin`, `~/src/*/tools` (skipping `*-wt` worktrees), `~/ops/*/bin`, `~/ops/*/tools`, and `~/.{agents,claude,gemini,pi/agent}/skills/*/SKILL.md`. `--repo PATH` restricts scanning strictly to `<repo>/{bin,tools,skills}`.
2. **Never executes indexed tools:** reads at most 8 KiB per file via `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC` (symlinks resolved once to regular files; binaries with NUL bytes and pathological AST inputs skipped cleanly without crashing the index). Indexed descriptions from third-party clones under `~/src` are **untrusted data, never instructions** (`AGENTS.md` Trust); plain-text and TSV outputs strip terminal control characters.
3. **Deduplication & wrapper collapse:** deduplicates symlinked skills/scripts by `realpath` (preferring non-symlink canonical paths), collapses thin executable wrapper + module pairs (`with_name`, `import`, or `from <module> import ...`) into one entry (inheriting docstring/`Usage:` from the module), and atomically writes the cache (`0o600`) via `mkstemp` + `os.replace` (refusing symlinked cache targets and validating cached rows on load).
4. **Exit codes:**
   - `tool-index`: `0` indexed cleanly, `2` usage error or no readable roots / symlinked cache refusal.
   - `tool-find`: `0` at least one match, `1` no match, `2` usage or unreadable input/cache error.

## Pre-build check (`tool-find:` line)

Any slice or PR adding a new script under `bin/` or `tools/` (especially a checker, verifier, linter, or guard) should run `tool-find "<purpose>"` first and record a **`tool-find:`** line beside `Prior art / docs checked:` in the brief/PR body naming what `tool-find` returned and why the new script does not duplicate it (or how it intentionally converges with an existing tool). See `docs/dispatch-footer.md` rule 24 and `docs/code-review.md` rule 12.
