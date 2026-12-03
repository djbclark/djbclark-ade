# Offline Holepunch ordinary-message inbox pilot

This is a two-peer CLI fixture for ordinary, synthetic text messages, not an
ADE integration. It does not connect to a live broker, agent, relay service,
or host network; it does not read credentials, run a prompt or command, or
decide that an agent performed work. Use two fresh disposable store directories
and a fresh random 32-byte topic for each run. Requires Node 22+ and locked npm
dependencies:

```sh
npm ci --ignore-scripts --no-audit --no-fund
node bootstrap.mjs --transport loopback-noise
```

The bootstrap emits one JSON line
`{"event":"ready","bootstrap":"127.0.0.1:PORT"}`. Start two peers with the same
local address and topic, and different stores:

```sh
node peer.mjs --transport loopback-noise --store /tmp/pilot-A \
  --bootstrap 127.0.0.1:PORT --topic 64_HEX_DIGITS
node peer.mjs --transport loopback-noise --store /tmp/pilot-B \
  --bootstrap 127.0.0.1:PORT --topic 64_HEX_DIGITS
```

Each peer emits its `{"event":"ready","peerKey":"…","feedKey":"…"}`.
Verify the two peer/feed-key tuples out of band. On **each** peer send a
`pair` command naming the other peer's keys. The pair and topic are persisted
and cannot be replaced through the CLI. Follow with newline-delimited JSON on
stdin. Replies on stdout echo `requestId` and contain `ok`; errors return an
`error` string. Use `stop` to close a peer, and SIGINT or SIGTERM for bootstrap.

| Operation | Fields | Result |
| --- | --- | --- |
| `pair` | `peerKey`, `feedKey` (64 hex each) | Permanently pin one peer and its writer feed |
| `send` | `id` (1–128 UTF-8 bytes), `body` (0–16 KiB UTF-8) | Local status or existing status for identical retry |
| `inbox` | none | `messages: [{id,body,status}]` with `recorded` or `processed` |
| `outbox` | none | Same shape, also allows `local` |
| `processed` | `id` of a recorded inbound message | Append an explicit fixture disposition; no execution |
| `stop` | none | Success reply, then stop |

Example: `{"requestId":2,"op":"send","id":"demo-1","body":"synthetic text"}`.
An ID belongs to its sending writer; the opposite writer may independently use
the same ID. Same ID and same string is idempotent across restarts; different
text conflicts. A sender is `local` until it verifies a `recorded` row from
the pinned receiver's Hypercore feed with the right destination, ID and text
digest. The receiver appends that signed row to its local log before exposing
the inbox item. `processed` requires a later matching signed row and means
only that the fixture's explicit `processed` command ran. Hypercore/RocksDB
handles disk persistence; the fixture asks RocksDB to sync its write-ahead log.
Feed rows are versioned; malformed or incorrectly addressed remote rows are
not applied. No retention or store-size policy is implemented.

## Transport boundaries

- **`hyperswarm` (default):** actual Hyperswarm and native UDX via a private
  HyperDHT bootstrap with no public peers/default bootstrap nodes. Explicit
  IPv4 loopback binds and endpoint guards. The native host-interface watcher
  gets `EPERM` at startup in the managed cloud sandbox.
- **`loopback-udx`:** same actual Hyperswarm/HyperDHT/native UDP, with an
  explicitly synthetic static loopback interface view supplied through the
  DHT's UDX option instead of watching host interfaces. Cloud bootstrap/peer
  start and local spool passed; tested peers did not discover/connect within
  the bounded observation window. This is **not** an end-to-end Hyperswarm
  success.
- **`loopback-noise`:** deterministic fixture alternative. Uses local Node
  TCP plus Holepunch Noise for the pinned peer connection, and the same signed
  Corestore/Hypercore feeds. A private TCP rendezvous stores only public-key
  port hints; it does not relay messages or attest to the hints. A wrong or
  stale hint can prevent progress but cannot make the fixture replicate to an
  unpinned peer. No DHT is used in this mode. Both ends still authenticate
  the remote key before sharing only the two enrolled feeds. This proves
  authenticated signed-log behavior, **not** DHT discovery, WAN traversal,
  or delivery on a live ADE installation.
