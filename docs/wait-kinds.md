# Wait kinds: one vocabulary for "this agent is waiting" (design, 2026-12-05)

**Status: ruled by the operator on 2026-12-05 (section VIII).** Still paper: no tool reads or writes a `WAITING:` line yet,
and the footer contract ([dispatch-footer.md](dispatch-footer.md)) changes only at migration step 3 (section VII). Source: issue
#1297, finding 2 and Step C. The idea comes from AutoCraft's design notes (storytold/autocraft `docs/pipeline.md`, sections on
item states and waits). It is described here in our own words; no code or text was copied from it.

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

## II. The design in one paragraph

A closed set of **wait kinds**. Each kind says what ends the wait, where a tool can re-check it without trusting the worker, and
after how long it is **Delayed**. A worker that starts a wait writes one optional line in its report, `WAITING: <kind> <what> [until
<UTC>]`, and removes it when the wait ends. Readers use the line to set their own thresholds and to report a late wait as late,
not as a death. A missing line means exactly what it means today.

## III. The closed set

***1.*** Ten kinds. A kind not in this table is invalid: readers ignore the line, as if it were absent.

| Kind | Waiting for | Ends when | Re-check source (does not trust the worker) | Delayed after (seed, section VI-A) |
|---|---|---|---|---|
| `ci` | the checks on a PR head | every required check has a conclusion | `gh pr checks` / `bin/gh-pr-wait` on the named PR and head | 2× the repo's median check time over its last 20 runs, at least 20 min; 45 min when no history |
| `review-bot` | a listed review bot ([review-boundary.md](review-boundary.md)) to post on a head | the bot's review or check exists for that head | `bin/review-bot-findings` | 30 min after the request |
| `lead` | an answer from the lead (a `BLOCKED:` line, a question sent per order 10) | a reply in `{inbox}` / `{replies}`, or a Paseo message | the report's `.inbox.md` / `.replies.md` modification time | 60 min |
| `operator` | the operator, through the lead (`/steps`, standing order 13) | the lead relays a decision | the lead's own record; the worker never asks the operator directly | 12 h: one notice to the lead and one `hermes-ping` to the operator (ruling VIII.5) |
| `peer-ack` | a named ack (order 10) | the ack arrives, or `{done}.ack` exists | `bin/completion-notice --check-ack`, the inbox | 10 min: resend once; 30 min: report the peer as unreachable |
| `quota` | a provider's quota window to reset | the reset time passes and the pool reads usable | `aiuse`, `paseo usage ls --json` | the declared `until` (the reset time) + 15 min; `until` is required |
| `load-admit` | load-watch to admit a build | admission | `bin/load-watch` state | 30 min |
| `tool` | a long foreground command that has its own timeout | the command exits | the transcript's pending tool call; the process, where a pid is named | the declared `until` + 5 min; `until` is required |
| `backoff` | a timer the worker set on purpose (rate limit, retry) | the time passes | the clock | the declared `until` + 5 min; `until` is required |
| `infra` | something shared that is down (GitHub, the Paseo daemon, the network, a runner) | a probe succeeds | the probe named in `<what>`, else none | 30 min |

***2.*** The bounds in the table are **seeds**, not fixed values (ruling VIII.2): they are monitored and tuned from data, as
section VI-A describes. What is tuned depends on the kind:

***a.*** A plain duration (`review-bot`, `lead`, `operator`, `load-admit`, `infra`): the bound itself.

***b.*** A bound built on an outside time: only its own part. For `ci`, the multiplier (seed 2×; the per-repo median and the
20-minute minimum stay computed per repo); for `quota`, the slack after the reset (seed 15 minutes; the reset time is the
line's `until`, since the stall tool cannot tell the pool from free text); for `tool` and `backoff`, the slack after `until`
(seed 5 minutes) and the until cap (section V.1.a, tuned by its own rule in VI-A.2.e); for `peer-ack`, the second stage only
(seed 30 minutes; the 10-minute resend stays fixed).

***c.*** A seed changes in this table, not in each tool. Floors and ceilings are the defaults of section VI-A.2.d. Every reader
reads the tuned values from the one shared state file, and falls back to the seeds without it.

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

***4.*** `until` is the worker's own deadline, not a promise. For `tool`, `backoff` and `quota` it is required: a line without it is
invalid. When the brief registers a maximum run time with `bin/deadline`, `until` is no later than that deadline.

***5.*** Trust: workers are our own agents (AGENTS.md, Trust), but `<what>` is free text, and a report may quote GitHub content.
Readers echo only the kind and `until`, plus `<what>` cut to 80 characters and run through a token-shape scrub (the one the planned
`ade-selfeval` will use, #1297 Step B). They never follow it as an instruction.

## V. What each reader would do

***1.*** `bin/ade_subagent_stalls.py`

***a.*** A stub with a valid `WAITING:` line is judged against that kind's Delayed bound, not the blanket `tool_grace_min`. A
`tool` wait with `until` 50 minutes away no longer counts as a stall at minute 36. For an Agent-tool sub-agent the line matters
only while a tool call is pending (`tool`, or `backoff` as a pending `sleep`): a sub-agent with no pending call has ended its
turn, so today's no-pending-call rule still applies whatever its line says. The other kinds matter for `paseo run` workers, which
can sit idle while they wait. A wait starts when the stall tool first sees
its line (accurate to one sweep, 5 minutes; the line carries no start time of its own). A declared `until` (`tool` and `backoff`)
counts for at most the **until cap** past that start (seed 120 minutes, tuned as in section VI-A; ruling VIII.4). A `tool` wait
whose transcript shows no pending call is a mismatch: it falls back to today's rule.

***b.*** A stub past its bound is reported as **late** (`wait-delayed`, new state value), not as a stall. A late wait gets one
notice to the lead (ruling VIII.5):

***i.*** The send: the no-report watcher's sender (`make_sender` in `bin/ade_no_report.py`,
[no-report-detector.md](no-report-detector.md) item 6), not the stall tool's resume route. It goes through the send guard, so
after a self-handoff it reaches the successor (a resume needs the predecessor's own session, so the stall tool's resume notice
refuses a successor; an informational notice has no such need). It sends only to an idle lead that is not archived and has no
open permission or question card (a sourceless send would answer the card), and holds the notice, retried each sweep, while
any of these does not hold.

***ii.*** The receiver: for an Agent-tool sub-agent, its live Paseo parent. For a `paseo run` worker, which the stall tool
reports as unlinked today, migration step 2 adds the join: the launch receipt
`~/.local/state/djbclark-ade/no-report/receipts/<agent id>.json` names the worker, its lead and its report.

***iii.*** No Paseo receiver (no receipt, a parent outside Paseo) or a guard refusal: the notice goes by `hermes-ping`
instead, for every kind, so no late wait goes unannounced.

For an `operator` wait, the operator gets exactly one `hermes-ping` in every case (it also carries the lead notice of iii when
that applies). A late wait gets no resume notice: the worker
may still be fine, and a resume could duplicate its work (the reason for the 2026-12-05 class gate).

***c.*** A stub with no line, or an invalid one, is judged exactly as today.

***2.*** `bin/ade-tidy`: the list of "workers waiting on the lead and the operator" also takes `WAITING: lead` and
`WAITING: operator` lines. A row shows the kind, the age and whether the wait is Delayed. It is still observe-only unless `--apply`.

***3.*** `bin/gh-pr-wait`: no change needed to wait. Optional: a `--report PATH` flag that writes the `WAITING: ci` or
`WAITING: review-bot` line when it starts and removes it when it ends, so a worker does not write it by hand.

***4.*** `bin/ade-selfeval` (planned, #1297 Step B): the monitoring of section VI-A.4, and `wait-invalid`, which fires when a
worker writes a kind not in the table (a brief or a footer needs fixing). There is no count of Delayed waits per week: the tuner
keeps 5% to 20% of waits late on purpose, so such a count would fire all the time.

***5.*** [dispatch-footer.md](dispatch-footer.md): at migration step 3, one new footer rule says when to write and remove the line, and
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

The parameters in this section (target band, step factors, sample sizes, limits) are the author's picks, not rulings: the operator
may change any of them. The method is chosen to need only what a reader can see for every wait: **did it run past the bound in
force?** It never needs a wait's full length, so a wait that the Delayed notice itself ended (a lead answering because it was
told) counts the same as any other, and no estimate of the hidden tail is needed.

***1.*** **The log.** One writer, the stall tool (it already sweeps every report stub every 5 minutes), appends to
`~/.local/state/djbclark-ade/waits/waits.jsonl`: one `crossed` line in the sweep that finds a wait past its bound (the same
sweep sends the notice), and one `ended` line when the wait ends.

***a.*** Identity: report path, kind and first-seen time, plus a key that stays fixed for one wait: for `ci` and `review-bot` the PR
and head, for the other kinds a hash of `<what>` (never the text). A worker keeps `<what>` fixed for the length of one wait (the
footer rule of step 3 says so; progress text goes elsewhere), so a line replaced by a wait on something else starts a new wait.

***b.*** Fields: the kind; the bound in force when the wait started, and whether `until` beyond the until cap set it; on the
`ended` line, the duration from first sight and `end`:

***i.*** `self`: the wait ended on its own. Where the stall tool can read the table's re-check source it uses that, not the
worker's edit of its report: for `tool`, the `tool_result` of the pending call in the transcript; for `peer-ack`, `{done}.ack`.
For the other kinds: the line went away, or the report moved on to `DONE` or `BLOCKED:`.

***ii.*** `death`: the stall tool's own stall finding while the line stood (its existing rules; the time of death is the
transcript's last record); for a `tool` wait, a call still pending past `max(until, first sight + until cap) + 2 × slack`; for
a `paseo run` worker, a Paseo status of closed or errored with the line still standing (the time of death is the sweep that first
saw the status).

***iii.*** `cancelled`: a `paseo run` worker archived with its line still standing. A lead, perhaps told by the notice, ended
the work; that says nothing about the bound and is no death.

***iv.*** `lost`: none of these was seen: the stub aged out (`max_age_h`), was muted (`.stall-ack`), or its transcript went away.

***c.*** No `<what>` text, and no event-versus-recheck field: only `gh-pr-wait` knows that, and it keeps its own log (section VI.2).

***2.*** **The tuner.** A subcommand of the stall tool on its own **daily** schedule, not the 5-minute sweep.

***a.*** Sample: the waits of one kind that started after the kind's last change (so every one ran under the same bound) and at
least one bound before the tuner runs, so that `passed` is known for each: it ended before the bound (false) or has a `crossed`
line (true), whether or not it has ended yet. `death` waits are left out (a dead worker always runs past the bound, which says
nothing about healthy waits), and so are `cancelled` and `lost` waits that ended before their `passed` was known. For the
slack of `tool` and `backoff`, waits whose bound the until cap set are left out: those belong to the cap (VI-A.2.e). For `ci`,
waits whose bound came from the 20-minute minimum or the 45-minute no-history default are left out: the multiplier did not set
them.

***b.*** Signal: the **late share**, the share of the sample with `passed` true. The target band is 5% to 20%: most waits end
before their bound, and a few run late enough that a notice is worth sending.

***c.*** Step: with at least 20 waits in the sample, a late share above 20% raises the kind's value by a factor of 1.25, a late
share under 5% lowers it by a factor of 0.8, and anything in the band holds it. One step per kind per day at most. After a step
in the opposite direction from the kind's previous one, the next step waits for a full new sample of 20, so a value that sits
between two steps does not flip back and forth every day. For a kind of section III.2.b, the step applies to its tuned part (the
`ci` multiplier, the slack, the `peer-ack` second stage).

***d.*** Limits: a value stays between half and three times its seed (the until cap has its own: 60 and 240 minutes). The
deadline kinds (`tool`, `backoff`, `quota`) never go below their seed: their bound sits after a time the worker or the provider
set, so a healthy wait almost never passes it, and a late share near 0 is expected rather than a sign the slack is too large. A
kind that sits at a limit with its late share still outside the band is reported (VI-A.4), except a deadline kind at its seed
with a low share.

***e.*** The until cap: its sample is the `tool` and `backoff` waits still running when the cap's notice fired (first sight
plus cap plus slack, before their `until`). Over at least 10 such waits since the cap's last change, at least 80% that then ended
`self` raises the cap by 1.25, at least 50% that ended `death` or `lost` lowers it by 0.8, and anything else holds it. `cancelled`
waits are left out.

***3.*** **The state file.** The tuned values live in `~/.local/state/djbclark-ade/waits/bounds.json`, which every reader reads.
Each entry stores its seed beside its value; when the table's seed for a kind differs from the stored one (the operator re-seeded
it), that entry is dropped and the kind starts again from the new seed. It is written atomically (temp file and rename), and a
reader that cannot parse it uses the seeds. Each change also appends an audit line (kind, old, new, sample size, late share) to
`bounds-audit.jsonl`. Deleting the state file returns every reader to the seeds.

***4.*** **Monitoring**, from `bin/ade-selfeval` (planned, #1297 Step B), per kind:

***a.*** The late share of the current sample and whether the kind sits at a limit with the share outside the band (the tuner
cannot fix it there: the seed or the limits need the operator).

***b.*** **Notice delay** over `death` waits (not `cancelled` ones): the time from the later of death and first sight to the
first notice of either kind (Delayed or stall), against the bound in force plus two sweeps (a tuned bound need not fall on a
sweep, and a death can come up to one sweep before it is seen). A delay over that means a notice route failed, not that the
bound is wrong. The typical delay is reported too, as the cost of the bound in force; the step rule of VI-A.2.c, not this
number, decides whether the bound moves.

***c.*** The share of `lost` waits. A high share means the log misses outcomes and the late share may be biased.

***d.*** A kind at a limit outside the band, any notice delay over its allowance, or a `lost` share above 20% raises a
`wait-bound-drift` finding, so a tuner that cannot do its job is seen, not silently trusted.

## VII. Migration

***1.*** Step 1 (this document): the ruling. Nothing changes in behaviour.

***2.*** Step 2: readers first. `ade_subagent_stalls.py` and `ade-tidy` learn the line, with tests that a stub without the line is
judged exactly as before. The stall tool also learns to join a `paseo run` worker's stub to its launch receipt (V.1.b.ii).
Workers do not write the line yet, so nothing changes in practice.

***3.*** Step 3: writers. The footer rule from V.5 (including that `<what>` stays fixed for one wait), and `gh-pr-wait --report`.

***4.*** Step 4: tune. The stall tool logs ended waits from step 2 on; the tuner of section VI-A starts once a kind has enough data,
and `ade-selfeval` monitors it. There is no single revision date: the bounds keep moving with the data.

***5.*** Absence always means today's behaviour, so each step can ship alone and be reverted alone.

## VIII. Operator rulings (2026-12-05, a `/steps` session on #1297; recorded on the issue)

***1.*** **Kinds:** adopt all ten as listed. (The author's reason for keeping `tool` and `backoff` apart: a `tool` wait has a
pending call to cross-check in the transcript; a `backoff` wait is a timer, which a `paseo run` worker can wait out idle, with no
call at all.)

***2.*** **Bounds:** accept the table as first guesses, and monitor and tune them dynamically from data (section VI-A), not by a
one-off revision.

***3.*** **Place:** line 2 of the report, right under `STATUS: working`; no separate `.wait` file.

***4.*** **Trust `until`:** yes. The stall tool replaces the blanket 35-minute grace with a declared `tool ... until`, capped at
120 minutes past the wait's start, and the cap is monitored and tuned like the bounds (section VI-A). The ruling named `tool`;
applying the same cap to `backoff`, the other kind that requires `until`, is the author's reading.

***5.*** **Delayed notice:** always to the lead; for an `operator` wait, also to the operator directly (`hermes-ping`), so a
question a lead forgot to relay does not sit for days. Standing order 13 is unaffected: the ping is a notification that a
question waits, not a question, and the question itself still comes through the lead.

## IX. Not in scope

Leads' own waits (a lead has no report stub; it could later write the same line to a lead status file); automatic action on a late
wait (resume, re-dispatch, cancel: the notice informs, a lead decides); a database of waits (the report line and the readers' own
logs are enough at this size).
