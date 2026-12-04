# Authenticated bounded frame seam, synthetic only

Nothing in this directory opens a socket or connects to Holepunch, Hypercore,
NATS, a model, or an agent. This is an additive adapter around the sibling
quarantine prototype. The original whole-feed download and raw-text CLI stay
unwired. Authentication here is a symmetric HMAC fixture, **not** transport
enrollment, message authority, permissions, lease, or effect.

## Wire and budgets

One finite async source carries one envelope: network-order version byte
`1`, four-byte declared body length, 16-byte issuer-scoped nonce, the body
(the existing inner intake frame), then a 32-byte HMAC-SHA-256. The MAC
covers the complete fixed header and every unchanged body byte, plus a
versioned domain and the local issuer binding. No issuer name is accepted
from the payload. A trusted embedding transport passes a registered issuer
and an async-generator factory receiving an abort signal. The broker
requires an exact end-of-envelope after the tag; an endless or multiplexed
stream is not this interface.

The parser only allocates fixed 21/32-byte buffers before a complete valid
header. It rejects an oversized claim before allocating the body or pulling
another chunk. The validated exact length bounds the body allocation.
Per-chunk bytes, chunk count, per-read deadline, whole-read deadline, and
concurrent admissions are separately capped. A receive occupies a slot even
when an uncooperative pending read/close has been canceled but not settled.
This favors refusing work over admitting more orphaned reads. In this
prototype, the whole-read deadline covers framing, not durable intake fsync.

Those are **application-owned** bounds. An OS socket, stream high-water mark,
transport TLS/framing library, or the producer itself can buffer data before
the seam receives its first chunk. The test verifies this code doesn't ask for
or allocate the oversized body, not that any hypothetical transport makes
zero allocations. A real adapter still needs socket/backpressure admission,
timeouts/connection closure, benchmarking under overlapping sources, and
key provisioning. The callback and buffer allocator are trusted local
embedding hooks, not an isolation boundary; synchronous blocking code
inside the process cannot be interrupted by a JS timer.

## Replay and projection

A bounded issuer+nonce fence rejects a verified duplicate envelope before
calling quarantine or parsing its inner message. It reserves synchronously
and never evicts. Intake failure consumes the nonce; a retry needs a fresh
authenticated envelope and the same application message ID. The existing
durable quarantine independently deduplicates that ID per issuer, including
across restart. The **wire nonce fence itself resets on restart**. Do not
claim cross-process replay protection, resumption or persistence here.
Production would require key/session rotation or a durable upstream fence
whose retention matches the threat model, per-issuer quotas, and its own
safe behavior when full.

The seam returns a recorded broker receipt only. A separate broker review
returns an agent-facing projection with just a version, random opaque item
ID and enumerated kind. No raw text, issuer, tag, nonce, source ID, confidence,
or retrieval/effect authorization is emitted into the projection. No result
asserts contents are true or permitted.

Run both test sets from repository root:

```sh
node --test experiments/holepunch-inbox/untrusted-intake/*.test.mjs
```

Fixtures exercise the oversized length before body pull or allocation,
chunk and timeout limits, concurrent admission with a noncooperative source,
issuer/header/body/tag substitution, truncation/trailing bytes, in-process
nonce fence saturation, durable record retries and raw/provenance exclusion.
No live transport or cryptographic key is involved.
