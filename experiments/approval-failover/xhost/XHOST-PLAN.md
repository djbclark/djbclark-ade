# Proposed three-host approval-failover canary: plan and approval request

**Status: proposed, not run, no hosts named.** Everything here is host-agnostic
paper plus a reviewable adapter and preflight. Nothing has been provisioned,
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
| `manifest.example.json` | Placeholder manifest (`example: true`, private placeholder addresses, no real host). Valid for `plan` only. |
| `test_xhost.py` | 96 focused synthetic tests (no real host; TLS tests use a throwaway in-process fake gateway on loopback). |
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
observer-controlled durable checkpoint (`epoch`, `receipt_count`, `min_revision`,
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

Decide before starting. (a) **Authenticated disposable TCP proxy per fixture link** (recommended): the voters talk through fixture-owned proxy processes; a cut is stopping one proxy; evidence is the proxy's accepted/forwarded/refused counters and each side's failed connects, recorded with timestamps. (b) **Standalone nodes**: stop a node's fixture process; this is a process loss, not a link loss, and is reported as such. Packet capture on fixture ports needs a privileged capture right, which is a separate approval. The Holepunch route runs over UDP/UDX: a link cut needs a fixture-owned UDP relay that does not exist yet; without it the peer route can only be tested by process stop, and a peer link cut stays **unproven**. A timeout is never counted as a cut: record which links actually dropped.

**Operator rulings (2026-12-07, `/steps`):** (1) Build the four missing pieces
offline, with independent review: scenario orchestrator, remote mTLS sink for host
C, fixture CA and credential generation, witness checkpoint writer. (2) Link cuts
use **authenticated fixture-owned TCP proxies** for the ledger and NATS links, **plus
a fixture-owned UDP relay** for the Holepunch peer link, and **privileged packet
capture is permitted in principle**. The capture right itself is still granted per
host by that host's owner and listed in section IX, so this ruling alone grants
nothing on any host. The proxy, relay and capture tooling are not built yet. (3) Host
names, owners, routes, ports, runtime cap, witness place and approval window are
**deferred** until the build has been reviewed; they are collected in one pass
against the finished manifest. Nothing has been provisioned or contacted.

## VII. Scenario sequence, with the adapter behavior each one exercises

| # | Condition | Required observation | Adapter / evidence |
| --- | --- | --- | --- |
| 0 | **Gate:** stock native peer discovery and one harmless recorded receipt over the private network | Real hyperswarm interface watcher starts; peer keys match pins | `check_peer_ready`, `pair_pairs`; if stock Hyperswarm cannot run, stop, a loopback shim cannot qualify the gate |
| 1 | Identical signed envelopes over both routes, reordered | One approval receipt, one sink apply | `commit` → `COMMITTED` then `ALREADY_COMMITTED`; `execute` → one `RECEIPT_RECORDED`; sink count 1 |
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

## VIII. What this change does not do (open items before a run is possible)

- No orchestrator drives steps 1-6 across hosts; that runner is still to be written and reviewed.
- No remote sink service: the sink is a local SQLite double. Host C needs a small mTLS sink server (the same idempotent logic) before step 4a is real cross-host.
- The pinned peer fixture's cross-host mode (bind to a private address, fixed UDP port, stock interface watcher) is not exercised, and the fixture is an external commit that this change does not alter.
- No generation of the fixture CA, leaf certificates or NATS credentials, and no NATS server auth configuration rendering (only subject/stream names and the auth mode are validated).
- No witness checkpoint writer or out-of-band pinning procedure; only the reader/gate.
- No UDP relay for the peer link, no packet capture tooling.
- The witness checkpoint is read, not written: nothing advances it on each commit/receipt, so a restore to a point newer than the last checkpoint is not detected. The ledger keeps monotonic commit and receipt counters that the checkpoint must carry (revisions alone do not survive `--bump-revision`). The checkpoint file and the envelope identity fields are unauthenticated; operator/signer authentication stays unproved.
- The rendered etcd command trusts any certificate from the CA: use a CA made for this fixture only, and verify etcd 3.7.4's identity-restriction flags and split server/client certificates before a run.
- No real etcd was run behind the TLS client; the client was tested against a throwaway in-process gateway that models the JSON gateway shape, not etcd itself.

## IX. Approval needed from Daniel before any three-host run

1. Name three disposable hosts or VMs in separate failure domains plus an independent witness place, each with a named owner, an allowed private route and ports, and a maximum runtime.
2. Confirm none is `mac` or `bigmac` (rollout hold) and none shares a failure domain with another.
3. Approve the access in section III and the fault method in section VI, including whether privileged packet capture and a UDP relay are allowed.
4. Approve building the missing pieces in section VIII (orchestrator, remote sink, certificate/credential generation, witness writer) and a second independent review of them.
5. Approve the artifact pins and the approval window (`approved_by`, `scope_ref`, expiry); the preflight refuses `--online` otherwise.
6. Explicitly authorize the run; until then nothing is provisioned, installed, contacted or faulted.
