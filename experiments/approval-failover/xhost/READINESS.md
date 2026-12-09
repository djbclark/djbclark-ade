# Readiness note: cross-host approval failover (updated 2026-12-09)

**No cross-host PASS is claimed.** No external host was named, provisioned, contacted or faulted.
Production NATS, Paseo, credentials, routing, firewall, Tailscale and live seats were not touched.
`mac` and `bigmac` were not used. The loopback runner is unchanged.

## What passed locally (synthetic, one machine)

Command: `/Users/djbclark/ops/site-private-djbclark/bin/bgrun bin/pytest -q experiments/approval-failover/xhost/test_xhost.py experiments/approval-failover/xhost/test_xhost_components.py`.
Result on 2026-12-09: **114 passed**, 0 skipped, exit 0. This includes the full offline scenario adapter sequence, plus controller role-start/cleanup and partial-start rollback checks run on macOS using the API's Linux guard override; those are not procps/Linux evidence. The [earlier results](local-results.txt) list the 96 adapter tests.

- Manifest rules at `plan`/`provision`/`run`: loopback, public, DNS, unspecified, CGNAT, shared address/failure domain (IPv6 spellings normalized), Mac-like host names (including the witness), production ports, port range, shared listeners, public bootstrap, non-fixture NATS subject/stream/production reference, nested or non-normalized store paths, inline secret-shaped keys, missing listener pins, placeholders, approval window (expired, future, reversed, too long), witness not independent, unpinned or identical peers, firewall/Tailscale fault methods.
- Preflight: offline exit codes; authenticated `etcd` argv rendering (https only, client and peer cert auth); `--online` refused without an approved, unexpired, error-free manifest and a repeated fixture id (no network touched in that test); listener and pin probes via fakes; owned-process records (pid, start time, command, fixture id in the command; reused or foreign pid refused; 0600 files).
- Adapter against an in-memory linearizable store: duplicate and reordered delivery over both routes gives one commit, one sink effect and one receipt; a different answer, effect id or decision revision for a committed id is a conflict and never reaches the sink; two ids cannot share an effect id; no quorum fails closed and recovers; a lost approval reply is `commit-unknown`, then reconciled by the original id; a lost sink reply is retried with the same effect id and returns the original receipt; a lost receipt write leaves "applied, unrecorded" and later records once; missing, stale, future-dated or wrong-fixture witness gives no authority; revoked epoch is `stale`; a whole-store restore behind the witness is `quarantined` for commit and execute; a rollback never turns into "not committed".
- The mutual-TLS client against a throwaway in-process fake gateway on 127.0.0.1: reads and compare-and-set work with the pinned certificate. Wrong pins, refused connections, error responses, and client-certificate requirements are handled. The client can retry the same compare-and-set after a timeout because it writes the keys it compares. A lower revision or a changed or missing cluster ID raises and latches the guard, which persists across restart when configured.
- A mutation check (removing each safeguard in turn) failed at least one test for every safeguard but one. The survivor is the redundant execute-time effect comparison, which is also enforced earlier by reconcile.
- Offline components: the scenario driver stops on failed stock discovery and invokes cleanup. Generated fixture certificates support strict TLS verification. The pinned remote sink kept one effect and one receipt after an induced lost reply, the TCP tunnel rejected a wrong pin, and the UDP relay refused an unenrolled source socket. Transport tests used temporary loopback listeners. The witness rejected a restored ledger with a higher revision and lower counters. Capture tests parsed synthetic packet metadata and exported counts.
- The offline role adapter now drives all `run_actions` scenarios against the real ledger, witness writer, and SQLite sink with in-memory voters. The complete synthetic sequence covers duplicate delivery, modeled NATS/peer cuts, isolated-voter no-quorum, lost sink and approval replies, revocation, stale-worker rejection, restore quarantine, and adapter cleanup. Link/process/host-baseline observations in this adapter are modeled values, not host evidence.

## Gate 1 local Linux process lifecycle (2026-12-09)

One ephemeral Apple Linux container passed the controller lifecycle probe using pinned image `cfengine-build:u24` (`sha256:5855de024597f2b7bf2e8d2dc96083975aae95c5a9af5e8c649fb99a0b73697b`). It ran with `--network none`, read-only root, a private `/var/tmp` tmpfs and read-only mounts for project source and the temporary probe. No live Paseo or host state was mounted. Linux `procps-ng 4.0.4` confirmed the owned role process start-time and command handle; cleanup stopped that process, closed its registered port, and removed only the fixture root. A same-UID bystander retained its PID, start time and command, and an unrelated decoy listener remained open. The ephemeral container was removed after exit.

This verifies local Linux process-handle and fixture-cleanup behavior only. The host service/route/firewall baseline was not observed, scenario role protocols were not run, and no cross-host result is claimed. The first container attempt failed during source transfer before Python started; this later authorized run completed the focused lifecycle check.

## Independent review

Read-only `adversary` review of the first tree returned BLOCK with 2 high, 8 medium and 13 low
findings (effect id taken from the envelope, decision revision unbound, unknown reported as
"not committed", unlatched rollback guard, future-dated witness, optional witness fields,
writes pinned to the first endpoint, unpinned NATS/sink listeners, a vacuous network guard,
and others). All highs and mediums were fixed or stated as limits below; most lows were
fixed. A second review of commit c5807541 returned BLOCK on two mediums (no commit counter in the witness, so a bumped-revision restore could replace an un-receipted commit; writes did not fail over past a hung endpoint). Both are fixed in the next commit, along with: only pending items commit, a receipted decision never calls the sink again, malformed gateway responses are unknown rather than crashes, shared certificate pins/identities/peer keys are refused. Still open (documented): the guard's persistence is opt-in and its latch is not multi-process safe; online pin probes present no client certificate; no etcd identity restriction in the rendered argv.

The offline component review of `513831cc` blocked on three medium findings.
The follow-up closes active tunnel streams before waiting for listener shutdown,
checks each action's required observations before proceeding, and binds link
ports and capture segments to the owner-approved topology. The next review
found a cancellation race in tunnel shutdown. The regression test now covers
a cut while a connection handler is already unwinding.

## Unproven (do not read any of this as a pass)

1. Stock cross-host Hyperswarm discovery over a private network, NAT/WAN traversal, and the interface watcher on real hosts (the sandbox blocked it: `../stock-control.txt`).
2. Real network partitions, real link-loss observation, and restore from real VM snapshots or whole-quorum rollback on real disks.
3. Real etcd behind the TLS client with `--client-cert-auth`, real JetStream with per-fixture credentials, and the real peer fixture in a cross-host mode. Only a modelled gateway was used.
4. Operator authentication and signer custody: the envelope identity fields are unauthenticated strings; a signed output is recorded as `provenance_verified: false` and is never approval. This canary can only measure delivery and ledger behavior until a signature check against a pinned key exists.
5. A restore to a point newer than the last witness checkpoint can evade the checkpoint comparison. The observer-side writer advances the checkpoint when invoked. The host controller must call it after each ledger change and deliver the updated checkpoint to readers through a protected path. The checkpoint JSON has no standalone signature.
6. The rendered etcd command restricts membership to certificates from the fixture CA only (use a CA created for this fixture alone); it does not enforce `tls.client_identity`, and one certificate per host serves as both server and client certificate. Verify the etcd 3.7.4 identity-restriction flags and use separate server and client certificates before any run.
7. The scenario driver uses an injected controller. Binding the role actions to approved host processes, validating the generated NATS configuration with the pinned server, routing UDX and etcd through fixture links, and running packet capture with per-host grants remain open. See [the plan](XHOST-PLAN.md#viii-offline-entry-points-and-remaining-integration).
8. The Linux process-handle path was exercised with `procps-ng 4.0.4` in the Gate 1 local container probe above. This does not verify PID-reuse behavior across a real long-running host deployment.
9. Live controller integration remains open: role protocol clients for etcd/NATS/peer/sink, stock peer setup, real link cuts, voter/sink snapshots, and host service/rule/route baseline evidence are unimplemented. The offline adapter is synthetic only. Cleanup reports the host baseline as `not_observed`; neither the offline scenario pass nor the local process-lifecycle probe is a complete Gate 1 live scenario pass.

## Approval needed before any three-host run

See [the approval list](XHOST-PLAN.md#ix-approval-needed-from-daniel-before-any-three-host-run) for the disposable hosts and witness, owners, routes, ports, access, capture grants, artifact pins, runtime cap and approval window. The run requires a separate authorization.
