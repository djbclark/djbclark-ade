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

## Non-blocking local regression

The focused keyboard suite also checks that an open draft does not gate another
scope's writes or withdrawals, and that the ledger continues to record changes
when no viewer is connected. The viewer must reconnect and resnapshot before
seeing those changes; an old marker does not restore the view. A local draft
neither resolves the question nor becomes an accepted answer. These checks use
the existing synthetic ledger and do not establish that a live provider will
continue executing its own work or that a real operator has authenticated.

## Fork source check for the next pilot

The [reviewed Fork 10 source](https://github.com/frdminc/paseo/tree/b0d57412df6123bbdc563ecf25fb623b40dca02f)
includes the public 0.19.2 fork candidate and its later packaging-only change.
This is not a check of the installed fleet. In that source:

- The [agent tool context](https://github.com/frdminc/paseo/blob/b0d57412df6123bbdc563ecf25fb623b40dca02f/packages/plugin/src/server/agent-tools.ts#L5-L9)
  and [dispatch](https://github.com/frdminc/paseo/blob/b0d57412df6123bbdc563ecf25fb623b40dca02f/packages/server/src/server/agent/agent-manager.ts#L1489-L1516)
  do not give the plugin an attestation of the calling, committed Pi launch.
- [Direct session admission](https://github.com/frdminc/paseo/blob/b0d57412df6123bbdc563ecf25fb623b40dca02f/packages/server/src/server/session-admission-auth.ts#L11-L31)
  yields an owner principal, and the [generic subscription dispatch](https://github.com/frdminc/paseo/blob/b0d57412df6123bbdc563ecf25fb623b40dca02f/packages/server/src/server/session.ts#L3207-L3215)
  does not deliver an independently verified operator principal to the plugin.
  [Generic plugin RPC](https://github.com/frdminc/paseo/blob/b0d57412df6123bbdc563ecf25fb623b40dca02f/packages/server/src/server/authorization/operation-permissions.ts#L160-L161)
  is not a read-only viewer grant.

The live pilot remains on hold. Before a real seat is involved, prove these
two contracts on a disposable build: a producer tied to one committed launch,
and a distinct operator principal with access only to this scoped feed.
Recheck both on reconnect and revocation. Do not grant daemon management to
view questions, infer operator identity from the client, or add an answer
route to this fixture.

### Disposable-build acceptance cases (planned, not run)

The [pinned reload contract](https://github.com/frdminc/paseo/blob/b0d57412df6123bbdc563ecf25fb623b40dca02f/public-docs/plugins/hooks.md#L601-L617) permits a new plugin handler during a running turn without reopening the provider. Record the handler generation and committed provider launch separately in the test harness.

1. With one synthetic Pi turn in flight and one verified synthetic row, reload only the plugin. Require either a row still bound to the independently verified original launch, or an unknown view while that binding is unverified. A refresh callback, a new plugin instance, or a matching agent ID is not evidence of a fresh launch.
2. Reopen Pi while retaining the stable agent ID. Require a new independently attested launch before any new row is visible. The earlier view and draft must not attach to the replacement occurrence, even if its label is identical.
3. Reconnect with the same SDK `clientId` but without renewed independent viewer authentication. Require no rows, count, or draft. The [SDK documents](https://paseo.sh/docs/sdk/reference) that ID for logs and subscriptions; it is not an operator grant. With fresh scoped authentication, require a new complete snapshot before paint.

### Executed subset: disposable daemon and reconnect staging

- The existing [daemon fixture](SCRATCH-DAEMON-PRODUCER.md) ran against upstream
  Paseo 0.19.1 with the synthetic provider, an empty home, and a loopback daemon.
  A client fetch preserved the provider object and the current fixture card.
  After cancel, a daemon reopen installed a distinct provider object under the
  same stable agent ID and the same persisted provider session ID. The old
  enrollment stayed unknown, even after the replacement recorded a new
  same-label occurrence. The replacement had no inherited draft. No permission
  was answered, and the test checked the daemon port closed on cleanup.
- The keyboard test now stops after each frame of the post-disconnect
  resnapshot. After a withdrawal, a fresh local viewer grant and staged data
  publish neither count, card, nor draft before the current Ready marker.
  The 70 focused ledger, keyboard, inbox and view-lease tests passed.
- These runs do not cover a Fork 11 plugin reload, a real Pi child, restored
  SDK listeners, or independent operator authentication over the wire.
  Keep those gates open. No installed daemon, live seat, or account was used.
