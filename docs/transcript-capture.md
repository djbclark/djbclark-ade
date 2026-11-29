# Paseo transcript capture (`bin/ade-transcript-capture`)

Deterministic local capture of Paseo agent activity feeds via Paseo's loopback MCP
`get_agent_activity` tool (implemented in [bin/ade_transcript_capture.py](../bin/ade_transcript_capture.py)
and [bin/ade_paseo_client.py](../bin/ade_paseo_client.py)).

## Why

Archiving a Paseo agent removes it from default active listings even though the daemon
still serves its full curated activity feed via `get_agent_activity`. Capturing the feed
before (or after) archival gives downstream tools—including deterministic handoff
pointer/quote checkers—a stable, private local artifact without re-narrating transcripts.

## Store and privacy

- Default directory: `~/.local/state/djbclark-ade/transcript-captures/`
  (override with `ADE_TRANSCRIPT_CAPTURE_DIR` or `--store-dir`).
- Directory permissions: `0o700`, opened with `O_DIRECTORY | O_NOFOLLOW`; group- or
  world-writable stores (`st_mode & 0o022`) and symlinks are rejected fail-closed.
- Per-agent artifact: `<store>/<agent_id>.json`, written atomically (`O_CREAT | O_EXCL`
  temp file + `fsync` + `os.replace`) with mode `0o600`.
- Captures contain private conversation text: keep the store outside public git repos
  and never paste raw transcript content into public issues or PRs.
- **No-downgrade guard:** unless `--force` is passed, a newer capture with `0` bytes or
  fewer `update_count` entries never overwrites an existing richer capture
  (`status: "preserved_existing"`).

## CLI

```bash
# Capture one live or already-archived Paseo agent
~/src/djbclark-ade/bin/ade-transcript-capture capture <agent-id> [--server-id ID] [--limit N] [--json]

# Batch-capture matching agents (includes archived by default)
~/src/djbclark-ade/bin/ade-transcript-capture batch [--cwd /path] [--since-hours 168] [--json]

# Inspect captured transcripts
~/src/djbclark-ade/bin/ade-transcript-capture list [--json]
~/src/djbclark-ade/bin/ade-transcript-capture show <agent-id> [--json]
```

## Self-handoff integration

`bin/ade-self-session finish` invokes `capture_predecessor_transcript()` immediately
before archiving the predecessor (and idempotently on re-run if an already-archived
record lacks a capture). Outcomes are saved in the handoff record under
`transcript_capture` (`captured`, `unchanged`, `preserved_existing`, `disabled`, or
`error`) and never block retirement. Set `ADE_DISABLE_PRE_ARCHIVE_CAPTURE=1` to opt out.
