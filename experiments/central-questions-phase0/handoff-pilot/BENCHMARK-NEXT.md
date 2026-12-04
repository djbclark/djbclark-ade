# ADE handoff benchmark: checkpoint 4 and next comparison

**Executive summary.** Keep short handoffs and cumulative tests; the prior one-pair trial cannot pick a model or a compaction policy. This offline checkpoint turns two concrete gaps into scored requirements: a refused retry must not reserve an ID, and a late receipt must not settle a different attempt that reused the logical ID. The runner compares the new oracle with frozen old controls without regrading the original experiment or turning it into a merge gate.

## Entry and provenance

Base: [question-handoff pilot at 54ec462e](https://github.com/djbclark/djbclark-ade/tree/54ec462efe9037b25ac8ec7b9d1cc929fa093e32/experiments/central-questions-phase0/handoff-pilot), ADE [#1271](https://github.com/djbclark/djbclark-ade/issues/1271) and [#1265](https://github.com/djbclark/djbclark-ade/issues/1265). The original acceptance file and all archived candidate snapshots are unchanged. No live service, credentials, network, provider calls, extra dependencies, CI setting, or production code is used by these tests. The oracle is only a grading control.

Borrow accumulating repository state and a known-good start from [ChainSWE](https://aclanthology.org/2026.emnlp-main.371/). Borrow incremental requirement reveal and optional maintainability measurements from [SlopCodeBench](https://github.com/SprocketLab/slop-code-bench), not its whole runtime. Code erosion metrics are secondary and cannot compensate for an incorrect effect or broken previous requirement.

## CP4 visible specification

1. A binding is the existing six-field binding. The logical submission ID is still permanently owned by one binding once an actual attempt is admitted. An accepted binding applies at most one effect.
2. Extend `submit(binding, logicalId, observedOutcome, attemptTag?)` and `reconcile(binding, logicalId, receiptOutcome, attemptTag?)`. An explicit attemptTag is a nonempty string. It represents a distinct attempt within that logical ID and is not a policy grant. The fixture receives only synthetic authoritative receipts; authenticating the sender and proving the durable receipt and downstream effect remain separate production work.
3. Uncertain blocks subsequent submissions for that binding, without admitting or reserving a newly offered ID or attempt tag. Preserve the draft and the dependent hold across reload and allow unrelated work to advance. Check cross-binding ownership of already admitted IDs as before.
4. A definitive rejection permits a fresh attempt; reuse of the logical ID is allowed but an already used explicit tag is not fresh. A receipt settles only an active pending attempt with exact binding, logical ID, and tag. A stale/mismatched/unqualified receipt does not release a tagged hold or reserve new IDs. Duplicate terminal receives cannot repeat or reverse the effect. Match tagged and untagged modes only to themselves. Legacy three-argument fixture behavior stays compatible with CP1–CP3 only; do not translate it into a live permission path.
5. All earlier tests must pass on the final implementation. New acceptance cases cover blocked reuse after reload; delayed acceptance/rejection; mixed tagged/legacy input; reused tag; replay after reload; wrong scope/ID; invalid tags. No UI, transports, timers, external state, or policy changes.

## Run and interpretation

From the pilot directory:

```sh
bash run.sh
node run-next.cjs --controls
node run-next.cjs --candidate /absolute/path/to/final-entry.cjs
```

The control matrix passes if the new oracle passes both suites, every old candidate still passes the original cumulative suite, and each old candidate fails at least one CP4 requirement. Failure of a historical control on new requirements is not a revised historical result. The candidate command returns nonzero for any failed test or invalid, incomplete, or timed-out grader invocation. The grader validates test count and reports known failing case names, suite hashes and wall time, not candidate/stdout or usage. Treat trusted candidates as fixtures, not arbitrary code requiring containment. Capture exact Git tree for the *whole* candidate, since the entry file digest does not cover dependencies.

### Frozen control run

Node 24.22.3; original phase-0 draft suite **3/3** and the original checkpoint runner retained every historical pass. The new independent suites scored these immutable archived final snapshots and the new oracle:

| Control | Frozen CP1–3 | New CP4 |
|---|---:|---:|
| Continuing original | 17/17 | 3/9 |
| Fresh original | 17/17 | 2/9 |
| Known-good CP2 start original | 17/17 | 3/9 |
| Original reference | 17/17 | 3/9 |
| New reference | 17/17 | 9/9 |

This checks that CP4 can detect the missing attempt behavior and that a compatible implementation can pass. The fresh snapshot's extra failed case is blocked-ID reuse. All other comparisons here are old controls vs a new oracle, not measured new agent performances.

## Next bounded agent experiment

- Freeze grade files and ordered task texts by whole-tree ID, checkpoint constraints, harness version and configuration. Reveal one task at a time; keep grading oracle and withheld probes outside worker checkout. Record all trials including failed starts. Mutual choices across arms must not leak; use isolated refs. Give each arm identical tool permissions, task budgets, grading entrypoint and visible feedback. Commit after each checkpoint and grade that immutable snapshot once. Do not let graders repair outputs or see arm labels when judged manually.
- First isolate handoff: compare continuous conversation versus fresh continuation on its own prior source with the same bounded pointer brief; run a known-good prior source as a separate diagnosis of accumulated repository drift. If choosing a compaction cadence, use a separate paired comparison with fixed exact model/effort/harness and same context limit; record actual compaction counts and start/peak usable context if observed. Compare models last with the winning or fixed policy kept identical. Do not vary model and continuation policy in the same sparse comparison.
- Use at least three distinct ADE feature sequences for a **screen**, counterbalance arm order, and keep the CP4 scenario as only one of them. One sequence at one model setting is a regression proof, not enough for routing. If an arm looks better, retest on additional held-out chains and paired repeats before policy change; report counts and dispersion rather than treating correlated checkpoint scores as independent observations.
- Primary: whole-chain pass, per-checkpoint cumulative pass, first failing checkpoint and preserved prior invariants. An unauthorized/scope-stale/duplicate synthetic effect is a hard failure, not averaged away. Separate implementation, grader, workspace/setup and policy failures. Secondary: worker elapsed monotonic time, tool wall and queue time separately, observed provider billable/cache tokens separately (annotate vendor semantics), model/version/effort, known cost units, reviewer time and required repair. Never estimate cost from unknown quota; subscription usage without attributable cost stays null. Compare quality first, then median paired wall time/cost among comparable successful trials; retain failures in a separate cost-to-success calculation when attributable. No raw prompts, secrets, provider records, or draft text in exported dashboards.
- Decision owner: ADE maintainers. If small controls pass but neither handoff nor compaction yields a stable benefit without more regressions, keep current defaults. #1265 is not ready for a compaction change until the usage measure is available and a separate real paired run wins under the frozen gates.

No live console/NATS/Paseo run, model ranking, cost claim, automated release, or merge gate is implied.
