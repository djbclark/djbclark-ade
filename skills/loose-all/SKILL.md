---
name: loose-all
description: >-
  Run /loose directly across eligible idle agents, including dispatched workers.
  Staggers sends, enables Codex Plan mode for lead and interactive /steps, and audits coverage.
---

# loose-all — fleet-wide `/loose` across idle agents

Contact eligible idle agents directly (operator ruling, 2026-12-08). This
includes lead and interactive tabs and real dispatched workers. Use
`--non-worker` when the operator asks for a non-worker-only sweep.

## Procedure

1. **Check quota and preview targets.**
   Run `aiuse --available --json` so you do not fire into exhausted pools, then
   preview the direct idle target list:
   ```bash
   ~/src/djbclark-ade/bin/ade-tell-all-local idle --codex-plan-mode --dry-run --json \
     --message "Per operator request: run /loose (follow ~/src/djbclark-ade/skills/loose/SKILL.md) for this session."
   ```
   Review `plan` and `skipped`. Skip internal, Herald, baton-writer, retired,
   archived, closed, busy, and permission-blocked sessions.

2. **Direct idle sweep (with Codex Plan mode).**
   Launch once in the background (`run_in_background: true`,
   `NotificationTimeoutSeconds: 660`):
   ```bash
   ~/src/djbclark-ade/bin/ade-tell-all-local idle --codex-plan-mode --json \
     --message "Per operator request: run /loose (follow ~/src/djbclark-ade/skills/loose/SKILL.md) for this session."
   ```
   - `--codex-plan-mode` sets Paseo feature `plan_mode=true` on eligible
     non-worker `codex`/`openai` targets after a fresh `idle`/permission/guard
     check passes (and re-checks eligibility after the feature RPC) immediately
     before sending, enabling native `request_user_input` picklists during
     `/steps` (`skills/steps/SKILL.md` rule 3). Note that `plan_mode=true`
     persists on those Codex sessions until switched back; after the run,
     inspect each delivery's `plan_mode` field in `latest.json` and retry or
     report any target showing `plan_mode: "failed: …"` so it does not stall on
     `/steps` in Default mode. Idle worker deliveries report
     `preserved-worker-mode` and keep their existing mode so a finishing worker
     can request archive in the normal turn.
   - Staggers sends (`--delay 3` default) and verifies ACKs strictly from
     each target's final-response timeline (no return `paseo send` callbacks,
     preventing inbound queue pile-up; still detects ACKs on sessions that
     self-archive via `/loose` `finish_archive`).
   - Always include `follow ~/src/djbclark-ade/skills/loose/SKILL.md` in
     `--message` because peer `<agent-message>` envelopes do not auto-expand
     `/loose` on every provider.

3. **Post-sweep coverage audit.**
   After the direct pass, audit eligible sessions across:
   - Local Paseo (`paseo ls -g --json` + recent timeline check via
     `PaseoClient.iter_agent_timeline_pages`),
   - Connected remote Paseo hosts (`paseo host ls --json`, read-only; never
     wake `closed` tabs),
   - `herdr pane list` (read-only; never type into `herdr` panes,
     [skills/agent-surfaces/SKILL.md](../agent-surfaces/SKILL.md)).

   For any eligible `idle` Paseo agent still missed (e.g.,
   became idle during the sweep), use the same mode and eligibility checks,
   then send `/loose` with a timeline-only ACK. For a `herdr` terminal agent without a Paseo bridge, use
   the documented `skills/agent-surfaces/SKILL.md` fallback routes
   (`SendMessage` or a receiver-named reply file — do not require a Paseo
   timeline ACK), and explicitly report any unreachable agent.

4. **Archive finished/unneeded workers and empty non-LEAD workspaces.**
   Check for finished/unneeded workers and any resulting empty non-LEAD
   workspaces and archive them strictly under
   [skills/tidy/SKILL.md](../tidy/SKILL.md) §G safety preconditions (verify
   completed/handled work, zero running agents, zero pending cards, zero open
   terminals, zero active worktree claims in `ade_claims.py`, and for
   `isolation=worktree` verify merged/clean branch with no local-only edits;
   never archive LEAD windows, running/paid work, or standing watchers).

   A standalone worker can request agent-only cleanup under `loose` Rule 4.
   If its owning lead still needs it, use `bin/ade-revive <WORKER_UUID> --message TEXT`
   or a direct queued `paseo send` to resume the existing session. Recheck its
   workspace and claim before re-tasking. Report full Paseo designations for archived
   items and any remaining pending, skipped, or errored sessions.
