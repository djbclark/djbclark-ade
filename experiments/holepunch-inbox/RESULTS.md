# Holepunch inbox pilot: acceptance evidence

**Executive summary.** An ordinary message can stay safely queued while the receiving process is off, then catch up without appearing twice. Two independent Node processes proved the inbox and receipt semantics over real Holepunch Noise streams and real Corestore/Hypercore replication, using an explicitly selected loopback TCP fixture. The Hyperswarm/DHT path is not yet accepted. Nothing is connected to live ADE or authorized to run an agent action.

| Path | Result |
| --- | --- |
| Default private Hyperswarm | The managed cloud denies the `udx-native` network-interface watcher (`EPERM`) before the bootstrap emits readiness. A separate raw UDP loopback probe passed. |
| Explicit `loopback-udx` fixture | Private bootstrap and local spool passed with a static loopback interface view. Independent cross-peer catch-up did not complete in 10 or 30 seconds. No claim of actual DHT discovery or Hyperswarm delivery. |
| Explicit `loopback-noise` fixture | Independent CLI tests verified durable local queue; same-ID/body dedupe and conflicting body rejection; both directions across SIGKILL and restart with the same identities and pins; recorded versus explicitly processed; and one unpaired same-topic peer's inbox stayed empty. This is not a substitute for a security audit. |
| Loss of fixture rendezvous | An already-established Noise session still delivered and recorded new traffic after the loopback port registry process exited. This does not prove fresh discovery without rendezvous or delivery to a fully offline peer. |

## Reproduce

Use the pinned lockfile and Node 22 or newer. On the cloud test executor Node 24.22.3 was used.

    npm ci --ignore-scripts
    node acceptance.mjs . /tmp --transport loopback-noise

Run with no transport options to test the stock mode in an approved environment. Run the identical test logic there; a fallback test cannot silently turn a failed stock test green. The harness generates unique temp dirs and a random topic, and kills only the processes it started.

## Next evidence before changing ADE routing

1. On isolated, enrolled real hosts, verify stock Hyperswarm on LAN with the work hub off and no public bootstrap. Then measure real cross-network/NAT/relay behavior separately. Do not shut down a live host to simulate loss until unrelated workloads are accounted for and the operator has agreed to the test window.
2. Exercise actual two-host bidirectional stop/restart, hard loss after write, and recoverability when the two devices' online windows do not overlap and an authorized storage peer is available. SIGKILL with the same local filesystem is not evidence of power-loss survival or remote data recovery.
3. Prove pinned identity, scoped peer permissions, revocation, retention and bounded replay. For a representative NATS comparison measure delivery and replay latency as well as queue retention. Keep receiver recording, disposition and any external effect separate.
4. NATS remains the authority for roles, leases, claims, approvals and execution. This inbox has no effect path and proves no work transfer. Keep the repeatable ordinary-message test isolated until we have a real transport pass.

## Loopback UDP follow-up

Stock Hyperswarm on the managed cloud still fails the native interface watcher. The explicit loopback UDX adapter is not stock mode. The native HyperDHT/UDX sockets and encrypted streams are real; the adapter supplies a static loopback interface list.

The pinned upstream [HyperDHT example](https://github.com/holepunchto/hyperdht/blob/v6.37.0/examples/isolated-dht.mjs) creates a second persistent node before starting clients. A raw HyperDHT echo probe on this executor found no peer with one persistent node and passed with two and ten. A minimal two-node Hyperswarm topic control transferred bytes in both directions. The full ADE harness still timed out waiting for a recorded receipt with one, two or ten persistent nodes on its original topic-driven dial path.

For an already enrolled peer, the experiment now also attempts explicit dialing by its pinned public key via Hyperswarm `joinPeer`. With two persistent nodes and the explicit loopback UDX fixture, the unchanged acceptance harness passed four runs, three in a repeated set with a 14-second per-step deadline. With only one persistent node, the direct-dial control still timed out. The pass covers the same recorded and processed boundaries, duplicate handling, process restart, and established-session loss of rendezvous checks as before. It does not demonstrate that the earlier topic-dial path will succeed in this harness or prove why it timed out.

    npm ci --ignore-scripts
    ADE_PRIVATE_TEST_NODES=2 ADE_HOLEPUNCH_TEST_MS=14000 node acceptance.mjs . /tmp --transport loopback-udx

Only the private bootstrap process is configured by that node-count variable. It starts the nodes inside the same process, so terminating the bootstrap ends both. Both inbox peers were separate local processes. Cross-host UDP, stock interface startup, real NAT paths, and fresh connections after bootstrap loss remain untested by this follow-up. No production configuration is changed.
