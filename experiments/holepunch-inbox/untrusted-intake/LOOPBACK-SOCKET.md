# Loopback TCP fixture: application limits versus transport buffers

This disposable test binds an ephemeral port on IPv4 `127.0.0.1` only. It
does not connect to real peers or agents, listen on another interface, use
NATS, run a classifier, or replace the normal Hypercore transport. The
authentication key and identities are synthetic fixtures supplied in process.
The server receives one framed envelope per connection (client write-half
close is required), returns one short enumerated disposition, and closes.
Authenticated framing and quarantine semantics are unchanged.

## What is bounded

* Non-cluster Node TCP admission has an explicit `maxConnections` and
  bounded listen backlog; a second active socket-set limit avoids queuing
  unbounded application handlers. A test with cap one checks an extra
  connection is dropped and a subsequent one can succeed once the stalled
  socket times out. This does not put a portable hard bound on transient
  kernel handshakes or queue allocation; backlog interpretation is OS-specific.
* The socket starts paused. In readable mode, the source never installs a
  flowing-mode data handler. It uses pull-based read slices, first capped by
  the remaining 21-byte header, then by the normal application chunk cap.
  The authenticated frame seam still owns per-read and total read deadlines,
  bounded chunk count/size, and the validated max body allocation. EOF is
  mandatory before forwarding to intake. Breaking the stream closes it and
  removes wait listeners; explicit fixture shutdown destroys active sockets,
  awaits handlers, and verifies a new local connection is refused.
* Oversized claims cannot trigger a proportional application allocation.
  One test splits a maximal uint32 length across TCP writes and measures
  exactly 21 application bytes pulled and zero body bytes allocated. Another
  puts surplus bytes behind the same header and measures the same boundary.

## Measured, not guaranteed

In three consecutive Linux/Node 24.22.3 runs, a synthetic sender offered
524,288 bytes. With the parser deliberately held, a Node high-water setting
of **512 bytes** yielded **65,536 bytes** in Node's readable buffer. Over
two successive snapshots it stopped draining further. At that point the
matching Linux receive queue reported **130,021 bytes** (optional
`/proc/net/tcp` sample of only the fixture socket; not asserted or printed
with addresses). After releasing the parser, the adapter pulled **21
bytes** and allocated **0 body bytes**. These numbers are observations of
one host and run shape, not portable limits. Node's high-water mark is not a
hard cap for bytes delivered by an individual native read, and the kernel
may receive much more before or while JS is paused. Sender-side buffering
and allocations also aren't controlled by this receiver. Deadline
enforcement assumes the event loop isn't blocked.

Do not deploy this fixture as a service. It adds evidence for the
application-owned pull/allocation boundary and backpressure, not total
system memory, robust multi-tenant admission, socket-level tuning, durable
wire replay protection, WAN security, or a safe replacement for the
existing whole-feed download API. In particular, the wire replay fence is
still in-memory and the storage deadline does not bound fsync.

Run everything (no dependencies):

```sh
node --test experiments/holepunch-inbox/untrusted-intake/*.test.mjs
```

Six new tests cover fragmented complete frames, short and tampered frames,
oversize before body allocation, a real read stall under a 512 KiB burst,
read timeout and concurrent admission, and full cleanup. The fixture
test's recording callback captures synthetic data in memory, not in a real
networked service. The existing intake tests cover strict decoding,
quarantine persistence, and enum+opaque-ID projection.
