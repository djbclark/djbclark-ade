# SQLite ledger to keyboard: scoped synthetic proof

**Executive summary.** The existing one-question/list terminal renderer now has a separate experimental entry point backed by the offline SQLite ledger. Neither a staging snapshot nor missing evidence displays “no questions.” Completed local drafts follow only the same viewer, writer, owner/launch and exact occurrence. A different authority or replacement question never inherits a draft. No answer, approval or effect is possible.

Run with Node 24 from this directory:

```sh
node ledger-keyboard-cli.mts
node --test ledger-keyboard.test.mts
python3 -B ledger-keyboard-ttl-pty.py  # optional delayed Unix PTY and pipe regression
```

Use **p/n** for previous/next, **l** and a number for the scoped list, **s** to switch scopes, **d** for a one-line local draft, **x** to disconnect, **r** for a fresh test admission, and **q** to quit. Use fictional text only. If verification expires during an edit, the unfinished line is discarded, input returns to the action prompt, and the first `r` or `q` is a command, not draft text. A stray Enter cannot save the discarded line. Completed same-binding drafts still survive a fresh view. The UI takes its question state from the verified fixture ledger, not the older terminal demo's built-in question array. The entry point opens in-memory SQLite only. It exposes no admin controls, file path, live host, real identity or network option. Tests alone can change the fictional source and viewer policy or use an isolated scratch SQLite file. Do not use it with a live ledger.

## Boundary

- Reuses the generic [keyboard renderer](OPERATOR-INBOX-PROOF.md) and existing scoped draft lease controller unchanged. The new private adapter passes immutable tickets to the [ledger mirror](OFFLINE-CANARY-LEDGER.md) first. It stages a shadow of **those same authenticated fixture tickets** only to obtain opaque occurrence/revision/context bindings. It does not infer trust from a label, a raw payload, the terminal, or native pending permissions. The renderer gets labels only after snapshot, ordered catchup and current Ready; a gap, swap, rewind, expired marker or disconnect withholds counts, lists and drafts. The original issued marker bounds even a later empty display. After the final SQLite head lookup the UI samples monotonic time again and confirms the same session, lease and marker before showing data or committing a staged draft.
- A tiny fixture policy separately represents the two pre-enrolled local test viewers. Each connection needs an explicitly fresh one-use ledger admission for the selected scope and exact live producer generation. Draft identity is stable across a new connection to the same binding, not across viewer/owner/launch/writer/context/occurrence changes. The renderer's local memory stages and commits drafts only after a final current-view check; there is no draft transmission, SQLite write, attachment, or approval route from keyboard input. The storage disappears on exit; history previously copied or printed cannot be recalled.
- The test for two scopes shows that a loss in one does not suppress the other when deliberately switched and freshly authorized. This is a single local SQLite fixture and one visible scope at a time, **not** multi-host failover, a production registry, agent-workflow scheduling, or action authorization.
- A real canary still needs an independently authenticated operator presence and committed Pi launch identity in the installed Paseo transport, verified scope/owner provenance and complete recovery/rewind fencing. The current public team fork and pinned upstream lack these SDK attestations. This proof uses local object identity and a single monotonic clock; it is not a transport/auth deployment, does not import native permissions, and does not change the operator's current questions workflow.
