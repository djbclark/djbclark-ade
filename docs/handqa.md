# `handqa` — Guided HITL Android Device Control

`handqa` ([github.com/frdminc/handqa](https://github.com/frdminc/handqa), local checkout `~/src/handqa`) is the ADE's real-Android-device and guided human-in-the-loop (HITL) QA harness.

## When to use it

- Any task that drives, inspects, taps, records, or runs guided typing/gesture trials on a real Android phone (for example, Titan/Elite developer phones or Dann's dedicated Android device) goes through `handqa`.
- For repo-local `qa/` layout and interactive tab/window rules when prompting a human during a device run, see [docs/qa-harness.md](qa-harness.md).

## Registration and single source of truth

1. **MCP server:** `handqa` exposes a six-tool stdio MCP server named `handqa-mcp`, launched from the `handqa` repository root via `just qa-mcp`. Register `handqa-mcp` (transport `stdio`, command `just qa-mcp`, cwd `~/src/handqa`) in any MCP client that needs Android device access.
2. **Rules live in `handqa` README §8 — do not copy them here:** the six-tool contract and eleven agent rules live exclusively in `~/src/handqa/README.md` §8 (full specification in `~/src/handqa/docs/firerpa-hitl.md`). Do not duplicate those rules into ADE docs or skills where they would drift.
3. **Cross-TUI skill distribution:** `handqa` ships its own lightweight router skill at `~/src/handqa/skills/handqa/SKILL.md` pointing at README §8. [`bin/skill-everywhere`](../bin/skill-everywhere) includes `~/src/handqa/skills` as an optional repo-local root (`SKILL_EVERYWHERE_HANDQA` override; see [docs/skill-everywhere.md](skill-everywhere.md)) so every local TUI gets a direct symlink to the `handqa` checkout (and Grok Bot receives a rendered managed copy) with no separate hand-maintained copy.

## ADB target disambiguation (non-`handqa` scripts, Issue #1152)

A project script, `Justfile` recipe or workflow that wraps `adb` names its device (`adb -s <serial>` or
`ANDROID_SERIAL`) and never relies on bare `adb`: several devices, or an offline Tailscale ADB endpoint, break it.
Resolve it with `ade-repo-preflight --adb-target [--serial S] [--repo-dir PATH]`, which refuses rather than guesses;
`ade-repo-preflight --repo-dir PATH` reports bare device commands (`adb-target`). Order, `.adb-serial` and limits:
[repo-preflight.md](repo-preflight.md#adb-target-resolution). This adds no `handqa` rules: those stay in its README §8.
