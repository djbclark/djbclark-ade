# Untrusted ordinary-inbox intake, scratch contract only

This Node 22+ experiment is deliberately **not** invoked by `peer.mjs`, and is
not installed, networked, or connected to an agent. The current signed-feed
pilot calls `remote.download` for the whole feed and its normal inbox CLI can
return raw text. Putting this module after either step would not make that
transport suitable for untrusted peers. NATS remains the authority for claims,
approvals, leases, and effects. This module can grant none of them.

## Trusted receiver contract

A future transport component must authenticate the peer first, provide a
locally assigned peer namespace (not a sender-supplied name), reject replayed
transport metadata, and pass **one** bounded message to a dedicated broker:

* Wire format: four-byte unsigned big-endian payload length, followed by one
  strict UTF-8 JSON object in exactly this key order, with no trailing bytes:
  `{"v":1,"id":"synthetic-1","kind":"question","body":"synthetic text"}`.
  JSON must round-trip byte for byte through the canonical serializer. Extra
  fields, duplicate keys, alternate encodings, wrong kind or version, invalid
  UTF-8, unpaired surrogates, and empty bodies are rejected before any record.
  IDs are 1–64 ASCII letters, digits, underscores or hyphens. Allowed kinds
  are `status` and `question`; neither asserts truth or permission.
* `collectFrame(chunks, limit)` is an optional one-envelope collector.
  It bounds its own allocation, stops on an excessive declared size, and
  rejects trailing, truncated and oversize chunks. The underlying transport
  still owns how it allocates chunks, sets read/handshake deadlines, and caps
  peer connections; do not feed it an already downloaded unbounded stream.
* `record(verifiedPeer, frame)` acknowledges only after writing to the
  quarantine. It returns `{state:"recorded", receipt: opaqueUUID}`.
  Identical sender/ID/body retries return the same receipt. A different
  kind or body at the same verified namespace and ID marks a sticky conflict
  and holds future release. Previously issued projections are not revoked.
* `review(verifiedPeer, id)` is **broker-only**, not an agent tool or
  lookup service. It either returns `{state:"held"}` or
  `{state:"released", projection:{v:1,item:opaqueUUID,kind}}`.
  Only the inner projection may be sent to an agent. No raw body, peer
  identity, source identifier, reason text, URL, privileges, capability
  token, or retrieval method is included. The UUID is a random dedupe
  label, not an action token. A result can replay the same projection;
  a downstream consumer must dedupe by that UUID or use its own durable
  delivery queue. There is no exactly-once effect guarantee.

## Policy and storage

The default deterministic rules-only mode can project the two allowed kinds,
nothing else; it does **not** assess the safety or meaning of raw text. Optional
classifier mode additionally requires a trusted local classifier callback.
It takes frozen `{kind, text, epoch, signal}` and must return exactly
`{verdict:"allow", kind, confidenceBps, epoch}` with matching kind and epoch
and a sufficient integer basis-point confidence. An extra key, denial,
exception, timeout, conflicting kind, obsolete policy or low confidence
holds. No freeform text or score crosses the projection boundary. Keep an
epoch fixed only while rules and classifier implementation are unchanged.
Epoch, mode, threshold and timeout are bound to the record's policy.
Timeout triggers abort and prevents overlapping classifier calls while
an uncooperative callback remains pending. **This callback is trusted code
in this process, not a sandbox or a built-in transport.** Do not inject a
hosted provider. A real adapter must enforce loopback/network isolation,
bounded inference, minimal credentials and termination outside this JS
library before handing it raw text.

Use a private dedicated local directory, with an owned private parent and
**one exclusive broker process/instance**. File permissions are 0600, the
store directory requires no group/other access; the owner can read quarantine
plaintext. The module uses a same-directory atomic replacement with file and
directory fsync and an initial parent fsync; a new instance removes only
recognized interrupted-write temporary names on open. It rejects group/world
accessible and corrupt records, bounds individual frames and record count,
and rejects simultaneous operations rather than queueing them. The count cap
is persistent but not per-peer; there is no automatic eviction (full means
reject new material until the operator safely handles retention), encryption,
full audit trail, transport throttling, cross-process lock, independent crash
or power-loss proof, or adversarial filesystem qualification. Keep agents at
a different OS privilege boundary from the store. Do not use on a shared
or remote filesystem or as a production service.

## Local tests

From the repository root (no npm install or services needed):

```sh
node --test experiments/holepunch-inbox/untrusted-intake/intake.test.mjs
```

All fixtures are synthetic. Positive/negative cases cover exact framing,
durable record/release distinction and reopen behavior, privacy of the
projection, peer scoping, conflicting replay, restrictive classifier
decisions and timeouts, stale policy, bounded concurrency, capacity,
orphan cleanup, file permissions and corrupted records. They do not exercise
the real Holepunch path or prove classifier quality.
