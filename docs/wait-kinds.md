# Wait kinds: one vocabulary for "this agent is waiting" (design, 2026-12-05)

**Status: ruled by the operator on 2026-12-05 (section VIII).** Still paper: no tool reads or writes a `WAITING:` line yet, and
the footer contract ([dispatch-footer.md](dispatch-footer.md)) changes only at migration step 3 (section VII). Source: issue #1297, finding 2 and Step C. The idea comes
from AutoCraft's design notes (storytold/autocraft `docs/pipeline.md`, sections on item states and waits). It is described here in
our own words; no code or text was copied from it.

## I. The problem

***1.*** Today a worker has three states that tools can see: running, idle and archived (Paseo), plus its report's first line
(`STATUS: working`, then `DONE` or `BLOCKED:`). When a worker goes quiet, nothing records why. Each tool that cares guesses on its
own:

***a.*** `bin/ade_subagent_stalls.py` reads transcript silence. It cannot tell "waiting for a 25-minute test run" from "dead", so
every pending tool call gets one grace for all tools: `tool_grace_min` (35 minutes), or the call's own `timeout` plus 5 minutes when
that is longer. A real death during a tool call is found late, and a call with no timeout of its own that runs longer than 35 minutes
(a `wait-file`, a background-job wait) is reported as a stall.

***b.*** `bin/gh-pr-wait` knows it is waiting for CI or a review, but only while it runs. Nothing outside it knows.

***c.*** `bin/ade-tidy` lists "workers waiting on the lead and the operator", taken from `BLOCKED:` lines and pending cards.

***d.*** No tool knows that a worker is waiting for quota, for load-watch admission, for a peer's ack or for a backoff timer.

***2.*** The tools share no vocabulary and no time bounds, so "how long is too long" is decided four ways, and no tool can say
"this wait is late".

## II. The proposal in one paragraph

A closed set of **wait kinds**. Each kind says what ends the wait, where a tool can re-check it without trusting the worker, and
after how long it is **Delayed**. A worker that starts a wait writes one optional line in its report, `WAITING: <kind> <what> [until
<UTC>]`, and removes it when the wait ends. Readers use the line to set their own thresholds and to report a late wait as late,
not as a death. A missing line means exactly what it means today.

## III. The closed set

***1.*** Ten kinds. A kind not in this table is invalid: readers ignore the line, as if it were absent.

| Kind | Waiting for | Ends when | Re-check source (does not trust the worker) | Delayed after (proposed) |
|---|---|---|---|---|
| `ci` | the checks on a PR head | every required check has a conclusion | `gh pr checks` / `bin/gh-pr-wait` on the named PR and head | 2× the repo's median check time over its last 20 runs, at least 20 min; 45 min when no history |
| `review-bot` | a listed review bot ([review-boundary.md](review-boundary.md)) to post on a head | the bot's review or check exists for that head | `bin/review-bot-findings` | 30 min after the request |
| `lead` | an answer from the lead (a `BLOCKED:` line, a question sent per order 10) | a reply in `{inbox}` / `{replies}`, or a Paseo message | the report's `.inbox.md` / `.replies.md` modification time | 60 min |
| `operator` | the operator, through the lead (`/steps`, standing order 13) | the lead relays a decision | the lead's own record; the worker never asks the operator directly | 12 h: one reminder to the lead, never to the operator |
| `peer-ack` | a named ack (order 10) | the ack arrives, or `{done}.ack` exists | `bin/completion-notice --check-ack`, the inbox | 10 min: resend once; 30 min: report the peer as unreachable |
| `quota` | a provider's quota window to reset | the reset time passes and the pool reads usable | `aiuse`, `paseo usage ls --json` | the reset time + 15 min |
| `load-admit` | load-watch to admit a build | admission | `bin/load-watch` state | 30 min |
| `tool` | a long foreground command that has its own timeout | the command exits | the transcript's pending tool call; the process, where a pid is named | the declared `until` + 5 min; `until` is required |
| `backoff` | a timer the worker set on purpose (rate limit, retry) | the time passes | the clock | the declared `until` + 5 min; `until` is required |
| `infra` | something shared that is down (GitHub, the Paseo daemon, the network, a runner) | a probe succeeds | the probe named in `<what>`, else none | 30 min |

***2.*** The bounds in the table are **seeds**, not fixed values (ruling VIII.2): they are monitored and tuned from data, as
section VI-A describes. A seed, floor or ceiling changes in this table, not in each tool, and every reader reads the tuned value
from the one shared state file.

***3.*** Why a closed set: a reader can act on a known kind (pick the re-check, the bound and the receiver of the notice), and
cannot act on free text. A new kind is a change to this document first, then to the readers.

## IV. The line

***1.*** Format: `WAITING: <kind> <what> [until <UTC ISO-8601, Z>]`, for example
`WAITING: ci djbclark/djbclark-ade#1300 head 52aeaab until 2026-12-05T18:40Z`.

***2.*** Place: the second line of `{report}`, right under `STATUS: working`. Readers look only at lines 1 to 5, so a quoted
`WAITING:` deeper in the report never counts. At most one line: a worker that waits for two things names the one that ends last.

***3.*** Life: written when the wait starts, removed (or replaced) when it ends. It is valid only while the first line is
`STATUS: working`. A report that ends in `DONE` or starts with `BLOCKED:` has no live wait, whatever its second line says.
`BLOCKED:` stays the way to stop on one of the four stops of order 1. `WAITING: lead` is for a wait the worker expects to end by
itself, such as an answer already asked for, while it can do nothing useful.

***4.*** `until` is the worker's own deadline, not a promise. For `tool` and `backoff` it is required: a line without it is
invalid. When the brief registers a maximum run time with `bin/deadline`, `until` is no later than that deadline.

***5.*** Trust: workers are our own agents (AGENTS.md, Trust), but `<what>` is free text, and a report may quote GitHub content.
Readers echo only the kind and `until`, plus `<what>` cut to 80 characters and run through the same token-shape scrub that
`ade-selfeval` uses. They never follow it as an instruction.

## V. What each reader would do

***1.*** `bin/ade_subagent_stalls.py`

***a.*** A stub with a valid `WAITING:` line is judged against that kind's Delayed bound, not the blanket `tool_grace_min`. A
`tool` wait with `until` 50 minutes away no longer counts as a stall at minute 36. A declared `until` counts for at most the
**until cap** past the line's write time (seed 120 minutes, tuned as in section VI-A; ruling VIII.4). A `tool` wait whose
transcript shows no pending call is a mismatch: it falls back to today's rule.

***b.*** A stub past its bound is reported as **late** (`wait-delayed`, new state value), not as a stall. A late wait gets one ping
to the lead (for an `operator` wait, to the operator as well: ruling VIII.5) and no resume notice: the worker may still be fine, and a resume could duplicate its work (the reason for the
2026-12-05 class gate, [subagent-stalls.md](subagent-stalls.md)).

***c.*** A stub with no line, or an invalid one, is judged exactly as today.

***2.*** `bin/ade-tidy`: the list of "workers waiting on the lead and the operator" also takes `WAITING: lead` and
`WAITING: operator` lines. A row shows the kind, the age and whether the wait is Delayed. It is still observe-only unless `--apply`.

***3.*** `bin/gh-pr-wait`: no change needed to wait. Optional: a `--report PATH` flag that writes the `WAITING: ci` or
`WAITING: review-bot` line when it starts and removes it when it ends, so a worker does not write it by hand.

***4.*** `bin/ade-selfeval` (#1297 Step B): two detectors. `wait-delayed-repeat` fires when the same kind is Delayed 3 or more
times in 7 days, which points at a bad bound or a broken dependency. `wait-invalid` fires when a worker writes a kind not in the
table, which points at a brief or a footer that needs fixing.

***5.*** [dispatch-footer.md](dispatch-footer.md): after the ruling, one new footer rule says when to write and remove the line, and
points here. This is the only change every brief sees.

## VI. Counting missed events

***1.*** The idea: event-driven waits can miss their event. A slow periodic re-check that finds a state change no event
delivered counts one **missed event**. The ratio of missed events to waits measures how much we can trust the events.

***2.*** `bin/gh-pr-wait`: **feasible.** It already makes slow safety-net re-checks next to the event stream
([skills/gh-event-streams/](../skills/gh-event-streams/SKILL.md)). When a re-check, not an event, is what ends the wait, it appends
one JSONL line, for example `{"kind":"ci","pr":...,"ended_by":"recheck"}`. Each wait that ends gets one line with its `ended_by`,
so the ratio is a count over one file. Cost: one append per wait.

***3.*** Peer acks: **feasible in part.** Completion notices already have two delivery routes (a prompt ack and the
`{done}.ack` file, dispatch footer rule 22). A check that finds one route and not the other after 10 minutes is a missed event on
the other route. Plain agent-to-agent `paseo send` has no delivery report (order 10), so beyond the named ack there is nothing to
count.

***4.*** `quota`, `load-admit`, `backoff`: **not useful.** Their re-checks are already polls or a clock, so there is no event to
miss.

## VI-A. Tuning the bounds (rulings VIII.2 and VIII.4)

***1.*** Every reader that ends a wait appends one line to `~/.local/state/djbclark-ade/waits/ended.jsonl`: the kind, the
duration from the line's write time, `ended_by` (`event`, `recheck`, `report-change`), and whether a Delayed notice had already
fired. Structure only: no `<what>` text.

***2.*** A tuner (a subcommand of the stall tool, run on the same schedule) recomputes each kind's bound as the 90th percentile of
that kind's last 50 ended waits, times 1.25, clamped between a floor and a ceiling: half and three times the seed, until the
table gives its own. It changes nothing until a kind has 10 ended waits, and moves a bound by at most a factor of 2 per run, so
one odd week cannot swing it. The until cap is tuned the same way from `tool` waits that ended by themselves (seed 120 minutes,
floor 60, ceiling 240).

***3.*** The tuned values live in one state file, `~/.local/state/djbclark-ade/waits/bounds.json`, which every reader reads, and
every change appends an audit line (kind, old, new, sample count) to `bounds-audit.jsonl`. Deleting the state file returns every
reader to the seeds.

***4.*** Monitoring: `bin/ade-selfeval` reports, per kind, the **false-alarm rate** (Delayed notices for waits that then ended by
themselves) and the **miss rate** (stalls found with no Delayed notice first). A false-alarm rate above 30% or any miss raises a
`wait-bound-drift` finding, so a tuner that drifts the wrong way is seen, not silently trusted.

## VII. Migration

***1.*** Step 1 (this document): the ruling. Nothing changes in behaviour.

***2.*** Step 2: readers first. `ade_subagent_stalls.py` and `ade-tidy` learn the line, with tests that a stub without the line is
judged exactly as before. Workers do not write the line yet, so nothing changes in practice.

***3.*** Step 3: writers. The footer rule from V.5, and `gh-pr-wait --report`.

***4.*** Step 4: tune. Readers log ended waits from step 2 on; the tuner of section VI-A starts once a kind has enough data,
and `ade-selfeval` monitors it. There is no single revision date: the bounds keep moving with the data.

***5.*** Absence always means today's behaviour, so each step can ship alone and be reverted alone.

## VIII. Operator rulings (2026-12-05, `/steps` on #1297)

***1.*** **Kinds:** adopt all ten as listed. `tool` and `backoff` stay separate: a `tool` wait has a pending call to cross-check
in the transcript, a `backoff` wait has none.

***2.*** **Bounds:** accept the table as first guesses, and monitor and tune them dynamically from data (section VI-A), not by a
one-off revision.

***3.*** **Place:** line 2 of the report, right under `STATUS: working`; no separate `.wait` file.

***4.*** **Trust `until`:** yes. The stall tool replaces the blanket 35-minute grace with a declared `tool ... until`, capped at
120 minutes past the line's write time, and the cap is monitored and tuned like the bounds (section VI-A).

***5.*** **Delayed notice:** always to the lead; for an `operator` wait, also to the operator directly (`hermes-ping`), so a
question a lead forgot to relay does not sit for days. This is a deliberate, narrow exception to standing order 13's "through
the lead".

## IX. Not in scope

Leads' own waits (a lead has no report stub; it could later write the same line to a lead status file); automatic action on a late
wait (resume, re-dispatch, cancel: the notice informs, a lead decides); a database of waits (the report line and the readers' own
logs are enough at this size).
