# Agent operations roadmap: names, attention, delivery, and cleanup

**Status:** proposed design, 2026-12-08. This document records the operator's connected roadmap; it does not claim that
the proposed observer, queue API, or unattended lifecycle actions are implemented. Paseo owns daemon-level queue behavior.

## Goals

Keep live agent tabs and windows scannable, surface operator-only blockers even without question cards, deliver queued
peer work when a recipient becomes ready, coordinate existing watchers without duplicating them, and clean up completed
workers and their empty boxes under the existing safety rules. Keep recurring work deterministic and cheap; use a model
only after a script detects a meaningful change.

## Plan A — one naming policy for generators and agents

Create one small, deterministic title-policy module and have `ade-window-name`, `ade_ws_autoname.py`, a future tab
renamer, worker launch rules, agent skills, and the global instructions all refer to it. The policy lives in
[`workspace-layout.md`](workspace-layout.md) until the module is implemented.

1. Put the most distinctive subject or entity first (`Hermes move`, not `Move to Hermes`). Preserve required structural
   prefixes such as `LEAD` and `WORKER`; use the remaining visible task-title budget well.
2. Aim for the first ~18 tab characters and ~21 window characters to identify the work. Rank common dictionary words
   below specific nouns and names. Omit `the`, `a`, `an`, `to`, `for`, and `of` unless the complete title already fits
   inside the initial visible budget.
3. Use familiar abbreviations and unambiguous symbols or emoji (`PR`, `CI`, `Auth`, `WS`, `→`, `&`, `🔒`, `🐛`, `📦`,
   `🚀`) where they improve the visible signal.
4. Treat the result as a human label only. Ownership, role, repo, retirement, and placement continue to come from
   structured Paseo labels and durable ADE records.

## Plan B — event-driven name and human-attention observer

Use deterministic scripts to consume timeline deltas, turn-state changes, and other explicit events. Never run a
recurring raw-LLM polling loop. A script decides whether a changed item is relevant and deduplicates it before any
optional low-cost model call; the model sees only the bounded context needed to name the work or classify a possible
operator blocker. Persist the last event/id and decision so a restart does not repeat work.

The observer can propose or apply a title through `paseo agent update --name` and `update_workspace` only after checking
the target's current title, labels, role, and workspace ownership. It should not overwrite a fresh human title, a LEAD
identity, or a RETIRING/RETIRED lifecycle label. Names must follow Plan A.

The attention detector looks beyond open `ask_question`/`AskUserQuestion` cards. Candidate signals include an agent that
goes idle after reporting an operator-only action (YubiKey PIN, `sudo loginctl enable-linger`, an account/OAuth login, or
a human post), a durable auth or tool error, a silent stall, or a report that explicitly says it cannot continue without
the operator. First use scripts and structured status; call a cheap classifier only for ambiguous new text. Surface one
deduplicated, actionable notice with the agent, workspace, blocker, and evidence. Keep low-confidence cases in an
inspectable queue, not a repeated alert; resolve them when the agent resumes or the blocker is acknowledged.

## Plan C — idle-time message delivery with WATCH fallback

Paseo's daemon must expose a reliable queue API/event for pending agent-to-agent messages and PR `change-request-update`
messages, plus a safe idle/readiness signal. On a recipient's idle transition, drain eligible messages in order with
stable message IDs and receipts. A queued status means admitted, not delivered; preserve named ACKs and idempotence.
Do not trigger a steer while the recipient has an active turn or while its provider adapter has unfinished tools,
compaction, or readiness gates.

The 2026-12-08 incident is the motivating case: four PR #1403 change-request-update messages remained in Antigravity's
queue UI until a human clicked its up-arrow. Forensic notes report that the running 0.19.2 and Fork 12 qualification
heads omit `fix/antigravity-deferred-queue-deadlock` (8ffe91fe3); Antigravity `run_command` may keep a turn open, pending
compactions/readiness can block passive drain, and `delivery.ts` persists `inbox.phase='held'` without an idle auto-drain
for peer/system messages. The Paseo repo lead owns the daemon fix and queue API. ADE owns a bounded observer/fallback:
detect aged queued messages for idle recipients, correlate receipts, and alert once with a safe next step. It must not
blindly resend, click the UI, or cancel an active run.

## Plan D — Hermes coordinates scripts; it does not own polling loops

Use Hermes as the overall development orchestrator only through finite script, hook, and event-triggered jobs. Scripts
remain the authority for state collection, thresholds, deduplication, locking, and safe mutations. Hermes can sequence
`/loose-all` sweeps, summarize detector output, and coordinate bounded work, but must not hold a second long-running
observer loop or duplicate a registered watcher. This respects AGENTS order 13's script-first recurring work and order
14's single-instance watch-function rule.

Integrate the existing `ade-subagent-stalls`, `ade-no-report-watch`, `ade-selfeval`, `load-watch`, `gui-hog`, and archive
handling through their documented interfaces. `WATCH all` remains the single owner of the relevant watch functions;
handoffs transfer those functions explicitly, rename the replaced tab `RETIRING`/`RETIRED`, and archive it only after its
other duties, children, claims, and pending messages are clear. Dann's own watchers retain their self-sufficiency
boundary.

## Plan E — safe automatic worker and empty-workspace cleanup

Drive cleanup from `skills/tidy` §G proofs, not from idle status alone. Before archiving, establish that the current round
is `DONE`, `.done` exists, handling is proven by `.done.ack` or `--handled`, and a live recheck finds no running agent,
pending permission/question, open terminal, active claim, live lead, or unowned/other-lead agent in the workspace.
Completed or handled work must not be lost. Never archive a LEAD, standing watcher, active paid work, or a workspace in
the middle of a handoff.

After archiving a worker, close/archive an empty non-LEAD workspace only if all of its agents and terminals are gone and
ownership is clear. `isolation=local` is safe to archive without deleting its files. A managed worktree workspace is
eligible only after its change is merged or pushed and the worktree is clean of staged, unstaged, untracked, and relevant
ignored deliverables. Preserve evidence and fail closed when any check is unreadable.

## Rollout order

1. Land Plan A's shared policy and references in both generated-name and self-naming instructions.
2. Define Paseo queue/readiness API and fix daemon passive drain with the Paseo lead; test Antigravity deferred tools and
   pending compactions before ADE enables automatic actions.
3. Add script-only event capture, queue-age detection, deduplication, and silent-attention signals; initially observe-only.
4. Add the low-cost classifier behind deterministic event gates, then the script-mediated title and attention actions.
5. Integrate Hermes and `/loose-all` by invoking the scripts and existing watcher interfaces; preserve single-instance
   watcher registration.
6. Enable worker and empty-workspace archival only after tidy §G checks pass in observe mode and every destructive
   boundary is revalidated immediately before action.

## Plan F — preserve Codex discovery and input across compaction

Treat a missing Codex skill catalog and failed input submission during native compaction as separate symptoms to
reproduce against the effective Paseo app-server profile before changing configuration. The 2026-12-08 affected-surface
evidence is stronger than the daemon log: `agent logs --json` has two warning-level provider notifications (Dec 7,
15:45–18:00 UTC) reporting removed descriptions and distinct omitted-skill counts of 34 and 66; `daemon.log` has neither
notification. On the same home, Codex 0.174.0 app-server `skills/list` returns 319 enabled rows with 3 discovery errors,
while local debug renders 301 rows at both default and 10,000-token budgets, with 18 inventory rows absent by name
multiplicity. `config/read` reports no active budget override and the Sol model catalog base is 500k.

The independent Dec 7 rollout evidence shows gpt-6-luna retained 266 name/path rows at 15:52Z; after remote plugin
hydration at 16:28Z it retained 252 of 318 and `steps` disappeared. Both samples had zero descriptions. Later,
gpt-6.2-sol retained all 318 names but only short descriptions. The 272k and 500k raw model windows correspond to
default skill metadata budgets of 5,440 and 10,000 tokens. Use an inventory/curation profile canary: keep core skills
visible and offer optional packs on demand. Consider a temporary per-profile budget bridge only if the canary needs it.
Add local typed notifications and rollout retention metrics; Hermes escalation is deduplicated and event-triggered.

The separate live input evidence records both a queued peer dispatch and a session/operator input rejected during
provider-native `Compact` with `ActiveTurnNotSteerable { turn_kind: Compact }`. Prior art in Paseo issue #11278 / PR
#11915 retains queued messages on hold but does not prevent the failed input; that change is already in v0.19.2. Keep
the initial input regression and fix scoped to `Compact`; do not broaden to other turn kinds until this case is fixed.
Preserve these as observed reports and reproduce them on the effective profile before changing configuration.

The Paseo repo lead owns the app-server and queue/session-input fix. The reporting agent completed the read-only local
reproduction, source trace, and frontier consultation. ADE owns monitoring and coordination: record only privacy-safe
profile/version/catalog-count and sanitized failure-class telemetry, deduplicate incidents, and use Hermes as a
script-triggered escalation/orchestration path rather than a second polling loop.

Hermes telemetry may contain only normalized counts, reason, build, and profile; never skill descriptions or names.
Deduplicate repeated notifications before escalation.

Acceptance requires both peer and operator input to remain pending across native `Compact` and be delivered exactly
once; handle its definitive turn-start rejection safely during races; never replay after an ambiguous timeout; and show
the expected core and optional skills under the effective profile/canary. Keep configuration unchanged until the
profile-specific reproduction identifies a root cause. Add regression coverage for queue dispatch and direct session
input, including exact-once and ambiguous-timeout behavior.
