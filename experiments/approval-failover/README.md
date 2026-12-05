# ADE approval failover: isolated proof
December 5, 2026. Synthetic approvals, independent etcd processes on one computer.
No production or test Paseo seats, no live ADE, no NATS or Holepunch service,
no credentials, and no external effects. All listeners and peer URLs are loopback.

## Run
Use Python 3.10+ and the official Linux AMD64 etcd 3.7.4 executable next to
proof.py. Verify the official release tarball before extracting it.
https://github.com/etcd-io/etcd/releases/tag/v3.7.4
Archive SHA-256 a0d47d07d081c12611fe69dc81a16ae8dd758401c0fe3a83d508823a1dac558e.
Run: python3 proof.py. Temporary member data is removed on exit; each
child is stopped and reaped. No binary is included in this archive.

## What it tests
- A linearizable compare-and-set on approval revision and policy revision,
  with an inert effect marker written atomically with the accepted decision.
- Concurrent duplicate across two synthetic delivery routes, then retries
  after SIGKILL of the leader. Compare the actual effect-marker revision.
- A second decision committed on the two remaining members.
- A stale approval cannot commit after revocation.
- A surviving voter can read local cached state but cannot accept without
  quorum; after recovery, reconcile the ambiguous reply and do not reapply.
- Separate two-member cluster: normal commits with both, no new commit
  with one missing. This is not three voters on two physical hosts.

The route labels are test inputs, not live NATS/Holepunch traffic or identity
proof. These are process crashes, not actual host/network partitions or
independent disk rollback. The effect marker is a stand-in for an outbox;
external effects still need fencing and business-level idempotency or an
equivalent atomic sink. A timeout is unknown, not denied. Do not issue an
opposite decision or a new effect ID on retry. Authenticated operator, agent
identity, policy freshness, and rollback witness remain separate obligations.

## Suggested integration
Keep NATS for current messaging. Pilot a peer standby or shadow route for
delivery, using the same versioned message/decision IDs and one approval
authority. A three-voter authority must span three independent failure
domains; putting a deciding witness on one of the two agent machines doesn't
tolerate either machine failing. With no quorum, provide status and drafts,
but hold approvals. A real two-transport canary should exercise actual
packet loss/partition, durable inbox/outbox reconciliation, and stale owner
and rollback fencing before any live permission events.

### Next gate: three-host canary, not a production rollout

Track this under [ADE #1284](https://github.com/djbclark/djbclark-ade/issues/1284).
Use three independently stoppable test hosts and isolated NATS and peer routes.
The app sees synthetic decisions only. No live seats, approvals, or broker
configuration. The consensus implementation in this test is a lab choice,
not a recommendation to add etcd to the live fleet.

| Injected condition | Required observation |
| --- | --- |
| Lose either agent host or its primary transport | The majority still commits; the peer route can deliver the same logical decision. |
| Duplicate or reorder delivery across both routes | One decision receipt and one execution at an idempotent test sink. |
| Cut links so only a minority is reachable | Status and drafts can remain available; the minority cannot confirm an approval. |
| Reconnect after dropping the commit response | Query the existing decision ID and reconcile; do not mint a new effect. |
| Rotate owner epoch or restore a stale disk image | Neither stale authority nor the older pending item can release a new effect. |

Record exact artifact and configuration revisions and separately report
accepted, durably queued, and applied. Require an independent review of
operator authentication, signer boundaries, and sink fencing before enabling
any real approvals.
