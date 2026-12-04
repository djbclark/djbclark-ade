# ADE-owned question ledger: offline snapshot proof

**Executive summary.** A local SQLite fixture checks that the operator has the complete current scope before showing a question or saying the list is empty. A question withdrawn while the view is catching up does not appear. Loss, revocation, expiry or authority change shows **unknown**, not empty. No answer, approval, provider call or workflow effect is possible.

## What is tested

- SQLite atomically stores synthetic rows and withdrawals with per-scope journal mutations, retry binding and retained tombstones. There are hard fixture limits of eight pending rows and 64 journal entries; see availability limits below. A new writer/producer epoch quarantines old records and fences old launches, receipts and reads; records are not erased.
- Synthetic object-identity capabilities separate the producer and viewer, do not cross scopes, and are not actual credentials. Viewer admission is single-use, is issued only for a witnessed producer and is pinned to that exact owner, launch and writer. It must be opened and started before its original five-second monotonic deadline. An unavailable, expired, or superseded grant requires an explicit fresh grant. A successful admission does not itself prove a complete usable inventory. Scope authenticity is independent of JSON: copied bytes, a forged port, old tickets, and caller-provided cursors cannot open a view. An unused expired or revoked admission cannot establish a view, and revocation also invalidates an existing connection.
- In a single SQLite read transaction, confirm complete pending and retired state against the journal and capture a snapshot at S. Then read a complete ordered catchup through the committed H and issue Ready(H). No first view until the snapshot, contiguous deltas and marker agree; no partial later batch renders before its watermark. A dropped final delta is visible as a gap when the next mark arrives. This in-process proof also compares the applied head to the SQLite head at acceptance and view boundaries so an already-superseded marker or concurrent revoke cannot paint. A future asynchronous view must describe what was verified through its watermark and enforce expiry/invalidation; it cannot promise instantaneous unseen remote changes.
- Strict canonical JSON and field/type/revision checks with a 4 KiB frame cap, 8-row limit, and bounded replay. Output is either unknown or generic categories for one authorized scope. Real question text, identity labels, paths, draft text, decision effects and retry keys are not exported. The five-second view deadline is separate from occurrence expiry, and neither stale evidence nor the absence of events extends it.
- The [keyboard proof](OPERATOR-INBOX-PROOF.md) remains separate; no TUI wiring, browser, server, native permission adapter or remote launch is added. A later adapter must recheck the approved view at paint, clear on invalidation, and keep drafts bound to the exact authorized occurrence. Previously copied terminal output cannot be retracted.

## Run

From this directory, with Node 24 and its built-in SQLite:

```sh
node --test canary-ledger.test.mts
```

Tests use deterministic clocks, process-local synthetic roles, temporary SQLite where needed, and no account/network/plugin. They cover actual transaction rollback, corrupt retained rows/journal, initial unknown and authoritative empty, ordering/expiry, loss, actor isolation, retirement, stale-batch recheck, old-grant rejection after 30 minutes, owner/writer replacement and deadline/revocation races before open, privacy and restarts.

## Live boundary, checked in source

The published [team fork `dc9b900d8ff17df7999d6390fe42f9e98df47b59`](https://github.com/frdminc/paseo/tree/dc9b900d8ff17df7999d6390fe42f9e98df47b59) has the same gaps as pinned upstream 0.19.1. [Plugin RPC context](https://github.com/frdminc/paseo/blob/dc9b900d8ff17df7999d6390fe42f9e98df47b59/packages/plugin/src/server/contracts.ts#L12-L25) provides no verified operator, and [direct admission](https://github.com/frdminc/paseo/blob/dc9b900d8ff17df7999d6390fe42f9e98df47b59/packages/server/src/server/session-admission-auth.ts#L11-L30) collapses credentials to the generic owner. [Tool context](https://github.com/frdminc/paseo/blob/dc9b900d8ff17df7999d6390fe42f9e98df47b59/packages/plugin/src/server/agent-tools.ts#L5-L8) and [Pi's agent-tool route](https://github.com/frdminc/paseo/blob/dc9b900d8ff17df7999d6390fe42f9e98df47b59/packages/server/src/server/bootstrap.ts#L1695-L1757) do not attest the committed Pi launch. This is public source evidence, not installed-build verification.

Before any live canary: prove scoped and separately authenticated operator and producer identities on the existing Paseo runtime (not daemon management), use authenticated disconnect/expiry signals with independent clocks, validate source coverage after restart/restore with a trusted non-rollbackable witness, then review the exact artifact. The process-local fixture does not solve those. Native permissions, effects, and operator workflow changes remain out of scope.
