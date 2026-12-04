# Phase 0: live read-only Paseo host status

**Executive summary.** This operator view verifies whether both established Paseo hosts answer, without opening agent sessions or interrupting the question flow. If one host is offline, stale, wrongly routed, or ambiguously identified, the other stays visible when independently valid. Real questions, activity, ETAs and resources remain unknown rather than empty; the draft store is unchanged.

## Run the fixture

```sh
node live-host-status.cjs fixture
node --test live-host-status.test.cjs projection.test.cjs source-binding.test.cjs producer-contract.test.cjs ../drafts.test.cjs
python3 -B conditional-receiver.test.py
```

No dependency install, app server, binding change, subscription or credential is needed.

## Capture a real local sample

Use only your existing authorized local computer access to each host, and the same fresh random 32-byte hex seed for one scan (`openssl rand -hex 32`). On each Mac pipe the script to Node, or run this file locally under the same non-admin user as its bundled Paseo CLI:

```sh
node live-host-status.cjs probe host-a "$knownHostA" "$seed" >host-a.json  # on first host
node live-host-status.cjs probe host-b "$knownHostB" "$seed" >host-b.json  # on second host
node live-host-status.cjs report "$seed" host-a.json host-b.json         # trusted operator console
```

Set `knownHostA` and `knownHostB` from the trusted inventory before probing; do not infer them from untrusted report data. Pass `-` for an unavailable slot. The controller, not the JSON payload, assigns each input to its actual source slot. Separate capture routes must already be trusted; do not send the files to public services or use observations from an untrusted inbox. Render both snapshots within 60 seconds (2-second forward clock tolerance), then discard seed and samples. This proof is one-shot; it is not a poller, signed record, new protocol, replay-safe long-running service or remote-access setup.

The probe confirms the expected local macOS hostname, then uses the bundled local `paseo daemon status --home ~/.paseo --json` without a host/relay override. [Paseo documents this as a local status read](https://github.com/getpaseo/paseo/blob/v0.19.1/public-docs/connectivity.md). It requires an already running, reachable, loopback-bound daemon and the live ID matching the saved identity in that local daemon home. Only the installed stable release, sampled state, and a short-lived scan-scoped identity correlation digest survive normalization. A shared identity suppresses both rows. Raw CLI output, identifiers, host paths, pairing data, keys, requests, agent listings or history, and exception messages are not forwarded. The terminal view shows only the host labels, observed connection state and release, and unknown question/work estimates. No agent or provider is invoked.

## Next gate

The [source-binding fixture](SOURCE-BINDING.md) and [trusted producer fixture](PRODUCER-CONTRACT.md) remain separate. A daemon that answers status does not attest any particular question, owner, revision, or answer. Add a vetted server-side read-only question producer with freshness, snapshot completeness, same-connection binding and exact ownership before showing a real question; keep sending answers disabled until the separate conditional receiver is proven.
