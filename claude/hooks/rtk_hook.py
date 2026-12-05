#!/usr/bin/env python3
"""PreToolUse Bash wrapper around `rtk hook claude`; failures never block a command.

rtk rewrites commands (`git status` -> `rtk git status`) through `updatedInput`.
Inside a worktree-isolated sub-agent (Agent tool `isolation: "worktree"`, cwd under
`.claude/worktrees/`), Claude Code's isolation guard cannot verify the rewritten
command and refuses it, so plain `git`, `gitleaks git` and `rg` with globs all
failed there (2026-10-12, plektra broker-fix agent). There the command runs as
written; everywhere else rtk rewrites it as before.
"""
import json
import os
import subprocess
import sys

sys.dont_write_bytecode = True

WORKTREE_MARK = "/.claude/worktrees/"


def _with_gsed(event: dict, raw: str) -> str:
    """`raw` with a bare `sed` already changed to `gsed` when bash_habits_gate.py would rewrite it. Both hooks return
    `updatedInput` for the same call and Claude Code keeps only one (the last to finish), so this one must carry the
    `gsed` fix too, or an rtk rewrite of the same command would put BSD `sed` back (adversary, PR 1291 round 1).
    Any problem leaves `raw` as it was."""
    try:
        command = (event.get("tool_input") or {}).get("command")
        if os.environ.get("BASH_HABITS_GATE_OFF") or event.get("tool_name") != "Bash" \
                or not isinstance(command, str) or "sed" not in command:
            return raw
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "bash_habits_gate", os.path.join(os.path.dirname(os.path.realpath(__file__)), "bash_habits_gate.py"))
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        fixed, safe = gate.plan_sed_fix(command)
        if not fixed or not safe or not gate.shutil.which("gsed"):
            return raw
        event["tool_input"] = dict(event["tool_input"], command=fixed)
        return json.dumps(event)
    except Exception:  # noqa: BLE001 - a hook helper that fails leaves the command as it was
        return raw


def main() -> int:
    raw = sys.stdin.read()
    try:
        event = json.loads(raw)
    except ValueError:
        return 0
    cwd = str(event.get("cwd") or "")
    if WORKTREE_MARK in cwd + "/":
        return 0
    raw = _with_gsed(event, raw)
    try:
        done = subprocess.run(["rtk", "hook", "claude"], input=raw, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return 0
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
