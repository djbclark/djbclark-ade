# Synthetic per-agent Ed25519 continuity fixture

Loopback transport authentication identifies a pinned Noise peer, not an
individual agent on that peer. This separate, no-network fixture checks
whether the same owner-enrolled *agent key* is present after reconnect. It
does not wire the inbox, grant trust, verify the agent's current software, or
authorize an approval or effect. It requires no packages or credentials.

```sh
node --test continuity.test.mjs
```

## Protocol seam

- The receiver's trusted controller injects separate administrative
  capabilities. The owner enrolls an opaque stable agent ID and pins one
  distinct Ed25519 SPKI fingerprint (SHA-256 of canonical DER). Display names
  may collide. Display name, human-readable `Ref:`, Noise identity and
  application ID are not substitute agent identifiers or trust anchors.
- The receiver's trusted transport adapter supplies the channel binding after
  handshake and opens an opaque local session handle. New connections get a
  fresh session ID and nonce. A typed, domain-separated signature input binds
  receiver, session, channel, agent, key epoch, pin, one-use nonce and bounded
  issue/expiry values. The signature is raw Ed25519; standardized public key
  encoding is used here to avoid inventing a cryptographic key format. This
  fixture defines no external exchange or OpenPGP requirement.
- The receiver uses its own stored challenge and expected session, never
  fields echoed by the client. A challenge is consumed before verifying on its
  correct session; another session cannot use or consume it. A failed or
  expired attempt needs a fresh challenge. One active proven session per
  agent is allowed; another agent sharing the same host channel keeps its
  separate pin and claim. Challenge/session/agent/key-history state is bounded.
- The signing helper holds its private key inside a dedicated child. Only its
  trusted supervisor owns the private IPC handle, installs the locally
  observed session context, and requests a specific typed proof. The helper
  checks that the selected receiver, session, authenticated channel, local
  agent, key epoch and key fingerprint match; it has no generic signing or
  export command. There is no LAN, socket, or agent-facing signer service.
- The owner must explicitly approve rotation or revocation against the exact
  current epoch and pin. Rotation advances epoch to a different key; either
  operation invalidates pending challenges and verified session claims.
  Revoked IDs and previously enrolled keys cannot be recycled in the fixture.
  Neither reconnect nor proof with a changed key can edit a pin.

A positive result proves possession of the enrolled private key in the
fixture's trusted/session context. It says nothing about the correctness,
honesty or permissible actions of a correctly identified agent. Stolen keys
and hostile owner/host/signer compromise are outside this claim.

## Evidence and limits

Seven tests cover two genuine same-label agents sharing one transport;
cross-agent and cross-session rejection; expired, replayed and mismatched
typed proofs; a fresh reconnect with the old enrolled key; distinct and
one-active-session pins; exact-owner rotation/revocation; restricted child
signer contexts; absence of a signer channel on an ordinary subprocess; and
bounded session/challenge intake. Delivery/noise application tests remain
independent.

The signer subprocess has a private inherited pipe but shares the OS user in
this test. This is **not** a production security boundary against arbitrary
code running with that OS user's privileges. Before deployment, separately
prove actual agent-to-signer isolation (OS identity/sandbox and credential
storage), privileged transport-to-signer context, owner enrollment and
approval authentication, and supervised disconnect/fencing. This run keeps
pins, revocation tombstones and challenges in memory and signer private keys
ephemeral. A deployment needs a durable, transactional owner registry and
explicit crash/partition/recovery policy. The fixture does not claim signing
identity continuity if the private key is lost, meaningful revocation during
a partition, or any production authority. Never turn a `Ref:` into an
authorization or expose a general signing oracle to an untrusted peer.

Design references: [Ed25519 / RFC 8032](https://www.rfc-editor.org/rfc/rfc8032),
[NIST possession-challenge discussion](https://pages.nist.gov/800-63-4/sp800-63b/authenticators/),
and [Noise channel binding](https://noiseprotocol.org/noise.html#channel-binding).
These references do not imply standards compliance of this experiment.

## Follow-up: prove the author on each message, not just at connect

A proven Noise connection can carry multiple agents. Even when A and B have
both established the same transport's connection proof, the broker must
re-establish which enrolled agent signed every incoming envelope. Use its
privileged `createMessageIngress` closure with a single owner-configured
trust domain, receiver, recipient and quarantine. It does not derive an agent
from a transport key or accept a caller-supplied quarantine identity.

```sh
node --test continuity.test.mjs messages.test.mjs
```

The separate, domain-separated Ed25519 message signature binds version,
trust domain, verifier, intended recipient, agent/key epoch and fingerprint,
fresh session/channel and that agent's accepted reconnect nonce, plus an
application message ID and SHA-256 of the exact bounded body frame. Proof
signatures are deliberately not message signatures. The core broker
matches its internal current proven session and owner pin before signature
verification, then checks the bounded copied payload, digest and matching
message ID before quarantine can see an identity. The child signer checks the
same receiver, scope, key and provisioned connection context; it does not
expose a generic signing or key-export command.

The only quarantine sender key is the broker's deterministic digest of
(trust domain, verifier, recipient, proven stable agent ID). A/B may share one
host key, human label and application ID without colliding. Key epoch and
transport address are intentionally not part of durable dedupe. Restarting
the connection requires the same agent pin to prove on the new channel and
sign a fresh envelope using its new proof nonce. The same application ID and
same content return the existing fsynced receipt; a same-ID/different-content
packet that is correctly signed triggers the existing quarantine conflict
policy without overwriting content. Duplicate or conflict never release or
perform an effect. This test reopened the file-backed quarantine; the owner
pin registry itself is still in memory.

The trusted runtime must supply channel binding from the locally observed
**completed Noise handshake hash** at both ends, not from peer JSON, a
display label/Ref, network route or static host key. This no-network fixture
uses synthetic channel values. Its wall-clock 750 ms challenge and cached
connection claims are exploratory defaults, not deployment values. Before
release, prove bounded monotonic challenge/lease expiry, close on a dead
connection, durable epoch/high-water plus disconnected-verifier revocation
freshness, real OS signer isolation, and an atomic authorization boundary for
any later release. The fixture checks current pin at ingress; it does not
make an in-flight file write and later owner rotation a cross-store
transaction. No signed Ref portability, P2P wiring or authority claim follows
from these tests.

## Follow-up: durable owner high-water and fail-closed receiver restart

This third slice layers a local SQLite ledger over the previous synthetic
handshake and message gates. It reuses
[the signed-agent-message paper contract](../../../docs/signed-agent-message.md)
on distinct keys, explicit revocation, verify-before-exposure, no authority
from provenance and a separate owner decision. It exercises [ADE #1284](https://github.com/djbclark/djbclark-ade/issues/1284),
not the paper contract's B1/D1 feature gate; none of its tools, mailbox or
approval assertions are implemented here. Tested on Node 24.22.3 with
built-in `node:sqlite`:

```sh
node --test continuity.test.mjs messages.test.mjs durable-owner-registry.test.mjs
```

The fixture's receiver pins a separate owner Ed25519 public key, domain and
verifier at initialization. Approved enrollment, rotation and revoke use a
versioned, typed, domain-separated canonical signed event. Each event binds
its sequence, previous signed-event digest, stable agent ID and expected
current key epoch/pin where applicable. The receiver verifies the event
chain and owner signature before rehydrating the previous private broker.
The signed journal, materialized agent pins/revoke tombstones, and the
durable high-water sequence/digest advance in **one** SQLite transaction
(`BEGIN IMMEDIATE`, rollback journal and `synchronous=FULL`). The existing
database's configuration pin must match; a reopen does not initialize an
absent ledger automatically. Normalized historical keys cannot be reused,
and current pinned changes must match the exact stored owner predecessor.

The broker is callable only after an authenticated current-head response to
a fresh receiver nonce from the mock owner freshness source. Unavailable,
malformed, nonce-replayed, conflicting, or stale-from-authority responses
produce only `unknown` and no renewed verified broker. Even a correctly
owner-signed response containing a fresh nonce is refused if its advertised
head regresses the local intact floor. Previously issued broker views are
invalidated on refresh, local high-water change, receiver close or monotonic
lease expiry. The nonce/challenge/verified-session state is disposable; a
fresh OS receiver process goes through freshness and reconnect proof again.
An independently retained application receipt survives owner-approved
rekey only when the replacement key has proved and signed a fresh envelope
for the same stable application ID and content.

Seven focused checks cover actual OS receiver restart, revoked floor
fencing a freshly signed stale head, old-head replay/same-sequence conflict
and stale owner CAS, unavailable freshness and lease expiry, preserved
receipt after rotation, an injected SQL error after journal and pin writes
rolling back the whole transaction, and a second database handle advancing
the floor so the prior cached view cannot verify. All source/signature and
agent messages are synthetic; no transport endpoints, user/production key,
signer installation, signed Ref export, NATS or deployment participate.

**Boundaries:** A restored or tampered entire database/disk could restore
both its state and local floor. SQLite's same-filesystem transaction is
neither a protected witness nor aggregate machine rollback protection.
Production needs an independently protected monotonic witness or current
authoritative head that actually observes latest revocations; keep
untrusted-peer release disabled when freshness cannot be established. This
mock trusts the fresh-head signer to state its current authoritative head;
it does not establish witness availability, quorum/fork consistency, owner
key-compromise recovery, cross-device migration or what happens during a
partition. Delays before the next refresh/lease check and changes during an
already-admitted file write do not provide instantaneous universal
revocation. A transaction across that external storage boundary, production
timing and OS signer isolation remain separate review gates.
