# NATS Coordination Plugin Packaging & Low-Resource Scale (Plan Section G)

Date: 2026-11-30  
Related: [#779](https://github.com/djbclark/djbclark-ade/issues/779), [#1123](https://github.com/djbclark/djbclark-ade/issues/1123)

## Summary of Evaluation

1. **Packaging architecture (Plan §G.1–G.4):**
   - Keep `plugins/ade-coord` packaged out-of-tree alongside `lib/ade-coord` and `bin/` inside the CI-built `ade-coord-runtime.tar.gz` artifact installed atomically by `bin/ade-coord-install`.
   - After switching `current`, the installer keeps the previously active release under the `previous` pointer and prunes older managed releases that a local process census does not reference. Run `bin/ade-coord-install --prune` to retry cleanup without installing an archive. Cleanup retains releases when the rollback pointer or process census is unavailable. A legacy installation establishes its rollback pointer on its next distinct activation. Pass a real directory path for `--root` without symlink components.
   - Do **not** vendor `@nats-io/*` dependencies into Paseo's core `@getpaseo/server` package: `@getpaseo/server`'s `compileDirectoryPlugin` enforces module-boundary isolation preventing plugins from bundling arbitrary parent repo imports, whereas spawning a single long-lived Node daemon (`lib/ade-coord/daemon.js`) from `plugins/ade-coord/server/hook.mjs` requires zero Paseo core dependencies and zero upstream Paseo changes on `>=0.18.1` (`agent.open.before`, `agent.turn.after`, `agent.close.after` all exist natively).
   - Paseo PR `#11346` (durable prompt queue) and NATS JetStream (`ADE_COORD_V1` / `ADE_ARTIFACTS_V1`) are strictly complementary: Paseo guarantees prompt survival across daemon restarts, while NATS remains the sole authoritative record for role epochs, conditional transfers, `ADE-inbox-recorded` / `processed` receipts, artifact SHA-256 digests, and quiescence.

2. **Scaling bottleneck & Section G fix (50–200+ mostly-idle agents):**
   - On `vps-hub`, `nats-server 2.14.4` consumes `19.3 MB` RSS and `0.0%` CPU for idle role prefixes.
   - The bottleneck was strictly client-side: (a) 30 s per-role `python3 -> sudo-secretspec run -> node cli.js` polling storms, (b) $O(S_{\text{total}})$ stream scans in `listInbox` / `SharedOperations.list`, and (c) ~2.35 s cold-start subprocess overhead per guard/notice call.
   - Section G replaces that with:
     - **Single `flock`-locked `lib/ade-coord/daemon.js` per `state_dir`** (`bin/ade_coord_flock_exec.py`, stdin-EOF teardown, `agent.turn.after` / `agent.close.after` idle wake triggers).
     - **$O(K_{\text{role}})$ `subjectMap` queries** (`streams.info(STREAM, { subjects_filter })`, fetching report subjects before processed receipts, sorted ascending by revision) eliminating sequential `1..last_seq` scans.
     - **Verified `sudo-secretspec get --machine` in-memory loader**: pinned root-owned realpath client, scrubbed env (`cwd: "/"`), `'M'` / `'V'`+raw bytes framing, strict `ignoreClusterUpdates: true` + `noRandomize: true` endpoint pinning, `tokenAuthenticator`, single-flight auth refresh on `AuthorizationError` with identical-token circuit breaker, and **0** steady-state `sudo-secretspec` calls.
     - **`<state_dir>/coord.sock` (`backlog: 511`, `0700` dir)** local JSON-line IPC serving `bin/ade_coord.py` with exhaustive pre/post-connect fallback semantics (falling back only on `ENOENT` or pre-write `ECONNREFUSED`, never retrying mutating errors, refusing `broker provision` over socket, and logging mutating IPC calls plus `daemon wake` outcomes/sanitized failure codes in `daemon-audit.jsonl`, alongside `wake_errors` in `daemon stats`).
     - **`headers_only` `OrderedConsumer` + separate `daemon.sqlite` cursor**: avoids contention with `coord.sqlite` WAL `report buffer` transactions, excludes `ade.v1.guard.>`, validates stream `created`/sequence digest against `GENERATION`, runs bounded cold-start catch-up, and performs one lightweight `streams.info` heartbeat every 60 s.
     - **In-process intake + `admission.lock` Python wake interlock (`bin/ade_coord_wake_once.py`)**: `0` child subprocesses and `0` `sudo-secretspec` calls when 200 enrolled roles are idle; optional `cfg.python_binary` is validated with `trustedExecutable` and `ADE_COORD_ENROLLMENT_MARKER` is forwarded only when non-empty.

## Accepted Security Trade-offs

- **Same-UID local IPC (`coord.sock`):** Node.js does not expose `getpeereid`/`SO_PEERCRED` on Unix domain sockets; access relies on `0700` non-symlink `state_dir` ownership under the operator's single-UID trust model (`AGENTS.md` Trust).
- **V8 Heap Secret String:** Although `daemon.js` zeros chunk buffers and the `65,538`-byte read frame immediately after UTF-8 decoding, V8 strings remain immutable on the daemon heap for connection lifetime (`NODE_OPTIONS` and inspector flags are scrubbed from child env).
- **Stream Capacity Planning:** `ADE_COORD_V1` retains `max_msgs: 1,000,000` with `deny_delete: true, deny_purge: true`; `doctor check` reports `capacity` percentages (`warning: true` at `>= 70%`) to trigger planned generation rollovers before saturation.
