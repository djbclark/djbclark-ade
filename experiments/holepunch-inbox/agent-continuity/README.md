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
