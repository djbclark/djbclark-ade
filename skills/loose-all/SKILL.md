---
name: loose-all
description: >-
  Run /loose across every idle non-worker/interactive agent on the fleet:
  switches OpenAI/Codex targets into Plan mode (plan_mode=true so /steps
  picklists work), runs direct staggered ade-tell-all-local idle, also tells
  all leads to send /loose to their own non-worker/interactive agents, and
  audits coverage afterward to confirm zero idle non-worker/interactive agents
  were missed. Use for /loose-all, "run /loose in all idle non-worker agents",
  or fleet-wide /loose sweeps.
---

# loose-all — fleet-wide `/loose` across all idle non-worker/interactive agents

Runs `/loose` ([skills/loose/SKILL.md](../loose/SKILL.md)) across every idle
non-worker/interactive session without interrupting busy work, without piling
up return `paseo send` callbacks, and with OpenAI/Codex agents switched into
Plan mode beforehand so native `/steps` picklists (`request_user_input`) work.

## Procedure

1. **Check quota and preview targets.**
   Run `aiuse --available --json` so you do not fire into exhausted pools, then
   preview the direct idle non-worker target list:
   ```bash
   ~/src/djbclark-ade/bin/ade-tell-all-local idle --codex-plan-mode --dry-run --json \
     --message "Per operator request: run /loose (follow ~/src/djbclark-ade/skills/loose/SKILL.md) for this session."
   ```
   Review `plan` and `skipped`. Worker/internal/retired sessions are excluded
   from structured metadata only (`background`, `internal`,
   `ade.box=WORKER|WORKERS`, `ade.placement=worker|workers`, `ade.internal`,
   `baton-writer`, `herald.role`, `ade.retired`, and unlabeled `slice`/parent
   workers), while `ade.box=LEAD` sub-leads and `ade.interactive=1` child tabs
   stay included.

2. **Pass 1 — Direct idle non-worker sweep (with Codex Plan mode).**
   Launch once in the background (`run_in_background: true`,
   `NotificationTimeoutSeconds: 660`):
   ```bash
   ~/src/djbclark-ade/bin/ade-tell-all-local idle --codex-plan-mode --json \
     --message "Per operator request: run /loose (follow ~/src/djbclark-ade/skills/loose/SKILL.md) for this session."
   ```
   - `--codex-plan-mode` sets Paseo feature `plan_mode=true` on every eligible
     `codex`/`openai` target right after its fresh `idle`/permission/guard
     check passes (and re-checks eligibility after the feature RPC) immediately
     before sending, enabling native `request_user_input` picklists during
     `/steps` (`skills/steps/SKILL.md` rule 3). Note that `plan_mode=true`
     persists on those Codex sessions until switched back; after the run,
     inspect each delivery's `plan_mode` field in `latest.json` and retry or
     report any target showing `plan_mode: "failed: …"` so it does not stall on
     `/steps` in Default mode.
   - Staggers sends (`--delay 1.5` default) and verifies ACKs strictly from
     each target's final-response timeline (no return `paseo send` callbacks,
     preventing inbound queue pile-up; still detects ACKs on sessions that
     self-archive via `/loose` `finish_archive`).
   - Always include `follow ~/src/djbclark-ade/skills/loose/SKILL.md` in
     `--message` because peer `<agent-message>` envelopes do not auto-expand
     `/loose` on every provider.

3. **Pass 2 — Tell all leads to `/loose` their own non-worker/interactive agents.**
   Preview targets first (`ade-tell-all-local plan --non-worker --message ... --json`),
   then run lead-routed `ade-tell-all-local run --non-worker` in the background
   (`--non-worker` ensures any orphaned idle `WORKER` with no live lead is
   excluded from recipient selection; omit `--codex-plan-mode` on the Pass 2
   lead broadcast itself so Codex leads stay in execution mode while
   dispatching, and instead instruct leads to switch their OpenAI/Codex child
   targets to `plan_mode=true` before sending `/loose`):
   ```bash
   ~/src/djbclark-ade/bin/ade-tell-all-local run --non-worker --json \
     --message "Per operator request: send /loose (follow ~/src/djbclark-ade/skills/loose/SKILL.md) to all of your idle non-worker/interactive agents that have not just completed /loose (switch any OpenAI/Codex target into Plan mode via feature plan_mode=true first; include ade.box=LEAD sub-leads, ade.interactive=1 child tabs, and remote-host or herdr interactive sessions you own; skip busy agents and WORKER/herald workers). Scope strictly to your own owned agents (do not run an unscoped global ade-tell-all-local idle), stagger sends, and use timeline-only ACKs."
   ```

4. **Pass 3 — Post-sweep coverage audit.**
   After both passes finish, audit every live non-worker/interactive session
   across:
   - Local Paseo (`paseo ls -g --json` + recent timeline check via
     `PaseoClient.iter_agent_timeline_pages`),
   - Connected remote Paseo hosts (`paseo host ls --json`, read-only; never
     wake `closed` tabs),
   - `herdr pane list` (read-only; never type into `herdr` panes,
     [skills/agent-surfaces/SKILL.md](../agent-surfaces/SKILL.md)).

   For any live `idle` Paseo non-worker/interactive agent still missed (e.g.,
   became idle during the sweep), switch it to `plan_mode=true` if
   `codex`/`openai`, send `/loose` with timeline-only ACK, and check
   `plan_mode` status. For a `herdr` terminal agent without a Paseo bridge, use
   the documented `skills/agent-surfaces/SKILL.md` fallback routes
   (`SendMessage` or a receiver-named reply file — do not require a Paseo
   timeline ACK), and explicitly report any unreachable agent.

5. **Pass 4 — Archive finished/unneeded workers and empty non-LEAD workspaces.**
   Check for finished/unneeded workers and any resulting empty non-LEAD
   workspaces and archive them strictly under
   [skills/tidy/SKILL.md](../tidy/SKILL.md) §G safety preconditions (verify
   completed/handled work, zero running agents, zero pending cards, zero open
   terminals, zero active worktree claims in `ade_claims.py`, and for
   `isolation=worktree` verify merged/clean branch with no local-only edits;
   never archive LEAD windows, running/paid work, or standing watchers). Report
   full 4-field Paseo designations for archived items and any remaining
   pending/skipped/error sessions.
