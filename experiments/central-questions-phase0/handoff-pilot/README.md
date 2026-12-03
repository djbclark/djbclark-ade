# ADE question console handoff pilot (offline)

**Executive summary.** A handoff should not make an operator repeat a draft or accidentally send a decision twice. This pilot asks whether a new worker with a short handoff can extend the same question-console fixture without breaking earlier behavior. No operator or live agent participates; every request, reply, receipt, and effect is synthetic.

## Method

- Both arms start from the same Phase 0 console commit, use GPT-6.2 Sol Medium, and get the same checkpoint contract with the same nominal three-minute effort cap. The continuing arm keeps the agent conversation. The fresh arm gets the exact prior Git revision, a short handoff, and previous probe commands, but not the transcript.
- Reveal one checkpoint at a time. Freeze an independent black-box suite before scoring the arms. Score each committed snapshot, including all earlier requirements; no repair after looking at the score. Keep the source outputs under their arm and checkpoint labels.
- Compare three behaviors: exact-binding draft retention across reload; definite rejection with a safe retry; uncertain delivery followed by receipt reconciliation. Unrelated work must still be able to advance. A missing receipt is not a rejection.
- The independent reference is a test-harness control. A separate worker implementing the last requirement on its passing CP2 snapshot provides a known-good prior-state comparison for that checkpoint, not a substitute for repeated pairs.
- This is one pair, not a provider ranking. The budget cap is instructional, measured times are approximate and include tool time, and token/billing totals are not observable here. Independent tests evaluate pure fixture methods, not reviewer labor, production identity, broker, or UI/native integration. Keep the existing browser fixture and all ADE merge checks unchanged.

Run: `bash experiments/central-questions-phase0/handoff-pilot/run.sh`. Each run uses only local snapshot sources and Node.

## Results and design decision

| Start state / worker | CP1 draft | CP2 rejection/retry | CP3 uncertain/reconnect |
| --- | ---: | ---: | ---: |
| Continuing conversation | 6/6 | 12/12 | 17/17 |
| Fresh worker + short handoff | 6/6 | 12/12 | 17/17 |
| Independent test-harness reference | 6/6 | 12/12 | 17/17 |
| Fresh worker on known-good CP2 | n/a | n/a | 17/17 |

Counts are cumulative per column: 6 draft, 6 rejection/retry, 5 uncertainty/reconciliation tests. The existing Phase 0 draft suite passed 3/3. Local author smoke results were not used to score an arm. The acceptance suite was frozen with SHA-256 `7bc1a3b858b3deea219c05ae931b9e5d400bce59217302643b7a4a4426858b80`.

- Continuing source checkpoints: `01d5f0c50c036ce0e4cb472038cfbed8accc45e1`, `d852a7064c00344326e19a203e43e89b3fbb88fb`, `5abfcefb5ba4d8baaa152be6a96dcecbcffa1a3c`.
- Fresh source checkpoints: `223498390ab41da535a3f02a99dd6fb0dcc1b433`, `653fe221cd05bab15a00c70f25e95960022c5098`, `86ca1ec6e3d872645aa2855056cd4dfbc28cf8ce`.
- Approximate worker-reported timings: continuing 47s/31s/32s; fresh 37s/38s/~60s; known-good last step ~30s. Start points and instrumentation differ, so neither these timings nor one clean pair establish a handoff speed or quality effect. No measured token totals, bill, or reviewing time.

**The early contract left a real choice implicit.** A post-hoc check found that the fresh implementation reserved a second ID for a retry it refused during uncertainty; its continued counterpart and reference did not. Both passed the frozen tests. Prefer refusing without reserving the new ID, since no submission was attempted. Add that as an explicit acceptance case in the next run rather than regrade this one. Also distinguish an authoritative receipt for the current attempt from a late reply to a rejected attempt when one logical ID is reused. The fixture assumes authoritative receipts and cannot prove that contract on a real server.

This is enough to keep short handoffs and cumulative acceptance tests as the next implementation default; it is not evidence to prefer a model, discard long-lived sessions, or relax review. Repeat on more than one feature sequence if the choice becomes material. No synthetic module was wired into the browser, Paseo, NATS or GitHub Actions.
