# Conditional answer receiver: single local authority, synthetic only

**Executive summary.** The receiver checks the exact decision shown to a fixture human and commits the result once, in the same SQLite transaction as a harmless local test marker. It refuses an old display after owner/session or decision replacement. A status-only update does not alter the decision binding. This is not a native Paseo response adapter, an approval surface, or a proof of delivery or external execution.

## What the real API does not provide

At upstream Paseo v0.19.1, [the session handler](https://github.com/getpaseo/paseo/blob/v0.19.1/packages/server/src/server/session.ts#L6079-L6101) forwards agentId, requestId and the response. [The agent manager](https://github.com/getpaseo/paseo/blob/v0.19.1/packages/server/src/server/agent/agent-manager.ts#L5480-L5515) checks same-request in-flight state, calls the provider session, and then updates pending state and persists a snapshot. There is no application-specific compare-and-set for the exact displayed producer, occurrence, decision revision/digest and owner with session/epoch. Refresh-then-send, a signed card, and an in-flight guard cannot substitute for the receiver test. This fixture never invokes those methods or shares an X25519 key.

## Fixture transaction

1. Trusted test code installs an opaque human-source handle mapped to an explicit principal and host/producer/scope grant. Payload-supplied claims are not authority. No IDP, trusted browser gesture, live operator session or dynamic grant/revocation policy is implemented.
2. Bind host, producer, producer session, occurrence, revision, digest, owner, owner session/epoch, scope and expiry. The closed choice enum is synthetic. Status is a separate column, not part of the binding. Fixture replacement compares the exact previous binding and requires a pending occurrence; an owner or owner-session change must advance the owner epoch.
3. Under `BEGIN IMMEDIATE`, key submission receipts by principal and stable submission ID. The exact binding and choice are fingerprinted. A lost-response retry on the exact payload returns its original disposition; reusing a key with new input conflicts. A stale/expired/display mismatch or already-recorded question cannot create a second local marker.
4. Recheck the current binding and update pending state using the same transaction as the receipt and uniquely keyed `fixture_effects` marker. All three commit or roll back together. The marker is *only a SQLite row*, never a permit, workflow action, outbox, or external effect. The returned disposition is about this local receiver; it does not claim a downstream decision was delivered or an action ran.

Tests run concurrent SQLite connections, including contention between fixture replacement and submission, and a child process that commits, loses its reply via abrupt exit, and is retried in a different process. A synthetic receipt-write failure verifies rollback. The fixture requests FULL synchronous mode and is only evidence at one SQLite authority on local scratch storage. It does not test power loss, shared filesystem locking, remote partitions, storage rollback, lost authoritative data, durable cancellation/rebind policy beyond the fixture, or real auth. Time is injected by trusted test code; a live receiver would need its own trusted clock and production expiry rules.

The [central plan](../../../docs/central-questions-plan.md#c-minimal-architecture-and-durable-contracts) still requires a separate action identity, effect attempt/outcome evidence, durable admission, trusted recipient/read path and recovery. This single-marker fixture does not authorize multiple actions, transfer existing consent, settle held/uncertain work, or retrofit compare-and-set into native Paseo. No write endpoint, signing, network, credentials or deployment is included.

Run `python3 -B conditional-receiver.test.py -v` in this directory. Existing JavaScript fixtures remain independent.
