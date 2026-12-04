# Operator inbox: local read-only terminal proof

**Executive summary.** Try a short, plain-English question queue without looking at code. Use the keyboard to go through questions one at a time or choose one from the list. A draft stays available when you return to the same authorized question. If the console can't verify what's current, it says **unknown**, not “no questions.” This proof uses two fictional question sets only. Live Paseo producer verification is still pending, and nothing can submit an answer or change agent work.

## Try it

From this directory, run `node operator-inbox-cli.mts` with Node 24 (or a recent Node with native TypeScript stripping). There is no build step, daemon, account, or network. Use fictional draft text. Control names are always printed, with no color-only state, mouse, code reading, or modal popup. Type the shortcut and press Enter:

| Key | What it does |
| --- | --- |
| `p` / `n` | Previous or next question, wrapping within the current set. |
| `l` then `1`–`8` | List the current set and open an available numbered question. `l` again returns to the card. |
| `d` | Type a one-line local draft. Enter edits it; `/cancel` leaves the original untouched. A blank line clears it. |
| `s` | Switch between Sample Tools and Sample Docs. |
| `r` | Request a new checked view. Start at the first card if there are questions. |
| `h` / `q` | Show fixture help or quit. |

Try `d`, enter a sample line, then `n`, `p`, `s`, `s`, `r`. Only the original card should restore it. `x` toggles the *sample* viewer's grant; `v` makes the sample inventory unverified or restores it. Both withhold questions, counts and drafts while unverified. `o` rotates the sample owner; this does not carry the former owner's draft. `e` retires the sample questions to show verified-empty, or adds newly identified occurrences. An idle card gives honest unknowns for agent activity, resources and ETA, not an empty fleet or measured resource alert. Other scopes always remain unknown to the displayed scope.

The 5-second view lease and 30-second sample occurrence bound deliberately demonstrate expiry. `r` obtains a fresh view when the underlying occurrence is still valid. Completed drafts survive same-binding reacquisition within this process. Uncommitted input is discarded on expiry rather than applied to another card; this is not yet a slow-input draft experience. Draft memory is bounded and clears at exit; terminal scrollback/transcripts can contain whatever was previously visible. The real terminal clears its current viewport on invalidation and exit; `--plain` or a pipe prints a transcript suitable for local testing. Keyboard and PTY behavior were tested; assistive technology behavior has not been measured.

## Boundary and what can be shared by clients

- TypeScript separates the terminal renderer and its keyboard adapter from the question-set controller. The controller takes only the existing local [version-1 view lease](SCRATCH-DAEMON-PRODUCER.md#scoped-view-lease-and-local-drafts), with independent synthetic viewer grants and two independent synthetic inventories. A lease revocation signal clears the UI without string parsing. Rendering and editing recheck the lease; entered text stays bound to the exact lease and selected opaque handle. Existing draft scope and authorization checks remain authoritative. No row identifiers or draft keys are displayed.
- The [SQLite receipt and conditional receiver](CONDITIONAL-RECEIVER.md) stays on the far side of the boundary. The terminal has no submit or effect route, does not write SQLite, and does not simulate a successful resolution or a running agent. The prior [Phase 0 browser fixture](../README.md) remains useful for testing browser controls and reload behavior; it is intentionally not the same security proof.
- Reuse typed navigation events and explicit unknown/empty/card/list states for additional clients. A focused Paseo screen could show the same brief card plus a secondary context view; the terminal's line-oriented keyboard controls, memory storage and time limits are not production UX defaults. Small-input clients need genuine lease reacquisition and an explicit rule for retaining interrupted edits under the same binding; they must not resurrect stale context. No watch, browser, mobile, glasses or screen-reader integration is claimed.

## Path to a reviewable live read-only console

1. Use the installed Paseo SDK only after verifying its supported API. The pinned 0.19.1 plugin source has [`addScreen` and `addSidebarHeaderItem`](https://github.com/getpaseo/paseo/blob/a9a803be528e84971cfd31ea960f9bd9c1ee2c6d/packages/plugin/src/client/contracts.ts#L241-L254). The SDK's [pending/timeline API](https://github.com/getpaseo/paseo/blob/a9a803be528e84971cfd31ea960f9bd9c1ee2c6d/packages/client/src/index.ts#L381-L424) provides reconnect, replacement, rewind and error signals, not an authenticated operator grant or a complete producer report. Treat these as invalidation/reconcile triggers. Don't put scope claims, question content or draft keys in screen URL params.
2. Prove a separately authorized producer and viewer, owner/session epoch and exact occurrence/revision/context, plus a complete inventory with a witnessed stream fence after reconnect. The pinned native scratch test still observes a manager retirement while the mock provider retains the request. Its console therefore correctly becomes **unknown**. A responsive client or mock known-empty view does not settle that disagreement. Keep the live producer pending until one enrolled scratch seat can pass the production-shaped read contract independently of a second unregistered seat.
3. Do not import, auto-answer, or enable the conditional receiver with the display. Durable issuer/viewer revocation, held versus independent work across restart, authenticated human intent and an exact receiver receipt/effect fence are separate review gates. A watch/resource alert needs its own fresh trusted observations and measurement coverage; do not use queue counts or guessed ETAs as a substitute.

## Tests

```sh
node --test operator-inbox.test.mts scratch-console-lease.test.cjs
python3 -B operator-inbox-tty.py
```

The PTY smoke drives the actual entry point, including expiry while the cursor is partway through an unfinished draft, an explicit recheck, list navigation in the scripted entry-point test, stable draft restoration and revocation. The broader scratch producer suite and the independent SQLite fixture remain unchanged in purpose. See [the scratch daemon proof](SCRATCH-DAEMON-PRODUCER.md#run) for exact pinned native loopback verification. No production seat, approval, or remote route is involved.
