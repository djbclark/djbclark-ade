---
name: operator-script
description: >-
  Standard pattern for deterministic, operator-runnable Python scripts that handle
  human-in-the-loop flows (OAuth consent, credential imports, daemon/app cutovers,
  interactive setup) without an AI turn babysitting secrets. Use when asked to
  write a script the operator runs themselves that talks back to the owning agent.
---

# operator-script — deterministic Python scripts for operator-in-the-loop work

Canonical copy: `~/src/djbclark-ade/skills/operator-script/` (linked into every TUI via
`bin/skill-everywhere`). Starter template:
`skills/operator-script/templates/operator_script.py`.

## When to use

Reach for this pattern whenever an operator-in-the-loop procedure would otherwise take
multiple chat turns of pasting URLs, copying secrets, or checking intermediate state —
for example OAuth/PKCE consent flows, vault credential imports, cutover/upgrade scripts,
or one-time interactive device setups.

Instead of driving each step with an AI turn (risking secret leakage into transcripts or
wasted back-and-forth), write **one deterministic, idempotent Python script** that the
operator runs once. The script verifies prerequisites, performs the work safely inside
the secret boundary, measures the real outcome, and notifies the owning agent directly.

## Six non-negotiable invariants

1. **Deterministic and idempotent.** Follow a fixed pipeline:
   `preflight -> numbered steps -> measure/verify -> notify -> one-line verdict`.
   Re-running after a partial failure or fix must be safe. Support `--dry-run` so the
   operator (and tests) can preview every side effect before touching state.
2. **Preflight with named failures and exact fix lines.** Before mutating anything or
   opening a browser, check runtime prerequisites (Python version, required binaries,
   vault declarations, expected identifier shape via length + `sha8` fingerprint). On
   failure, exit `3` with the exact mismatch and the exact command that fixes it — never
   a vague "it didn't work".
   - **Match a declaration, never a phrase.** A friendly error message is prose and will
     change (for example `"is not resolved"` vs `"is not defined in profile"`); a
     declaration list is data. Any preflight that asserts on error text or uses a
     substring check (`MY_NAME` satisfied by `MY_NAME_SUFFIX`) is a latent silent pass.
     Verify every write target against `sudo-secretspec export-declarations` using exact
     set membership (`ss_assert_declared`) **before** spending any one-shot human
     interaction (such as an OAuth authorization code).
3. **Secrets move `vault -> memory -> vault` only.**
   - Read secrets only via `sudo-secretspec get NAME --reason "..."` (`stdin=DEVNULL`,
     `stdout=PIPE` as raw bytes, `stderr=DEVNULL` — never echo, log, or attach raw
     broker exceptions as `__cause__`/`__context__`). Strip at most one trailing
     broker framing newline so payload characters are preserved.
   - Write secrets only via `sudo-secretspec set NAME --reason "..."` on **stdin**
     (never on argv, never in a temp file, never in a log, never pasted into chat).
     Because `sudo-secretspec`'s piped `set` trims leading/trailing whitespace, reject
     values with leading/trailing whitespace or embedded NULs rather than silently
     storing an altered credential.
   - Treat `--reason`, binary paths/`PATH`, and notification messages as trusted
     non-secret inputs; never interpolate secrets into them, state files, or tracebacks.
4. **Honest, deterministic exit codes.** Map every failure class consistently:
   - `0` — succeeded and post-flight measurement passed
   - `2` — CLI usage or invalid input file/argument
   - `3` — preflight failed (missing tool, mismatched vault item, bad state, or an
     undeclared write target caught before spending a human interaction)
   - `4` — operator cancelled, denied consent, or timed out waiting for interaction
   - `5` — external operation or protocol exchange failed
   - `6` — storing credential or persisting state failed
   - `7` — post-flight verification/measurement failed
5. **Measure, don't assume.** Never treat an exit code `0` or HTTP `200` as proof of
   durability or correctness. Inspect and print the real runtime properties returned by
   the system — for example:
   - OAuth token responses: read `refresh_token_expires_in` and warn loudly if a
     Testing-mode app issued a ~7-day expiring token instead of a durable credential.
   - File writes: verify actual mode (`0o600`) and parsed content after atomic
     `tempfile.mkstemp` -> `fchmod(0o600)` -> `fsync` -> `os.replace`.
   - Service/cutover scripts: run an independent live readback probe after the action.
6. **Direct, boring agent notification.** When finished (or on a terminal failure worth
   reporting), notify the owning agent directly with `paseo send --json --no-wait`
   carrying **state, lengths, and `sha8` fingerprints only** — never raw secrets or
   untrusted response bodies. Validate the target agent ID as a canonical UUID (never
   starting with `-`); resolve the repo lead via `bin/ade-lead-of <repo>` when not
   pinned by `--notify-agent`.

## Conventions

- **Stdlib-first Python 3.9+:** prefer zero third-party dependencies so the script runs
  anywhere with `/usr/bin/env python3` (use `uv run --with ...` only when a native
  crypto/parser library such as `bcrypt` is strictly required).
- **Browser opens:** use `~/src/djbclark-ade/bin/open-clean <url>` or `open <url>`
  (never hardcode a browser name like Orion or Chrome).
- **Atomic file writes:** stage in the destination directory with `tempfile.mkstemp`,
  `os.fchmod(fd, 0o600)`, `flush()`, `os.fsync(fd)`, and `os.replace(tmp, target)`.
- **Installation:** install operator-runnable scripts atomically (temp alongside +
  `mv -f` on the realpath) into `~/.local/bin/<name>` when meant for direct shell use.
- **Testing:** every operator script should have offline unit tests using synthetic
  fake `sudo-secretspec` and `paseo` binaries in `tmp_path` to prove argv/stdin secret
  isolation, preflight failure codes, `--dry-run`, and non-secret notification payloads.

## Starting from the template

Copy `skills/operator-script/templates/operator_script.py` into your target repository's
tools directory, fill in `SCRIPT_NAME`, `preflight_checks()`, `execute()`, and
`measure()`, and add focused offline tests.

Reference consumer: `techno-euphora`'s `dann-consent.py` (Gmail OAuth PKCE consent flow
with vault client-ID `sha8` preflight, stdin-only refresh-token storage,
`refresh_token_expires_in` warning, and direct non-secret `paseo send` to the repo lead).
