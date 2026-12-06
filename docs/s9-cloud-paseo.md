# S9 cloud agents ↔ Paseo: updated plan & architecture

Snapshot **2026-12-06** (initial paper slice 2026-11-10; **unpaused by operator
ruling on 2026-12-06** after a Gemini 4 Carbon frontier architecture/security
consult and a 4-item `/steps` decision walk).

Authority for product intent remains [`docs/setup-plan.md`](setup-plan.md)
**§ S9** ("Cloud agents talk to Paseo agents, and Paseo agents run them") plus
implementation contract **§8** ("S9 signing prerequisite"), amended by the
2026-12-06 operator decisions below.

**Status:** **Unpaused — Phase 0 shipped (item-24 signing core, schemas,
fixtures, and CLIs); Phases 1–3 ready for staged build.** No `vps-hub` live
config, cloud routing row, or daemon pairing is deployed yet.

## A. Operator unpause decisions (2026-12-06 `/steps`)

1. **S9 vs. S5a policy (amending §B2):** Unpause full S9 (Phases 0–3) now
   under **5 deterministic structural defenses** (section C below), keeping
   S5a probabilistic classifier (`jev-latest`, 32% recall at `p >= 0.9`)
   reader adoption decoupled while reserving the S5a metadata seam in
   `ade-cloud-inbox`.
2. **`vps-hub` public port-443 topology:** Run a **dedicated, air-gapped
   `ade-nats-cloud.service`** edge broker on `vps-hub` bound directly to
   `91.90.82.78:443` and `[2a02:c207:2373:6421::1]:443` with DNS-01 ACME TLS
   1.3 + `iptables` `connlimit`/`hashlimit` + `fail2ban` (and Tailscale-only
   `100.82.208.87:4223` for Mac intake). Keeps `100.82.208.87:443` free for
   `briefs-tailscale-serve` and accounts for `hyades-dnat`.
3. **Sandbox egress policy for default-locked vendors:** Configure dedicated
   ADE cloud environments in **Claude Code Cloud** and **Codex Cloud** with
   domain-allowlisted egress restricted to our NATS WSS hostname (`cloud-nats.<domain>`)
   plus required git/package hosts (never unrestricted internet), auto-falling
   back to Tier-2 GitHub (`ade-cloud-relay --signed`) when blocked.
4. **Grok Bot transport convergence:** Keep `frdminc/peer-link` + Cursor
   Automation webhook for **Chief of Staff** and **Coding** through Phases 1–2
   (adding item-24 envelope signing and wiring `bin/ade-browser-task` S7 to
   `peer-link`), deferring any Grok Bot NATS migration to Phase 3+.
5. **Expanded vendor scope:** Add **Grok Build 2.0** (Cloud Send / Remote
   Control) and **Cline Cloud Agents** (ClinePass, preserving the
   `techno-euphora` repo scope) to the Phase-1 probe matrix, and record
   **OpenCode Go**'s verified non-hosted-sandbox status.

## B. Transport architecture: NATS WSS/443 primary + GitHub fallback (Holepunch/Keet rejected)

1. **Why Holepunch / Keet is explicitly rejected for vendor cloud sandboxes:**
   Consistent with the 2026-12-04 `holepunch-keet-slice.md` consult, Hyperswarm
   / HyperDHT depend on UDP hole punching (`libudx`), which managed cloud
   sandboxes drop at TCP/443 egress proxies; ephemeral containers pay cold DHT
   joins, require JS/Bare native addons (`libudx`/`libsodium`), and still need
   an always-on `blind-peer` on `vps-hub` when `bigmac` sleeps. If direct P2P
   sync between persistent, unrestricted-UDP hosts is ever wanted in Phase 4+,
   **iroh** (native Rust QUIC with HTTPS/443 relay fallback) goes ahead of a
   `hyper:` `blind-peer` adapter, and `Autobase` is permanently off the table.
2. **Why `ade-nats-cloud` MUST be separate from `ade-nats` (`ADE_COORD_V1`):**
   - `ade-nats` (`100.82.208.87:4222`) enforces a strict single-token `jq -e`
     gate (`site-public-djbclark/nixos/modules/ade-nats.nix`) and runs
     immutable `ADE_COORD_V1` (`deny_delete: true, deny_purge: true, max_age: 0`).
   - Mixing untrusted internet WebSockets or broker-level JetStream
     export/import into `ade-nats` would couple local Paseo role handoffs to
     public-443 DoS/CVEs and expose `ADE_COORD_V1` before item-24 signature
     verification.
   - Instead, `ade-nats-cloud.service` (`MemoryMax = "256M"`, `GOMEMLIMIT = "96MiB"`,
     `StateDirectory = "nats-cloud"`, `max_file_store = 512MB`) runs in
     **Operator JWT mode** (`resolver_preload` holding public `SYS`, `BRIDGE`,
     `CLOUD` JWTs; no signing seeds on `vps-hub`). `CLOUD` User JWTs restrict
     `allowed_connection_types = ["WEBSOCKET"]`, lock pub/sub to one session
     `ade.cloud.in.<S>.{hello,msg}` and pre-created pull consumer `out_<S>`,
     cap payloads at `256 KiB` / `10 MiB` / `8` subs, expire in `<= 4h` (hard
     cap `12h`), and revoke immediately via `$SYS.REQ.CLAIMS.UPDATE` on run end.
     `SYS` and `BRIDGE` JWTs set `allowed_connection_types = ["STANDARD"]`,
     cryptographically barring admin/bridge auth over public `:443`.
   - **`vps-hub` port-443 constraints:** Bind explicitly to `91.90.82.78:443` +
     `[2a02:c207:2373:6421::1]:443` (never `0.0.0.0:443`, which collides with
     `briefs-tailscale-serve` on `100.82.208.87:443`), use ACME DNS-01 (keeping
     `:80` closed), and have Hyades agents dial `100.82.208.87:4223` over
     Tailscale (avoiding `hyades-dnat` on `91.90.82.78:443`).
3. **Two-plane split (honoring [`docs/nats-record-only-ruling.md`](nats-record-only-ruling.md)):**
   - **Record plane:** NATS JetStream (`ADE_CLOUD_IN_V1` / `ADE_CLOUD_OUT_V1`,
     `max_age = 72h`, `Nats-Msg-Id = envelope.nonce`) carries item-24 signed
     envelopes; Tier-2 fallback carries identical item-24 envelopes over GitHub
     (`bin/ade-cloud-relay --signed` / `peer-link`).
   - **Wake plane:** Cloud → Mac uses `bin/ade-cloud-intake` on the Mac
     (verify-before-parse diode dialing `100.82.208.87:4223`) sending a
     **100% constant-template, payload-free** `paseo send --no-wait` wake only
     when the target lead is `idle`, unarchived, and `PendingPermissions == []`.
     Mac → Cloud publishes the signed envelope to `ade.cloud.out.<S>.msg` first,
     then wakes sleeping runs with a pointer via the vendor's native follow-up verb.

## C. Five deterministic structural defenses (replacing S5a block in §B2)

1. **Zero autonomous dispatch from cloud content:** Verified `cloud` / `relay`
   messages never auto-launch local workers, never trigger `--perm all` runs,
   never execute shell/git mutations, and never satisfy `ade-merge-ready` or
   `adversary-marker`.
2. **Payload-free Paseo wakes:** Zero bytes of cloud-controlled text ever enter
   a `paseo send` prompt; wakes are gated on `Status == "idle"` and
   `PendingPermissions == []`.
3. **Verify-before-parse software diode:** `bin/ade-verify-message` runs all
   item-24 gates (including Step 3b registry provenance/owner match, expiry,
   SQLite replay, payload hash, and domain-separated Ed25519 signature) before
   any payload reaches a lead's inbox. In Phase 2, `bin/ade-cloud-intake`
   persists the verified inbox entry durably alongside the replay commit (and
   before acknowledging JetStream) so a mid-intake crash never silently drops a
   message behind a spent nonce.
4. **Mandatory `<untrusted-cloud-message>` fencing & marker stripping:**
   `bin/ade-cloud-inbox read` frames all cloud content with
   `provenance="cloud" operator_approval="false"` and strips/flags
   `adversary-verdict` and `ade-relay` markers.
5. **Pre-plumbed S5a seam:** Inbox metadata records
   `gate_verdict: "unverified_s5a_deferred"` so `bin/ade-injection-gate` drops
   in cleanly with zero wire migration when S5a reader adoption resumes.

## D. Active vendor bidirectional matrix (updated 2026-12-06)

Prepaid API-credit surfaces (`Claude Managed Agents API` per Carried #16,
`OpenAI Responses/Agents API` at `$0`, and `Google Gemini Interactions API` per
`docs/model-routing.md` B9a) remain **barred** from S9 routing unless
explicitly funded and accepted.

| Vendor & Surface | Billing Pool & Policy | Outbound (Mac → Cloud) | Inbound & `wss://:443` Egress | Phase-1 Probe |
|---|---|---|---|---|
| **1. Cursor Cloud Agents `v1`** ([`bin/cursor-cloud`](../bin/cursor-cloud)) | Subscription `cursor` / `cursor-cloud` (`shares_pool = "cursor"`). **Eligible.** | `launch` (`autoCreatePR: false`), `followup` (`POST .../runs`), `status`, `run`, `list`, `models`, `usage`, `stop`, `archive`, `delete --yes` (`CURSOR_API_KEY` from env or `sudo-secretspec` unless `CURSOR_CLOUD_NO_REEXEC` is set). | Outbound TCP/443 enabled by default; optional HMAC `statusChange` webhook. | **P1-1..P1-3:** v1 cancel vs. `DELETE`, per-run secret env vs. `.cursor/environment.json`, `wsconnect` canary. |
| **2. Anthropic Claude Code Cloud** (`claude.ai/code`) | Subscription `claude` (keeper-reserved; transient workers require `>= 60%`). **Eligible.** | `ListAgents` + `SendMessage` (one-way today); probe scriptable headless `claude --cloud` create/stop. | HTTP proxy allowlist; configure dedicated ADE env allowlisting `cloud-nats.<domain>` (`HTTPS_PROXY` `CONNECT` tunnel), else Tier-2 GitHub. | **P1-4..P1-5:** non-interactive `claude --cloud` verbs + Node 22 `wsconnect` through `HTTPS_PROXY`. |
| **3. OpenAI Codex Cloud** (`codex cloud`) | Subscription `codex` (`openai:codex`). **Eligible once Carried #15 clears.** | `codex cloud exec/list/status/diff/apply`; probe `followup`/`cancel`. | Agent-phase internet off by default; configure allowlisted ADE env (`HTTPS_PROXY` + `SSL_CERT_FILE`), else Tier-2 GitHub / CLI `diff`. | **P1-6:** re-probe `openai/codex#50182`/`#51585`, CLI `followup`/`cancel`, and proxied `wss://:443`. |
| **4. Google Antigravity Remote Agents** (`antigravity.google.com/remote`, `agy --remote-agent`) | Subscription `antigravity` (Google AI Ultra 20x shared Gemini pool; separate Google cloud-VM probe target after Google's 2026-10-29 Jules turndown notice: read-only 2026-11-11, permanent sunset 2026-12-31). **Eligible.** | Managed Google cloud Linux VMs via Antigravity app/web and interactive CLI `agy --remote-agent` (`-c` follow-up, `--conversation=<id>` resume; does not use `-p` print mode), scoped setup scripts, `/swarm`, and GitHub push. | Isolated cloud Linux VM with outbound TCP/443 (`wss://:443` expected) + GitHub fallback (`ade-cloud-relay --signed`). | **P1-7:** probe `agy --remote-agent` interactive launch / `-c` follow-up / `--conversation` resume and outbound `wsconnect` canary (Jules read-only/sunsetting; no `JULES_API_KEY` needed). |
| **5. xAI Grok Build 2.0** (`grok` CLI Cloud Send / Remote Control) | Subscription `grok` pool (note `grok` stays `never_route` for automatic router slices unless opted in). **Probe in Phase 1.** | Probe `grok` CLI Cloud Send, Remote Control, and ACP/headless cloud task verbs. | Probe managed sandbox outbound TCP/443 `wss://` vs. GitHub fallback. | **P1-9:** check current Grok Build 2.0 cloud-agent CLI/API, billing pool attribution (`aiuse`), and sandbox egress. |
| **6. Cline Cloud Agents** (`cline` / ClinePass) | **Repo-scoped:** `clinepass` is restricted to `techno-euphora` (`>= 40%` headroom) + Hermes/Dann ([`docs/model-routing.md`](model-routing.md) B8a). | Browser/CLI hosted sandboxes pushing `cline/` branches (up to 10 parallel); probe CLI/SDK programmatic launch, follow-up, and stop. | Probe container outbound TCP/443 `wss://` vs. `cline/` branch + GitHub relay. | **P1-10:** verify programmatic Cline Cloud CLI/API verbs, `clinepass` billing isolation, and `techno-euphora` scope enforcement. |
| **7. xAI / Cursor Grok Bots** (`Chief of Staff`, `Coding`) | Dedicated `grok-bot` pool (`never_route` for coding; S7 browser tasks for `Coding`). | `frdminc/peer-link` (`peer_mail.py`) + Cursor Automation webhook (`api2.cursor.sh/automations/webhook/<uuid>`). | Persistent Debian 13 VM (unrestricted outbound TCP/443); keep `peer-link` + item-24 signing through Phases 1–2. | **P1-8:** wire `bin/ade-browser-task` (S7) to `peer-link` with item-24 signed envelopes. |
| **Non-target: OpenCode Go / Go Plus** | Model-access subscription only (`opencode` TUI retired 2026-11-08; Pi-only policy). | No vendor-hosted cloud-agent sandbox service (running `opencode` remotely requires BYO infra such as OpenSandbox/k8s). | N/A | Recorded — no cloud-agent adapter needed. |

## E. Phased rollout plan (Phase 0 → Phase 3)

### Phase 0 — Item-24 signing core, schemas & doc freeze (**SHIPPED 2026-12-06**)
- `lib/ade-sign/` (Node 22+ zero-dep RFC 8785 integer-only JCS + domain-separated Ed25519).
- `bin/ade_sign.py` + `bin/ade-sign-message`, `bin/ade-verify-message`, `bin/ade-sign-approval`, `bin/ade-check-approval`, `bin/ade-sign-keys`.
- `config/schemas/signed-agent-message.v1.schema.json`, `config/schemas/operator-approval.v1.schema.json`, `tests/fixtures/item24/`, `tests/test_ade_sign.py`, `lib/ade-sign/test/ade_sign.test.js`.

### Phase 1 — Vendor probes, outbound launchers, `--profile cloud` & Tier-2 signed fallback (`djbclark-ade` + `peer-link`)
1. Run bounded probes **P1-1 through P1-10** and record dated outcomes here.
2. Extend `bin/cursor-cloud` (`stop`/`archive`/`delete`); add `antigravity-remote` / `claude-cloud` / `codex-cloud` / `grok-cloud` / `cline-cloud` wrappers only for verified verbs (keeping `clinepass` repo-scoped to `techno-euphora`; Google Jules retired 2026-11-11 / sunset 2026-12-31).
3. Add `--signed` item-24 support + NATS seed secret patterns (`S[UAONCX][A-Z2-7]{56}`, `BEGIN NATS USER JWT`) to `bin/ade-cloud-relay` and `bin/ade-template-check`; wire `bin/ade-browser-task` (S7) to `peer-link` with item-24 signing.
4. **Shipped:** `just install --profile cloud` ([`bin/ade-cloud-profile`](../bin/ade-cloud-profile): `plan`, `install`, `verify`; `--dry-run` default, `--yes` writes into `--target` default `~/.local/share/ade-cloud`). Installs `AGENTS.md` (with atomic relative symlink `CLAUDE.md -> AGENTS.md`), read-only policy docs, `bin/ade-template-check`, `bin/ade-cloud-relay` plus its gh-shim runtime closure (`libexec/agent-bin/gh`, `bin/ade-gh-guard`, `bin/adversary_marker.py`, `claude/hooks/adversary_marker_gate.py`), the 11 cloud-safe canonical skills (each with a regular `SKILL.md`), and key-less Phase-0 `ade-sign-*` tools (`--require-signing` enforces presence); fails closed via `dir_fd` `O_NOFOLLOW` preflight against symlinks, secret patterns, `.env`/`.env.*` files, operator approval tools, scheduled jobs, system installs, and Paseo daemon pairing.

### Phase 2 — `vps-hub` `ade-nats-cloud` edge broker & real-time WSS data plane (`site-public-djbclark` + `djbclark-ade`)
1. **`site-public-djbclark` (separate repo approval + Forgejo CI VM test + `master -> deploy-vps-hub`):** register `91.90.82.78:443` and `100.82.208.87:4223` in `registry/ports.yml`; add `nixos/modules/ade-nats-cloud.nix`, `nixos/vps-hub/ade-nats-cloud.nix`, and `nixos/tests/ade-nats-cloud.nix` (DNS-01 ACME TLS 1.3, explicit public IPv4/IPv6 bind, `iptables` `connlimit`/`hashlimit`, `fail2ban`, `allowed_connection_types` separation).
2. **`djbclark-ade`:** add `bin/ade-cloud-creds` (`mint`/`revoke` using `sudo-secretspec` `ADE_NATS_CLOUD_ACCOUNT_SIGNING_SEED`), `lib/ade-cloud/` + `bin/ade-cloud-client` (Node 22 `wsconnect` + `jwtAuthenticator` + `HTTPS_PROXY` `CONNECT` tunnel; ephemeral Ed25519 keypair + `/dev/shm/ade-cloud` state + launch-credential auth paired with a domain-separated Ed25519 proof-of-possession signature over `(session_id, challenge, pubkey)`), and Mac-side `bin/ade-cloud-intake` + `bin/ade-cloud-inbox` diode.

### Phase 3 — Route ladder integration, observability & explicit non-goals (`djbclark-ade`)
1. Update [`docs/orchestration-practices.md`](orchestration-practices.md) §5a.10 route ladder to place **Signed Cloud Inbox (`ade-cloud-inbox` over NATS WSS)** as Rung 3a ahead of GitHub comment relay (`ade-cloud-relay --signed`, Rung 3b).
2. Integrate cloud wait states with [`docs/wait-kinds.md`](wait-kinds.md) and [`bin/ade-selfeval`](../bin/ade-selfeval).
3. Keep cloud dispatch explicit/opt-in (outside automatic `route_agent.py plan` waves) until `calibrate` evidence exists; keep **S9.4b (in-container Paseo daemon pairing)** off by default.

## F. Pointers

| Doc | Role |
|---|---|
| [`docs/setup-plan.md`](setup-plan.md) § S9, contract §8 | Product intent and signing prerequisite |
| [`docs/signed-agent-message.md`](signed-agent-message.md) | Item-24 Phase 0 signing contract, schemas, CLI, and §I rulings |
| [`docs/nats-record-only-ruling.md`](nats-record-only-ruling.md) | Record vs. prompt split governing `ade-nats-cloud` |
| [`docs/threat-model.md`](threat-model.md) | Cloud-agent push / PR / permission-card threats |
| [`docs/orchestration-practices.md`](orchestration-practices.md) §5a.10 | Route ladder and `bin/ade-cloud-relay` |
| [`docs/model-routing.md`](model-routing.md) | Subscription vs. API billing boundaries and `clinepass` repo scope |
