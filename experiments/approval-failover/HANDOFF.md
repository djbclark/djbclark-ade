# Local-agent handoff: approval failover canary

## Scope and status

Prepare the three-host canary for ADE approval failover. Keep NATS as the production route; evaluate Holepunch alongside NATS as an alternate delivery route into the **same** authority, not as a second authority or a NATS replacement. Use synthetic decisions and effects only. The cross-host canary is prepared on paper, not run. Host selection, provisioning, cross-host execution, and fault injection are not authorized by this handoff.

## Start here

Use a clean linked worktree from `dot/ade-approval-failover-proof` in `djbclark/djbclark-ade`. Read the repository's AGENTS.md and applicable skills. The verified local proof is pinned at `5b04cc115fbc546465c2a7863866ee0a0cb8a35d`. This directory contains the runbook ([CANARY.md](CANARY.md)), dependencies and commands ([README.md](README.md)), runner ([real_routes.py](real_routes.py) plus [proof.py](proof.py)), [results](real-results.txt), and [stock control](stock-control.txt).

Five local scenarios passed on three consecutive runs, then passed an exact-tree rerun. They used real JetStream and real Hyperswarm/HyperDHT/UDX with a static loopback interface list, a three-member test authority, and a separate idempotent synthetic sink. The unmodified Hyperswarm interface watcher could not start in the cloud sandbox. None of this proves stock cross-host discovery, real partitions or restore behavior, WAN traversal, or production approval safety. The loopback runner is intentionally not a network service.

## Work next

1. Preserve the local fixture intact. Prepare a separate cross-host adapter and preflight for review. The adapter should require explicit private endpoints, per-fixture authentication, enrolled peer identities, separate stores and owned process handles. It must reject production endpoints and shared listeners; don't widen the loopback runner's binds or use public peer discovery.
2. Write a proposed role map for three independently stoppable disposable hosts plus a rollback witness outside their snapshots. Document required access, artifact pins, start/stop and cleanup, and how you will observe actual test link loss. Keep the proposal host-agnostic until Daniel authorizes specific test resources.
3. Keep transport delivery, authorized ledger commit, and sink application distinct. A signed output or Ref establishes provenance, not approval. Require one receipt and one effect across duplicate/reordered delivery, distinguish lost approval ACK from lost post-commit sink ACK, fail closed without authority quorum or a fresh witness, and verify stale worker and whole-quorum snapshot recovery separately.
4. Run focused synthetic tests locally where practical. Ask for independent review of the adapter and manifest. Commit the adapter/tests and a sanitized results or readiness note on a topic branch, not the default branch. Report exact SHA, commands and pass/fail, gaps, and the precise authorization needed to run on three hosts. Do not claim cross-host PASS before it is observed.

Do not change production NATS, Paseo installs/config, credentials, routing, firewalls, Tailscale, or live agents. Do not use mac or bigmac as canary hosts while the rollout hold is in place. Do not provision, install on shared hosts, or run cross-host faults without explicit approval. Never commit credentials, private endpoint inventories, or raw network captures.
