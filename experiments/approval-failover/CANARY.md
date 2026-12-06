# Three-host approval failover canary

**Prepared, not run.** Scope: synthetic decisions over isolated real NATS and
Holepunch paths into one test ledger. Production NATS routing, Paseo, live
seats, and the Macs stay untouched. No host has been reserved or approved.
Use three independently stoppable, disposable hosts or VMs in separate
failure domains for the eventual rehearsal.

## Topology and preflight

| Role | Host A | Host B | Host C |
| --- | --- | --- | --- |
| Durable authority | voter A | voter B | voter C |
| Enrolled peer path | sender + seed A | receiver + seed B | no agent identity |
| Isolated NATS | test ingress/broker | durable consumer | test client/observer |
| Synthetic effect | no sink | executor | idempotent sink |
| Rollback witness | none | none | **not** in its VM snapshots |

An independently retained witness sits outside the three VM snapshots; it
is not a fourth voter and does not act on grants. For the canary it may
be an observer-controlled durable checkpoint pinned out of band. Preserve
its current epoch and receipt high-water outside any restored test disk.
Peer-only after NATS loss is a delivery test, not authority migration.

Before provisioning, record host owners, allowed private routes and ports,
maximum runtime, each artifact digest, endpoint pins, exclusive data
directories, preflight packet captures, and cleanup ownership. Use only a
private test network or explicit allowlist with per-fixture auth; no public
listeners, live credentials, production subject names, or default/public
peer bootstrap. Lease the test resources only for the test window. Refuse
a shared failure domain, a preexisting listener/store, or a non-test process
target. Scope faults to fixture processes or test links, not the service
host firewall or Tailscale. Decide before starting whether standalone nodes
or an authenticated disposable proxy will supply test link cuts. Capture
which links actually dropped rather than inferring it from an app timeout.

The local fixture deliberately rejects nonloopback addresses. The next
implementation step is a separate, explicitly allowlisted cross-host
adapter with independent review. First prove stock native peer discovery
and a harmless recorded receipt over the private network. If host
capabilities block stock Hyperswarm, stop this gate; a loopback shim cannot
qualify it. Pin the real operator, agent identity, recipient, decision
revision and effect ID. Keep signer custody and witness credentials out
of the ordinary input worker.

## Fault sequence and pass conditions

1. Start all three voters and wait for a linearizable test read/write and a
   stable leader. Establish both transport paths. Send identical signed
   synthetic envelopes over both; deliver out of order. Require one
   approval receipt and one sink apply, not one receipt per transport.
2. Stop the JetStream route and the current authority leader while keeping
   two voters reachable. Deliver a fresh decision via the peer route; it
   must commit on the majority. Recover JetStream and redeliver the same ID.
   Then stop the peer route, commit a distinct decision over NATS, restart
   the peer, and observe real replicated catch-up without a second effect.
3. Isolate one voter without killing its client listener. The isolated
   side may show cached status and drafts but must not return a confirmed
   approval or call the sink. The majority must commit independently.
   On reconnect, reconcile an unknown reply by querying the original ID.
4. Lose the sink reply **after** the separate sink durably applies and
   **before** the executor records the receipt. Restart the executor and
   replay the same effect ID. Return the original receipt and count one
   committed synthetic effect. To test the approval reply boundary
   separately, drop approval acknowledgement before the client observes it.
5. Commit a revocation and receipt. Restore one stale worker first;
   verify it cannot authorize at its old epoch. Separately restore the
   whole quorum to a snapshot from before revocation/receipt. Require the
   independent witness to quarantine it until explicitly reconciled.
   Bumping a store revision helps invalidate caches but does not recover
   rows absent from the restored snapshot.
6. Stop only owned processes, remove only fixture stores/credentials, and
   verify network rules and surrounding services are unchanged.

Report for each case the exact build and authorized host roles, fault
duration, accepted/durably queued/applied states, effect count, and elapsed
recovery time. If signer or witness evidence is missing, mark it unproved
rather than counting ordinary delivery as approval failover. Require an
independent review before any future use with real permissions.
