# Paseo transcript capture (`bin/ade-transcript-capture`)

Deterministic capture of Paseo agent activity feeds. Local captures page backward
over Paseo's loopback WebSocket using `startCursor` and spool activity to disk before
publishing it in chronological order. Explicit remote and MCP-only captures use
`get_agent_activity`. The implementation lives in
[bin/ade_transcript_capture.py](../bin/ade_transcript_capture.py) and
[bin/ade_paseo_client.py](../bin/ade_paseo_client.py).

## Why

Archiving a Paseo agent removes it from default active listings even though the daemon
still serves its retained history. Capturing the feed
before (or after) archival gives downstream tools—including deterministic handoff
pointer/quote checkers—a stable, private local artifact without re-narrating transcripts.

## Store and privacy

- Default directory: `~/.local/state/djbclark-ade/transcript-captures/`
  (override with `ADE_TRANSCRIPT_CAPTURE_DIR` or `--store-dir`).
- Directory permissions: `0o700`, opened with `O_DIRECTORY | O_NOFOLLOW`; any group or
  world permission bits (`st_mode & 0o077`), wrong owner, or symlinked directory are
  rejected fail-closed. Explicit `--out` parent directories must likewise be caller-owned,
  non-symlink, and not group/world-writable (`st_mode & 0o022`). Intermediate ancestor
  directories rely on OS path resolution and assume trusted ancestors.
- Per-agent artifact: `<store>/<agent_id>.json` for local captures and
  `<store>/<server_id>__<agent_id>.json` when `--server-id` is explicit. Existing
  files are opened with `O_NONBLOCK | O_NOFOLLOW` and must be caller-owned regular files
  with zero group/other bits (`0o077`).
- Concurrent captures serialize read/compare/replace under a private per-target flock
  (`.<filename>.lock`, `0o600`), then publish atomically (`O_CREAT | O_EXCL` temp file +
  `fsync` + `os.replace`, `0o600`).
- Captures fitting the existing 16 MiB file limit keep the original JSON envelope
  with a `content` string. Larger captures use schema 2 with an ordered
  `content_chunks` array in the same atomic JSON file. Join the strings with no
  separator to recover the content. `list` and `show` verify the content hash using
  bounded reads for these larger files. `show --json` presents a `content` string
  in either case.
- Captures contain private conversation text: keep the store outside public git repos
  and never paste raw transcript content into public issues or PRs. On a TTY, `show`
  (unless `--raw` or `--json`) and plain-text `list` strip ANSI/C0/C1 control sequences.
- **No-downgrade guard:** unless `--force` is passed, an empty feed, lower `update_count`,
  capped (`--limit`) feed over an unlimited capture, or smaller `--limit` over a larger
  `--limit` never overwrites an existing richer capture (`status: "preserved_existing"`).

## CLI

```bash
# Capture one live or already-archived Paseo agent
~/src/djbclark-ade/bin/ade-transcript-capture capture <agent-id> [--server-id ID] [--limit N] [--max-bytes N] [--json]

# Batch-capture matching agents (paginated /ws; includes archived by default)
~/src/djbclark-ade/bin/ade-transcript-capture batch [--cwd /path] [--no-background] [--since-hours 168] [--max-bytes N] [--json]

# Inspect captured transcripts
~/src/djbclark-ade/bin/ade-transcript-capture list [--json]
~/src/djbclark-ade/bin/ade-transcript-capture show <agent-id> [--server-id ID] [--raw] [--json]
```

Set `ADE_TRANSCRIPT_CAPTURE_MAX_BYTES` or pass `--max-bytes N` on `capture` or
`batch` to impose a positive per-agent total. The flag takes precedence. Local
capture checks compact JSON timeline entries across pages. Both transports check
the resulting UTF-8 activity text against the same cap. Local streaming has no aggregate cap by default.
Each WebSocket message is limited to 2 MiB for capture, with smaller page requests
retried from the same cursor. An oversized single-entry response, stale or
nonadvancing cursor, or the 200-page safety limit aborts the capture without
replacing the existing transcript.

## Self-handoff integration

`bin/ade-self-session finish` invokes `capture_predecessor_transcript()` after confirming
predecessor idleness and **before** the final `check_retirement` / `listed` guards and
`paseo agent archive` (with a bounded 2 s lock timeout so contention never blocks
retirement), and idempotently on re-run if an already-archived record lacks a capture.
On an `AGENT_RUNNING` archive refusal, the prior capture is invalidated atomically in the
same record save as the refusal so both retries and process restarts refresh it. Outcomes
are saved under `transcript_capture` (`captured`, `unchanged`, `preserved_existing`,
`disabled`, or `error`) and never block retirement. Set
`ADE_DISABLE_PRE_ARCHIVE_CAPTURE=1` to opt out.
