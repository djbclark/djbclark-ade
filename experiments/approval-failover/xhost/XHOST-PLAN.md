# Proposed three-host approval-failover canary: plan and approval request

**Status: proposed, not run, no hosts named.** The adapter, preflight, and
offline components can be exercised with synthetic fixtures. Nothing has been provisioned,
installed, contacted or faulted. Synthetic decisions and effects only. Production
NATS, Paseo, credentials and live seats are out of scope and untouched. `mac` and
`bigmac` are barred as canary hosts while the rollout hold is in place (the
manifest validator refuses them). The loopback runner (`../real_routes.py`,
`../proof.py`) is unchanged. NATS stays the production route; Holepunch is an
alternate delivery path into the **same** approval ledger, never a second
authority and not a replacement.

## I. What exists in this directory

| File | Role |
| --- | --- |
| `xhost_manifest.py` | Pure manifest rules per stage (`plan`, `provision`, `run`). Refuses loopback/public/DNS endpoints, production ports and subjects, shared failure domains or listeners, Mac hosts, inline secrets, public bootstrap, firewall/Tailscale fault methods, a witness inside the snapshots. |
| `xhost_ledger.py` | The adapter: mutual-TLS etcd client with a pinned leaf certificate per endpoint and a rollback guard; strict envelope parsing against pinned identities; the witness gate; the ledger pipeline (commit, reconcile, execute, record receipt); an idempotent sink double; peer identity pin checks. |
| `xhost_preflight.py` | Offline manifest check (default); `--render-etcd ROLE` prints the authenticated voter argv for review; owned-process records; `--online` read-only probes behind approval + confirmation. |
| `xhost_scenarios.py` | Renders the scenario sequence and drives ordered actions through an injected fixture controller. The command renders a plan offline. Controller results are labeled synthetic. |
| `xhost_sink.py` | Host C HTTP effect service with mTLS and leaf pins. The client retries the same effect ID after an uncertain reply. |
| `xhost_credentials.py` | Issues short-lived fixture certificates and per-role NATS passwords into a new private directory. Emits public manifest pin data and private TLS-first JetStream configuration. |
| `xhost_witness.py` | Reads counters at one observed ledger revision and atomically advances the independent checkpoint. Refuses counter regressions even when the restored ledger has a higher revision. |
| `xhost_links.py`, `xhost_capture.py` | Pinned mTLS TCP tunnel, two-endpoint UDP relay, bounded capture plans with a host-owner grant, and packet-count summaries. |
| `manifest.example.json` | Placeholder manifest (`example: true`, private placeholder addresses, no real host). Valid for `plan` only. |
| `test_xhost.py`, `test_xhost_components.py` | Focused synthetic tests, including a fake etcd gateway and loopback tests of the sink and links. |
| `READINESS.md`, `local-results.txt` | Sanitized local results and the unproven list. |

## II. Role map (three independently stoppable disposable hosts + witness)

| Role | Host A | Host B | Host C | Witness (outside snapshots) |
| --- | --- | --- | --- | --- |
| Ledger voter (etcd, mTLS) | voter A | voter B | voter C | not a voter |
| NATS JetStream (isolated, per-fixture creds) | server | durable consumer | client/observer | none |
| Peer route (Holepunch) | sender + enrolled identity | receiver + enrolled identity | private bootstrap node, no agent identity | none |
| Executor / synthetic effect | none | executor | idempotent sink | none |
| Controller (the operator's session) | none | none | none | holds the checkpoint writer |

Hosts need separate failure domains (the validator rejects a shared host id,
failure domain or address). The witness is a fourth, non-voting place: an
observer-controlled durable checkpoint (`epoch`, `receipt_count`, `commit_count`, `min_revision`,
`issued_at`) written out of band and **never** restored with a VM snapshot. A
ledger behind the checkpoint is quarantined until explicitly reconciled; a
missing or stale checkpoint means no authority (fail closed). Peer-only operation
after NATS loss is a delivery test, not authority migration.

## III. Access required (to be granted per host by its owner, nothing assumed)

- One unprivileged account per host, with write access only to the exclusive fixture root (`/var/tmp|/var/lib|/srv|/opt/approval-failover-<12 hex>`), the right to bind the manifest's fixture ports (20000-32000, none of the production defaults), and to start/stop its own processes. No root, no sudo, no package install on shared images (artifacts are placed by digest into the fixture root).
- Network: only the three fixture addresses talking to each other on the listed ports, on a private test network or an explicit allowlist the host owner already operates. The canary changes no firewall, route or Tailscale setting.
- Controller reach to each host for starting/stopping fixture processes and collecting evidence; credentials for it are the operator's, not committed, not in the manifest.
- Witness: a separate place only the observer can write.

## IV. Artifact pins (recorded in the manifest, verified before any start)

etcd 3.7.4 (archive sha256 `a0d47d07...ac558e`), NATS Server 2.15.3 (`32e18c1e...da0797`), Python 3.12.16, Node 24.22.3, nats-py 2.12.0, peer fixture commit `64aef9de1e8ecb95379595ed5024977379d8e617` with `package-lock.json` sha256 `96efd154...a3195f`, plus the exact adapter build SHA at the `run` stage. Per-host TLS leaf certificate sha256 pins (ledger listener, plus the NATS listener on A, which must be TLS-first, and the sink listener on C) are generated for this fixture only and recorded before the run.

## V. Start, stop and cleanup

1. `xhost_preflight.py --manifest M --stage provision` offline (exit 0 required); then each host owner confirms the address, ports, root and failure domain.
2. `--online pre-start --confirm <fixture id>`: read-only connects; any listener on a fixture port, or an existing store, aborts (shared listener refused).
3. Start voters, NATS and peers from the pinned artifacts; each process is recorded (`record_process`: pid, start time, full command, fixture id, mode 0600) before it counts as running. `--online post-start` checks each voter's certificate against its pin.
4. Stop only through `stop_owned`: a pid is signalled only when its recorded start time and command still match (a reused pid is refused). Never `pkill -f`, never a service restart.
5. Cleanup removes only the fixture root and its credentials, kills only recorded processes, then verifies that the ports are closed and the host's own services, rules and routes are as before. Runtime cap: 240 minutes, approval window explicit and unexpired.

## VI. Link loss and how it is observed

The selected link fault is to stop an owned TCP tunnel or UDP relay. For TCP,
record accepted, refused, failed and forwarded-byte counters and failed connects
on both sides. For UDP, record datagrams forwarded in both directions before
the cut and use scoped packet capture to confirm the peer traffic used the
relay. Record standalone process loss separately. A timeout alone supplies
insufficient evidence for a link cut. Privileged capture still requires a grant
from the owner of each host where it runs.

**Operator rulings (2026-12-07, `/steps`):** (1) Build the four missing pieces
offline, with independent review: scenario orchestrator, remote mTLS sink for host
C, fixture CA and credential generation, witness checkpoint writer. (2) Link cuts
use **authenticated fixture-owned TCP proxies** for the ledger and NATS links, **plus
a fixture-owned UDP relay** for the Holepunch peer link, and **privileged packet
capture is permitted in principle**. The capture right itself is still granted per
host by that host's owner and listed in section IX, so this ruling alone grants
nothing on any host. (3) Host
names, owners, routes, ports, runtime cap, witness place and approval window are
**deferred** until the build has been reviewed; they are collected in one pass
against the finished manifest. Nothing has been provisioned or contacted.

## VII. Scenario sequence, with the adapter behavior each one exercises

| # | Condition | Required observation | Adapter / evidence |
| --- | --- | --- | --- |
| 0 | **Gate:** stock native peer discovery and one harmless recorded receipt over the private network | Real hyperswarm interface watcher starts; peer keys match pins | `check_peer_ready`, `pair_pairs`; if stock Hyperswarm cannot run, stop, a loopback shim cannot qualify the gate |
| 1 | Identical synthetic envelopes over both routes, reordered | One approval receipt, one sink apply | `commit` → `COMMITTED` then `ALREADY_COMMITTED`; `execute` → one `RECEIPT_RECORDED`; sink count 1 |
| 2 | Stop JetStream and the ledger leader, two voters reachable; then stop the peer route | Majority commits via the peer route; JetStream redelivery deduplicates; peer restarts and catches up with no second effect | `commit`/`reconcile` states per route |
| 3 | Isolate one voter, listener left up | Isolated side shows cached status only; no confirmed approval, no sink call; majority commits; reconnect reconciles by original ID | `NO_QUORUM`, `COMMIT_UNKNOWN`, `reconcile` |
| 4a | Lose the sink reply after durable apply | Replay of the same effect ID returns the original receipt; one effect | `execute` → retry → `RECEIPT_RECORDED`, or `SINK_REPLY_LOST` then replay |
| 4b | Drop the approval ACK before the client sees it | Query the existing ID; do not mint a new one | `COMMIT_UNKNOWN` → `ALREADY_COMMITTED` |
| 5a | Commit a revocation and receipt; restore one stale worker | The worker cannot authorize at its old epoch | `STALE`; client `RollbackSuspected` on an older revision |
| 5b | Restore the whole quorum to a snapshot from before revocation/receipt | Witness quarantines it until explicit reconcile | `QUARANTINED` |
| 6 | Cleanup | Only owned processes stopped; rules and services unchanged | `stop_owned`, post-run port/service diff |

Each case reports the exact build and host roles, fault duration, accepted /
durably queued / applied states, effect count and recovery time. Signer custody
and operator authentication are **not** proved by this canary; mark them unproved
rather than counting delivery as approval failover.

## VIII. Offline entry points and remaining integration

From this directory:

```sh
python3 xhost_scenarios.py --manifest manifest.example.json
python3 xhost_credentials.py --manifest manifest.example.json --output /path/to/new-private-fixture-dir
```

`xhost_controller.py` supplies a local Linux role-process lifecycle primitive:
it accepts one exact `/var/tmp/approval-failover-<12 hex>` root and groups
foreground process specifications by fixture role A/B/C/W. It checks each
caller-provided executable SHA-256 pin before starting argv directly (no
shell), records handles through `record_process`, and stops only matching
records. A partial role-start failure rolls back earlier owned processes and
retains the root and records. Cleanup verifies registered loopback ports are
closed before deleting that exact root. It does not yet bind the scenario
actions to ledger/NATS/peer/sink clients, stage role artifacts, implement
fault/snapshot operations, or observe the host service/rule/route baseline. A
local Linux process-lifecycle probe passed on 2026-12-09, but this is not a full
`run_actions` result or cross-host evidence.

- Bind `run_actions` to the approved fixture controller before attempting a
  cross-host run. The controller must implement the role operations, honor the
  supplied deadlines, and return each action's required observations before
  the next action runs. Steps 2a/2b and 5a/5b each share a case ID. The CLI does not
  provision hosts or run actions. Verify the approved manifest and actual
  artifact hashes as part of that binding.
- Apply `manifest-pins.json` to each host's manifest fields, including the
  server pin and path mapping. Keep `authority/` on the issuer and stage only
  the files each approved role needs. Set up the fixture stream and durable
  consumer with the observer credential. Validate the TLS-first config against
  the pinned NATS binary and its client before use. [NATS TLS documentation](https://docs.nats.io/learn/security/encryption)
- Start the sink with the approved manifest and its client pin. For case 4a,
  arrange for the first synthetic apply on the owned sink instance to lose
  its reply after the SQLite commit, using `--drop-next-reply`. Preserve the
  fixture database for the replay.
- Connect the witness operations to the observer's private directory outside
  all snapshots. The writer must advance after each commit, revocation and
  receipt before the controller proceeds. Place the checkpoint at the
  configured path or distribute it through an independently protected
  channel. The JSON has no standalone signature. A restore newer than the
  last published checkpoint remains a detection gap.
- Put owner-approved links under `link_cut.links`, keyed by link ID. A TCP
  record includes `protocol: "tcp"`, `source_role`, `target_role`, `listener`,
  `ingress_port` and `egress_port`. A UDP record includes `protocol: "udp"`
  and the four ports `peer_a`, `peer_b`, `relay_a`, `relay_b`. Each record
  also carries the participating `owners` map from role to owner. Links use
  distinct fixture ports outside the service listeners. Configure and prove that the intended traffic actually flows
  through those endpoints, with the expected service TLS and peer identities.
  Stock Hyperswarm discovery and UDX through the relay remain unverified.
  Each capture grant names one link ID and segment (`tunnel`, `peer-a`, or
  `peer-b`), an owner, a named interface, and an expiry. The controller enforces
  the time bound. Commit summarized counters only.
- Split etcd client and server certificates and verify identity restrictions,
  authenticated post-start pin probes and the rollback latch on Linux before
  a real run. The current TLS client was exercised against a fake etcd JSON
  gateway. Operator authentication and signer custody remain unverified.

## IX. Approval needed from Daniel before any three-host run

1. Name three disposable hosts or VMs in separate failure domains plus an independent witness place, each with a named owner, an allowed private route and ports, and a maximum runtime.
2. Confirm none is `mac` or `bigmac` (rollout hold) and none shares a failure domain with another.
3. Approve the access in section III and the fault method in section VI, including whether privileged packet capture and a UDP relay are allowed.
4. Review the offline artifacts and specify the fixture controller and link mappings described in section VIII.
5. Approve the artifact pins and the approval window (`approved_by`, `scope_ref`, expiry); the preflight refuses `--online` otherwise.
6. Explicitly authorize the run; until then nothing is provisioned, installed, contacted or faulted.
