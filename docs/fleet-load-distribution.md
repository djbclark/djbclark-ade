# Fleet Load Distribution — Automatic Cross-Host Workers, Builds, and Interactive-Host Switching

- **Status:** Design — Revised after `frontier` review (2026-12-06; awaiting operator sign-off before Phase 1A/1B implementation — **no live host, config, or dispatcher changes in this slice**)
- **Frontier Review:** Reviewed 2026-12-06 by `be0ca17 (be0ca176-502d-4517-9a29-b868c3ddefe0)` (`antigravity/gemini-4-carbon`, `high`); verdict `REVISE DESIGN FIRST` (3 CRITICAL, 6 HIGH, 4 MEDIUM, 2 LOW) — **all 15 findings resolved in this revision** (see §XI).
- **Scope:** `djbclark-ade` (control plane, fleet router, remote worker orchestration, `load-watch` profiles, `fleet-host` skill) and `site-public-djbclark` (`bgrun` + `bg-fleet-offload` integration, site overlay `~/.config/djbclark-ade/fleet.toml`, `vps-hub` systemd timer — outside-ADE edits require operator yes per `AGENTS.md` order 11)
- **Supersedes / extends:** `docs/queue.md` Carried #92 ("RAM relief 2d: offload worker and lead sessions to a remote Linux host")

## Prior art checked (2026-12-06)

- **Existing ADE/ops machinery (`bin/tool-find`, repo inspection):**
  - `bin/route_agent.py` + `config/ade.toml` + `bin/ade_config.py` / `bin/ade_config_export.py` (unified config + overlays; machine-wide frontier reservation ledger in `bin/ade_frontier_reservations.py`, PR #1334/#1350).
  - `bin/ade-worker-run` + `bin/ade-new-worktree` + `bin/ade_claims.py` + `bin/completion-notice` + `bin/ade-paseo-guard` / `bin/ade_send_guard.py`.
  - `bin/load-watch` (20 s sampler, `admit --max-agents` reservation lock, calm boost, macOS `vm_stat` churn/pageins/swapins, GUI-hog trigger).
  - `~/ops/site-public-djbclark/bin/bgrun` + `bin/bg-offload` (CI-first offload to GitHub Actions / Forgejo, local `BG_TEST_SLOTS` / `BG_GRADLE_SLOTS`, Linux fallbacks already present in `bgrun`).
  - `bin/ade-coord` + `lib/ade-coord/daemon.js` (`coord.sock` IPC) + NATS JetStream (`docs/nats-coordination.md`: immutable `ADE_COORD_V1` stream on `ade.v1.>`; already enrolled on `bigmac` and `vps-hub`).
  - `docs/old-way-new-way.md` §C & `skills/paseo-fleet-transfer/SKILL.md` (cross-host Paseo messaging, `{serverId, agentId}` discipline, explicit artifact transfer).
- **External distributed-build prior art (web search 2026-12-06):**
  - `distcc` / `icecc` (compiler-level distribution with a central scheduler — fragile across heterogeneous OS/toolchains).
  - Bazel Remote Execution API (REAPI) + dynamic execution (clean action isolation and heterogeneous containers, but requires Bazel across every repo, which our heterogeneous Python/Rust/Swift/Go/Gradle/Nix repos do not use).
  - HashiCorp Nomad (coarse-grained job scheduler over heterogeneous pools — matches our granularity better, while Paseo + NATS JetStream already serve as our native agent harness and coordination bus).
- **Conclusion:** Reuse Paseo's full-mesh daemon RPC, NATS JetStream (`CoordDaemon` / `coord.sock` on a **disjoint** `ade.fleet.v1.*` namespace), `route_agent.py`, `ade-worker-run`, `load-watch`, and `bgrun` rather than introducing a second cluster scheduler.

---

## I. Operator Rulings (2026-12-06)

Locked in via `/steps` on 2026-12-06:

1. **Sequence & combined Phase 1 scope:** Author this architecture and phased design doc first, run a **`frontier` agent review** on it before writing implementation code, then implement **dispatched workers (`route_agent.py` + `ade-worker-run`) AND `bgrun` local builds/tests together** in Phase 1 (covering `djbclark-ade` and all other projects).
2. **Participating host pool:** Route across **`vps-hub`, `mac`, and `bigmac`**. Prefer non-interactive hosts first; spill onto whichever Mac is currently interactive **only** when non-interactive hosts are full, offline, or lack a required OS/provider. **Exclude `dann`** (`opencode`-only, no `djbclark-ade`, dedicated Dann host).
3. **Manual interactive-host switch + `load-watch` profiles + skill:** Provide a manual CLI switch (`bin/ade-fleet interactive set bigmac|mac|none`) synced across all fleet hosts via NATS/SSH runtime state, automatically swapping `load-watch` on both Macs between an **interactive** profile (lower load/RAM/agent thresholds, GUI-hog dialog enabled) and a **headless build/agent-box** profile (full utilization limits, GUI-hog disabled). Expose the switch and status check through an ADE skill (`skills/fleet-host/`).
4. **Rollout default:** After single-repo canary verification on `djbclark-ade`, make automatic cross-host distribution **default-on** for all repositories using `route_agent.py`/`ade-worker-run` and `bgrun`.

### Non-goals and preserved invariants

- **CI-first stays #1.** Public repo builds/full suites still go to GitHub Actions and private Linux builds still go to Forgejo/Hyades (`bin/bg-offload` untouched). Fleet offload handles work that would otherwise run *locally*: focused changed-file tests, `local`-approved / `pending` repos, macOS builds/tests, and CI-slow/failing fallback legs.
- **No weakening of trust or secret boundaries.** `vps-hub` does **not** receive broad SSH keys into `bigmac` or `mac`. Secrets never cross the wire in briefs, diffs, or archive payloads (every host authenticates locally via `sudo-secretspec`). Untrusted GitHub review rules (`ade.kind=external-review`, `bin/review-launch`) remain enforced — `bin/review-launch` / `bin/review-pr` stay pinned `--host local` in Phase 1.
- **Never interrupt running paid work.** Flipping the interactive host immediately steers *new* dispatches and builds, thaws any `SIGSTOP`ped GUI apps on the outgoing Mac, and updates `load-watch` profiles, but never kills or cancels already-running turns or builds.
- **Never create two writers on one worktree/branch.** Remote workers always execute in their own claimed worktree on a dedicated branch; `bg-fleet-offload` runs in an isolated shadow directory and never writes back into the caller's checkout.
- **Never auto-flip the interactive host.** Switching between `mac`, `bigmac`, and `none` is strictly manual (never triggered by idle timers, mouse/keyboard hooks, or autonomous agents).

---

## II. Measured Live Fleet Baseline (2026-12-06)

Probed live from `bigmac` on 2026-12-06:

| Host | OS / Arch | CPU / RAM | Paseo Daemon (`serverId`, ver) | Available Paseo Providers | `djbclark-ade` / `load-watch` / `bgrun` | NATS (`ade-coord`) | Outbound SSH |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`bigmac`** | macOS arm64 | 10 cores / 64 GiB | `srv_3QHQeiJniWBD`, `0.19.1` | `claude`, `codex`, `pi`, `antigravity`, `cursor`, `hermes`, `herdr-*`, `claude-mcp-chrome-devtools` | All present; `load-watch` launchd 20 s sampler active | Enrolled (`enrollment.json` present) | `mac` OK, `vps-hub` OK |
| **`mac`** | macOS arm64 | 8 cores / 16 GiB | `srv_Tx7RCZhoP1fs`, `0.19.1` | `claude`, `codex`, `pi`, `grok`, `herdr-omp` (`antigravity` unavailable, `cursor` error) | `djbclark-ade`, `load-watch` present; `bgrun` via site checkout | Not yet enrolled *(Phase 1 prereq)* | `bigmac` OK, `vps-hub` OK |
| **`vps-hub`** | NixOS Linux x86_64 | 8 cores / 24 GiB (`agents.slice` `MemoryMax=18G`) | `srv_N-kMZYxz7uv1`, `0.19.2` | `claude`, `codex`, `pi`, `antigravity`, `hermes`, `grok`, `claude-mcp-chrome-devtools` (`cursor` error) | `djbclark-ade` + `bgrun` present; `load-watch` not yet in `~/.local/bin` or systemd timer *(Phase 1 prereq)* | Enrolled (`enrollment.json` present) | `bigmac` FAIL, `mac` FAIL (asymmetric boundary) |
| **`dann`** *(excluded)* | Linux x86_64 | 6 cores / 12 GiB | `srv_DIviLykMZPIM`, `0.18.1` | `opencode` only | No `djbclark-ade` | Not enrolled | n/a |

### Key architectural consequences of the live topology

1. **Full-mesh Paseo RPC, asymmetric SSH.** All three participating daemons (`bigmac`, `mac`, `vps-hub`) see each other `online` via `paseo host ls --json` with full permissions (`daemon.read`, `workspace.read/write/manage`, `hub.execute`). SSH is Mac-origin only (`bigmac ↔ mac` and `{bigmac, mac} → vps-hub` succeed; `vps-hub → {bigmac, mac}` fails). **Design consequence:** Cross-host state and health telemetry MUST NOT rely on `vps-hub → Mac` SSH. NATS JetStream (`CoordDaemon` / `coord.sock`) on a **disjoint** `ade.fleet.v1.*` namespace is the canonical shared bus, with Mac-origin atomic SSH mirror writes as the offline/pre-enrollment fallback. In Phase 1B, Mac-origin leads (`bigmac` and `mac`) offload to `vps-hub` and the non-interactive Mac via SSH, while `vps-hub`-originated leads keep dispatches local on `vps-hub` until Phase 2's scoped 5-verb NATS RPC lands (delivering 100% of interactive-Mac relief immediately without a throwaway second transport).
2. **Heterogeneous provider & catalog availability.** `mac` lacks `antigravity` and `claude-mcp-chrome-devtools`, and both `mac` and `vps-hub` currently report `cursor` in error. **Design consequence:** Host selection cannot happen after a host-blind provider/model pick, nor can `resolve_family()` rely only on caller-local `paseo provider models`. Each host's beacon includes a compact per-provider catalog summary so `route_agent.py plan` resolves wildcard families (`gemini-*-neon`, `gpt-*-astra`), thinking options, and `--mcp` profiles against the **candidate target host's** catalog, while keeping model-quality trade-offs bounded (§V.A).
3. **Heterogeneous OS, RAM, cgroups, and power state.** `bigmac` has 64 GiB RAM, `mac` has 16 GiB RAM (and can be unplugged on battery or idle-sleep when headless!), and `vps-hub` runs NixOS x86_64 with an 18 GiB `agents.slice` cgroup v2 cap. **Design consequence:** Memory headroom on Linux cgroup v2 subtracts reclaimable `inactive_file` cache (`memory.stat`) and checks PSI `memory.pressure`; headless Macs report AC power / battery and wrap active offloaded builds/turns in `caffeinate -i -w <pid>`.
4. **Shared subscription quotas across hosts.** All three hosts draw from the same operator Claude, Codex, Gemini/Antigravity, and Pi subscription pools. **Design consequence:** Frontier reservation accounting (PR #1334/#1350) MUST be NATS-shared in Phase 1B (not deferred to Phase 2) with cross-daemon fail-closed recovery (§VIII).

---

## III. Configuration & Site Overlay Split

Because `djbclark-ade` is a public repository, hostnames, Tailscale URLs, `serverId`s, and per-host `exec_path`s never live in tracked repo config.

1. **Dedicated fleet config + loader (`config/fleet.toml` + `bin/ade_fleet_config.py`, mirrored cleanly into `config/ade.toml` if unified via `ade_config_export.py`):**
   - Avoids editing `config/ade.toml` directly without updating `LEGACY_PROJECTION` / `ade_config_export.py` (which would break `ade-config export-unified --check` in CI) and avoids `ade_config.merge_maps()` blindly replacing `[[fleet.host]]` arrays.
   - `config/fleet.toml` (tracked, generic defaults only):
     - `[fleet]`: `enabled = true` (flipped `true` in Phase 1C on 2026-12-07 after live canary verification across `bigmac`, `mac`, and `vps-hub`: Canary 1 live `vps-hub` worker + `ade-remote-sync` + cross-host `--lead-ack` + archive; Canary 2a/2b live `bgrun` dirty-tree offload to `vps-hub` + `.env`/symlink pre-read rejection; Canary 3 `ade-fleet interactive set mac` ↔ `bigmac` NATS/SSH sync + `gui-hog thaw`; Canary 4 shared NATS CAS frontier ledger cross-host reserve/read/release + `ade-paseo-guard` remote archived refusal), `nats_prefix = "ade.fleet.v1"`, `beacon_stale_seconds = 90`, `beacon_future_skew_seconds = 10`, `probe_cache_seconds = 15`, `ssh_connect_timeout_s = 3`, `build_shadow_ttl_days = 7`, `max_host_rank_tradeoff = 2`, `default_build_os = "same"`, `headless_mac_min_battery_pct = 40`, `headless_mac_require_ac_for_builds = true`.
     - `[fleet.profiles.interactive]` and `[fleet.profiles.headless]`: default `load-watch` (including `LW_BOOST_PER_CORE`) and `bgrun` tuning knobs (§IV.D).
   - Site-specific host inventory overlay: `~/.config/djbclark-ade/fleet.toml` (opened via `O_NOFOLLOW`, same-uid / non-group-or-world-writable check; managed via `site-public-djbclark`). Loader validates **unique `name` and `server_id`** across all `[[fleet.host]]` rows and rejects unknown keys fail-closed:
     ```toml
     schema_version = 1

     [fleet]
     default_interactive = "bigmac"

     [[fleet.host]]
     name = "bigmac"
     server_id = "srv_3QHQeiJniWBD"
     ssh_alias = "bigmac"
     os = "macos"
     arch = "arm64"
     eligible_workers = true
     eligible_builds = true
     interactive_candidate = true
     allow_private_repos = true
     max_agents_interactive = 6
     max_agents_headless = 20
     memory_cap_gb = 64
     exec_path = "/opt/homebrew/bin:/Users/djbclark/.local/bin:/Users/djbclark/.cargo/bin:/usr/local/bin:/usr/bin:/bin"
     capabilities = ["macos", "swift", "xcode", "tart", "apple-container", "browser"]
     repo_roots = ["~/src", "~/ops"]

     [[fleet.host]]
     name = "mac"
     server_id = "srv_Tx7RCZhoP1fs"
     ssh_alias = "mac"
     os = "macos"
     arch = "arm64"
     eligible_workers = true
     eligible_builds = true
     interactive_candidate = true
     allow_private_repos = true
     max_agents_interactive = 4
     max_agents_headless = 10
     memory_cap_gb = 16
     exec_path = "/opt/homebrew/bin:/Users/djbclark/.local/bin:/Users/djbclark/.cargo/bin:/usr/local/bin:/usr/bin:/bin"
     capabilities = ["macos", "swift", "browser"]
     repo_roots = ["~/src", "~/ops"]

     [[fleet.host]]
     name = "vps-hub"
     server_id = "srv_N-kMZYxz7uv1"
     ssh_alias = "vps-hub"
     os = "linux"
     arch = "x86_64"
     eligible_workers = true
     eligible_builds = true
     interactive_candidate = false
     allow_private_repos = true
     max_agents_headless = 14
     memory_cap_gb = 18
     cgroup_slice = "agents.slice"
     exec_path = "/home/djbclark/.local/bin:/etc/profiles/per-user/djbclark/bin:/home/djbclark/.nix-profile/bin:/run/current-system/sw/bin:/usr/bin:/bin"
     capabilities = ["linux", "nixos", "gradle-cache"]
     repo_roots = ["~/src", "~/ops"]

     [[fleet.host]]
     name = "dann"
     server_id = "srv_DIviLykMZPIM"
     os = "linux"
     arch = "x86_64"
     eligible_workers = false
     eligible_builds = false
     interactive_candidate = false
     allow_private_repos = false
     ```
2. **Optional per-repo overrides (`.ade/fleet.toml` in any project repo, strict schema like `.ade/rollout.toml`):**
   - Unknown keys fail validation (`ade-fleet check-repo --repo DIR`).
   - Allowed keys:
     - `schema = 1`
     - `worker_os = "any" | "macos" | "linux"` (default `"any"`)
     - `build_os = "same" | "any" | "macos" | "linux"` (default `"same"`; §VI.B)
     - `required_capabilities = [...]` (subset of declared host capabilities)
     - `local_only_paths = [...]` (repo-relative globs whose test runs never offload remotely, e.g. `qa/**`)
     - `macos_only_paths = [...]` (repo-relative globs that force `os = macos` even in a `build_os = "any"` repo, e.g. `tests/test_gui_hog*.py`, `macos/**`)
     - `extra_sync_excludes = [...]` (additional build-sync excludes beyond `.gitignore` and the mandatory security deny list)
     - `max_untracked_file_mib = 10` (optional cap override, bounded `<= 25`)

---

## IV. Control Plane: Disjoint NATS Topology, Interactive Switch, `load-watch` Profiles, Telemetry, and Skill

### A. Disjoint NATS subject & stream topology (`ade.fleet.v1.*`)

**Hard invariant:** `ADE_COORD_V1` owns wildcard `ade.v1.>` with immutable `discard: "new"`, `max_age: 0`, `deny_delete: true`, `deny_purge: true`, and `max_msgs: 1_000_000` (`lib/ade-coord/index.js:L89, L106-L107`). Fleet telemetry, interactive state, frontier reservations, and RPC MUST NEVER enter `ade.v1.>`.

All fleet traffic uses the disjoint namespace **`ade.fleet.v1.*`**:

| Subject(s) | Backing Stream / Transport | Retention & Bounds | Purpose |
| --- | --- | --- | --- |
| `ade.fleet.v1.health.<host>` | Dedicated JetStream stream `ADE_FLEET_HEALTH_V1` | `discard: "old"`, `max_msgs_per_subject: 1`, `max_age: 5m`, `max_bytes: 4 MiB` | 20 s host health & catalog beacons (published via `CoordDaemon` `coord.sock`, never per-tick `sudo-secretspec` spawns) |
| `ade.fleet.v1.interactive` | Dedicated JetStream stream `ADE_FLEET_STATE_V1` | `discard: "old"`, `max_msgs_per_subject: 64`, `max_bytes: 4 MiB`, CAS via `expect.lastSubjectSequence` | Authoritative manual `interactive_host` state |
| `ade.fleet.v1.frontier.ledger` | Same `ADE_FLEET_STATE_V1` stream | `discard: "old"`, `max_msgs_per_subject: 64` (stream-level), CAS via `expect.lastSubjectSequence` (readers use `last_by_subj`) | Shared cross-host frontier reservation ledger (Phase 1B, §VIII) |
| `ade.fleet.v1.exec.<host>` *(Phase 2)* | Plain **Core NATS** (outside all JetStream streams) | Ephemeral request-reply (no JetStream `PubAck` hijack, no permanent log) | Scoped 5-verb allowlisted RPC for `vps-hub → non-interactive Mac` |

### B. Authoritative interactive-host state & split-brain / wake-from-sleep safety

Stored in `ade.fleet.v1.interactive` and mirrored locally at `~/.local/state/djbclark-ade/fleet/interactive-host.json` (`mode 0600`, atomic temp + rename):

```json
{
  "schema_version": 1,
  "interactive_host": "bigmac",
  "previous_host": "mac",
  "nats_seq": 14,
  "hlc_ms": 1796565600000,
  "writer_host": "bigmac",
  "updated_at": "2026-12-06T14:00:00Z",
  "updated_by": "djbclark@bigmac",
  "reason": "working interactively at bigmac"
}
```

- Valid `interactive_host` values: any host with `interactive_candidate = true` (`bigmac`, `mac`), or `"none"` (both Macs headless).
- **Total-order conflict resolution (closes offline split-brain):** Records are ordered strictly by the HLC-first tuple **`(hlc_ms, nats_seq, writer_host)`**, where:
  - `hlc_ms = max(wall_clock_ms, max_seen_hlc_ms + 1)` is a hybrid logical clock timestamp advanced on every online or offline switch, so an offline manual switch (`nats_seq = 0`) strictly supersedes an older online record (`nats_seq > 0`) on `_apply-mirror` instead of being discarded.
  - `nats_seq` is the authoritative JetStream stream sequence when published online (`0` if written while disconnected from NATS; on reconnect the writer CAS-republishes to NATS preserving `hlc_ms`, giving `nats_seq > 0` which then strictly dominates the uncommitted `(hlc_ms, 0)` copy).
  - `writer_host` breaks any hypothetical tie lexically. Two distinct writes can never collide or mutually reject each other.
- **Wake-gap safety clamp & beacon gossip (closes sleeping-Mac hazard):**
  1. `load-watch sample` already computes `gap = t - st.get("t", 0)` (`bin/load-watch:L1931`). Whenever a Mac detects **boot or wake from sleep (`gap >= 120 s`)**, it clamps local `load-watch` to **`profile = interactive`** until **both** at least 60 s have elapsed **and** fresh `ade.fleet.v1.interactive` state has been confirmed (from NATS or a post-wake peer beacon / `_apply-mirror` update); if NATS remains unreachable after wake, the Mac stays conservatively clamped `interactive` until fresh state is confirmed (fail-safe toward UI responsiveness).
  2. Every host embeds its current `(hlc_ms, nats_seq, writer_host, interactive_host)` tuple inside `beacon.json`. Any host seeing a peer advertise an older tuple triggers `_apply-mirror` / NATS resync; any router seeing a Mac advertise `profile == "interactive"` in its live beacon treats that Mac as Tier 2 (`interactive`), never sending headless load onto a Mac that still considers itself interactive.
- **Fail-safe on missing/unreadable state:** If a Mac candidate cannot read either NATS or its local mirror, it fails safe to `profile = interactive` and emits a warning.

### C. `bin/ade-fleet` CLI & `skills/fleet-host/SKILL.md`

| Command | Behavior |
| --- | --- |
| `ade-fleet interactive show [--json]` | Prints current `interactive_host`, `(hlc_ms, nats_seq, writer_host)`, `updated_at`, `reason`, and checks whether any reachable host's mirror has drifted. |
| `ade-fleet interactive set <bigmac\|mac\|none> [--reason TEXT]` | Validates target; publishes to `ade.fleet.v1.interactive` via `coord.sock` CAS (if enrolled+online); writes local mirror atomically; pushes mirror via bounded parallel SSH (`ade-fleet interactive _apply-mirror` enforcing `(hlc_ms, nats_seq, writer_host)` ordering) to all SSH-reachable hosts; runs `bin/gui-hog thaw --all` on the outgoing Mac so no frozen app stays `SIGSTOP`ped while headless; prints per-host sync status and warns (read-only) if heavy agents/builds are currently running on the newly interactive host. Never kills running work. |
| `ade-fleet status [--json]` | Unified fleet table: host, role (`INTERACTIVE` / `HEADLESS` / `EXCLUDED`), OS/RAM, power (`AC` / `batt%`), load/core, avail RAM (or Linux `agents.slice` non-reclaimable headroom), running/max agents, build slots, available providers, beacon age, and `admit` verdict. |
| `ade-fleet probe [--refresh] [--json]` | Explicit diagnostic CLI: reads NATS beacons (or bounded parallel SSH fallback when `--refresh` is passed). **Note:** `route_agent.py plan` never invokes live SSH probes; it reads local cached beacons only (`< 50 ms`). |
| `ade-fleet gc [--days 7] [--dry-run]` | Sweeps expired ephemeral build shadows (`~/.cache/ade-fleet-builds/`, `7 days` + non-blocking `flock`). For remote worker worktrees (`~/src/<repo>-<slice>-wt`), NEVER prunes by age alone — enforces the full `ade-tidy` safety gate (`Archived == True`/absent, `.done.ack` present, zero active `ade_claims`, clean `git status --porcelain`, and `HEAD` confirmed on a remote via `git ls-remote`). |
| `ade-fleet check-repo --repo DIR` | Validates optional `.ade/fleet.toml` strictly (read-only). |

**Skill wrapper (`skills/fleet-host/SKILL.md`):**
- Canonical copy in `~/src/djbclark-ade/skills/fleet-host/`, linked into every TUI via `skill-everywhere`.
- Triggers on *"switch interactive host to mac"*, *"I'm on bigmac now"*, *"both macs headless"*, *"fleet status"*, or `"/fleet-host"`.
- Runs `~/src/djbclark-ade/bin/ade-fleet interactive set <target>` (or `status`) directly and reports per-host sync verification + any already-running jobs on the newly interactive host. Explicitly forbids agents from calling `interactive set` autonomously without a direct operator request.

### D. Automatic `load-watch` & `bgrun` profile switching (no daemon restarts)

`bin/load-watch` refactors its module-import threshold globals (`LOAD_PER_CORE`, `ADMIT_PER_CORE`, `ADMIT_BOOST_PER_CORE`, `ADMIT_MAX_AGENTS`, `MIN_FREE_MB`, `MAX_COMPRESSOR_S`, `MAX_SWAPINS_S`, `GUI_HOG`) into a `resolve_profile()` lookup evaluated on every `sample` and `admit` call from local `interactive-host.json` + NATS cache (explicit caller `LW_*` / `BG_*` env vars still override for tests).

| Knob | Interactive Mac (`host == interactive_host`) | Headless Mac (`host != interactive_host`) | Headless Linux (`vps-hub`) |
| --- | --- | --- | --- |
| `LW_ADMIT_PER_CORE` | `2.5` (keeps UI responsive) | `5.0` (`bigmac` 64G: `6.0`) | `5.0` |
| `LW_BOOST_PER_CORE` *(calm boost cap)* | **`2.5`** (prevents 10-min calm boost from overriding `2.5` back to `5.0`) | `5.0` (`bigmac` 64G: `6.0`) | `5.0` |
| `LW_LOAD_PER_CORE` (steer) | `3.5` | `6.0` | `6.0` |
| `LW_MAX_AGENTS` | `bigmac`: `6`, `mac`: `4` | `bigmac`: `20`, `mac`: `10` | `14` |
| `LW_MIN_FREE_MB` | `bigmac`: `2048`, `mac`: `1024` | `bigmac`: `980`, `mac`: `420` | `min(host_avail_mb, slice_avail_mb) >= 2048` (cgroup v2 `memory.max - (memory.current - inactive_file)`, corroborated by PSI `memory.pressure` `full avg10`) |
| `LW_MAX_COMPRESSOR_S` | `15000` | `30000` | n/a (Linux) |
| `LW_MAX_SWAPINS_S` | `100` | `300` | `300` |
| `LW_GUI_HOG` | `1` (native dialog enabled) | `0` (disabled; outgoing Mac runs `gui-hog thaw --all`) | `0` (disabled) |
| `bgrun` `BG_CPUS` | `2` | `bigmac`: `4`, `mac`: `3` | `4` |
| `bgrun` `BG_TEST_SLOTS` | `1` | `bigmac`: `3`, `mac`: `2` | `2` |
| `bgrun` `BG_GRADLE_SLOTS` | `1` (machine-wide invariant) | `1` (machine-wide invariant) | `1` (machine-wide invariant) |
| `bgrun` `BG_MAX_LOAD_PER_CORE` | `2.5` | `5.0` | `5.0` |

**Cross-host `load-watch` incident notifications on headless hosts:**
- `load-watch` on `vps-hub` and `mac` still steers blamed local agents directly on its own daemon.
- For `tell_watcher()` (`bin/load-watch:L1266`), `watcher.json` supports an optional `server_id` (resolved through the local Paseo peer registry `{serverId, agentId}` so `vps-hub`/`mac` can notify `WATCH all` wherever it lives), while `hermes-ping` remains the fallback alert channel.

### E. Health & catalog telemetry beacons

- On every 20 s `load-watch sample` tick (launchd on `bigmac`/`mac`; `ade-sched` systemd user timer on `vps-hub`), `load-watch` writes `~/.local/state/load-watch/beacon.json` atomically (`mode 0600`) and publishes it to `ade.fleet.v1.health.<host>` **strictly via `CoordDaemon`'s persistent local Unix socket (`coord.sock`)** — never spawning `sudo-secretspec` per sample (if `coord.sock` is down, write local `beacon.json` and log a throttled warning).
- Payload fields (~1.5–2 KiB, zero secrets):
  - Identity & interactive state tuple: `schema_version`, `host`, `server_id`, `os`, `arch`, `ts` (UTC), `profile` (`interactive` | `headless`), `interactive_state` (`{hlc_ms, nats_seq, writer_host, interactive_host}`)
  - Compute, memory & power: `cores`, `load1`, `load1_per_core`, `mem_total_mb`, `mem_avail_mb`, `slice_non_reclaimable_mb`, `slice_mem_max_mb`, `slice_psi_full_avg10` (Linux), `compressor_churn_pages_s`, `pageins_s`, `swapins_s`, `on_ac_power`, `battery_pct` (macOS `pmset -g batt`)
  - Concurrency & active frontier agents: `running_agents`, `reserved_agents`, `max_agents`, `test_slots_used`, `test_slots_max`, `gradle_slots_used`, `gradle_slots_max`, `active_frontier_agents` (list of `{agent_id, provider, launch_claim}` for fast cross-host frontier census)
  - Provider & model catalog summary (cached, refreshed every 300 s or on daemon restart): `providers_available`, `provider_catalogs` (`{provider: {models, thinking_options, modes, mcp_profiles}}`)
  - Verdicts: `admit_workers_ok`, `admit_builds_ok`, `refused_reasons`
- **Power gate on headless Macs:** If a headless Mac is running on battery with `battery_pct < headless_mac_min_battery_pct` (`40%`), set `admit_workers_ok = false` and `admit_builds_ok = false` (`low_battery`); if `headless_mac_require_ac_for_builds = true` and `on_ac_power == false`, set `admit_builds_ok = false` (`on_battery`). Active offloaded builds and remote turns on AC-powered headless Macs wrap execution in `caffeinate -i -w <pid>` to prevent macOS idle sleep mid-job.
- **Staleness & clock-skew bounds:** A beacon is valid iff `-10 s <= (now_utc - beacon.ts) <= 90 s` (`beacon_future_skew_seconds` .. `beacon_stale_seconds`). Outside that window, the host is skipped fail-closed (`stale_beacon` / `clock_skew`).

---

## V. Part A — Automatic Cross-Host Worker Distribution (`route_agent.py` + `ade-worker-run`)

### A. Joint `(model pool × host)` planning in `route_agent.py plan`

`route_agent.py plan` reads only local cached NATS/daemon beacons (`< 50 ms`, zero live SSH probes inside `plan`) and preserves every existing quota, freshness, `plenty_kinds`, `quality_max_rank_gap`, `reserved_pools`, and `frontier_order` invariant:

- **New CLI flags (backward-compatible defaults):**
  - `--host auto|local|<host-name>` (default `auto` after canary; `local` pins caller host)
  - `--os any|macos|linux` (inferred from `.ade/fleet.toml` + `kind`: `ui-automation` defaults to `macos`, all other kinds default to `any`)
  - `--require-cap CAP` (repeatable, e.g. `--require-cap xcode`)
  - `--local-only` (explicit alias for `--host local`)
- **Selection algorithm:**
  1. Compute quota-eligible `(service, model)` candidates for `kind` using existing `route_agent.py` rules.
  2. Read local cached fleet beacons (`interactive_host` + valid beacons; if `--host local`, consider self only).
  3. Filter candidate hosts by hard gates:
     - `eligible_workers == true`
     - Paseo peer `status == "online"` (from local daemon's `paseo host ls --json` or self)
     - Valid beacon (`-10 s <= age <= 90 s`), `admit_workers_ok == true`, `running_agents + reserved_agents < max_agents`
     - OS, `required_capabilities`, and `--mcp` profile match against the host's `provider_catalogs`
     - If repo is private or visibility unknown: `allow_private_repos == true`
     - Caller→target launch transport available (Phase 1B: Mac-origin SSH for `{bigmac, mac} → {vps-hub, other-mac}`; `vps-hub`-origin stays local on `vps-hub` until Phase 2 NATS RPC)
  4. Resolve wildcard model families (`gemini-*-neon`, `gpt-*-astra`) and `--thinking` / `--mode` flags against each **candidate target host's** `provider_catalogs` (so a lead on `mac` can cleanly plan `antigravity-neon`/`carbon` onto `vps-hub` or `bigmac` without hitting local `antigravity`-unavailable warnings!).
  5. **Quality-preserving two-tier host ranking (fixes rank-regression hazard):**
     - **`frontier` slices:** Pool selection (`frontier_order`, `_frontier_tail`, `fable_short`, shared frontier ledger) is **100% lexicographically primary**. Never downgrade a `frontier` model to avoid placing one session on the interactive Mac. Host tier (`non-interactive` vs `interactive`) chooses *where* to run the winning pool (preferring highest-capacity non-interactive host that has that pool available, spilling to interactive Mac only if none can).
     - **`judgment`, `code`, `research`, `ui-automation`:** Tier 1 (`non-interactive` host, where `host != interactive_host` AND `beacon.profile != "interactive"`) beats Tier 2 (`interactive_host`) **only** when `best_tier1.rank_for(kind) - best_tier2.rank_for(kind) <= fleet.max_host_rank_tradeoff` (default **`2`** rank steps — so `codex` `r13` on `mac` or `antigravity-neon` `r2` on `vps-hub` offloads `claude` `r12`/`r1` cleanly, while `composer-2.5` `r20` never displaces `antigravity-neon` `r13`!). Inside a tier, rank by `service_score` + small host capacity tie-break (`free_agent_ratio`, `load_headroom`, `mem_headroom`, `+0.5` warm-repo bonus).
     - **`bulk`, `mechanical`:** Non-interactive Tier 1 preferred across the full `quality_max_rank_gap`.
     - **Tier 2 spillover:** Used only when Tier 1 has no eligible `(service, host)` within the rank cap, and still gated by the interactive Mac's stricter `admit_workers_ok` (`2.5`/core, `LW_BOOST_PER_CORE=2.5`).
  6. **Output:** `plan --json` emits `target_host`, `target_server_id`, `host_tier`, `host_reason`, `host_candidates_rejected`, and `Choice.dispatch` carrying `--target-host <host>` when remote.

### B. Remote launch, brief safety, guarded completion, and archiving (`bin/ade-worker-run --target-host <host>`)

1. **Brief local-path preflight & git ref verification (on lead host):**
   - Scan all path tokens in the brief (reusing `ade-worker-run:L943` `_PATH` / `_MENTIONED_REPORT`): if the brief references any existing local file/directory **outside** the target clean repo checkout (e.g., an untracked file in a sibling `*-wt` worktree, `/tmp/*`, or `~/.local/state/*` input files), **auto-pin the launch to `--host local`** with a 1-line stderr notice (`ade-worker-run: brief references local-only path <p>; running locally`) unless `--force-remote` was passed.
   - Resolve both `origin` and any configured push/fork remote (`branch.<name>.pushRemote`, `remote.pushDefault`, `git config bgoffload.remote`). If `--worktree DIR` has uncommitted tracked edits or commits unreachable from the advertised remotes (`git ls-remote`), refuse remote launch with an actionable message (`push your branch first, or pass --host local`).
   - For `frontier` slices: claim `launch_claim` atomically on the **shared NATS frontier ledger** (`ade.fleet.v1.frontier.ledger`) with `origin_server_id` and `target_server_id` *before* SSHing to the target (§VIII).
2. **Authoritative target-side admission & slot reservation:**
   - Acquire a live reservation on the target host (`load-watch admit --wait 0 --max-agents --json`), releasing it in a `finally` block once the worker spawns or fails. On `exit 75` (race since `plan`), try the next Tier-1 host once before returning `exit 75`.
3. **Target-side worktree & claim provisioning (`bin/ade-remote-worktree`):**
   - Idempotently ensures `~/src/<repo>` exists on the target host (allowing public upstream `origin` clones when the configured fork/push remote is owned by `djbclark` / `frdminc` / `forgejo.mit.edu/djbclark`; never copies caller `.git/config`), fetches `origin` + push remote, checks both local refs and `git ls-remote` across `origin`/push remotes so remote worker branches are globally collision-free (disambiguating `<slice>-<target-host>-<short-rand>` if `<slice>` already exists on a remote or locally), creates linked worktree `~/src/<repo>-<branch>-wt` at exact `base_sha` with `--ownerless` `ade_claims` claim, and returns `{repo_path, worktree_path, branch, base_sha, claim_id}`.
4. **Target-side footer generation & launch (fixes double-label / skipped-stub bug):**
   - **Never** prepend `Footer values:` on the lead host. Pass the stripped brief (with any caller-local `Report:` label removed into the lead's local mirror mapping, plus an optional cross-OS repo-root translation note when `target.os != caller.os`) over stdin (`--brief-file -`) to target-side `ade-worker-run` via `ssh -o BatchMode=yes`:
     ```sh
     ssh -o BatchMode=yes <target> ~/src/djbclark-ade/bin/ade-worker-run \
       --lead <LEAD> --on-behalf-of-lead --lead-host <LOCAL> --lead-server-id <LOCAL_SRV> \
       --slice <SLICE> --repo <REPO> --cwd <REMOTE_REPO> --worktree <REMOTE_WT> \
       [--remote-frontier-claim-token <TOKEN>] --brief-file - -- <paseo run args...>
     ```
   - Target-side `ade-worker-run` generates `remoteReportPath` + `remoteDonePath`, atomically writes `STATUS: working`, appends `Footer values:` (including `{lead_server_id}`), writes the `NO-REPORT` launch receipt, places the worker in `WORKERS <repo>` on the target Paseo daemon, binds the target `ade_claims` owner, attaches `<target_server_id>:<agent_id>` to the shared frontier ledger if `frontier`, and returns `{host, serverId, agentId, workspaceId, windowName, tabName, reportPath, donePath}`.
   - *(Note: Phase 1 omits any raw `paseo workspace create --isolation worktree` second transport; `vps-hub → non-interactive Mac` worker/build dispatch ships uniformly on Phase 2's 5-verb allowlisted Core NATS RPC `ade.fleet.v1.exec.<host>`.)*
5. **Guarded cross-host completion, report materialization, & `--lead-ack` (closes `CRITICAL-3`):**
   - **No raw `wss://` URLs:** All cross-host sends address `{serverId, agentId}` through the local Paseo daemon's paired peer registry (`docs/old-way-new-way.md` §C1).
   - **Close `ade-paseo-guard` / `ade_send_guard.py` remote bypass (`ls-02`):** Extend `ade-paseo-guard` and `ade_send_guard.py` so `--host` / `serverId` sends inspect `Archived` on the target daemon before sending. If the target agent is `Archived: true` on a remote daemon, resolve remote succession (via NATS / target query) or **fail closed (`exit 4`)** — never silently un-archive a handed-off ex-lead!
   - **Ordered report materialization BEFORE waking the lead (closes read-before-sync race):**
     - Lead-side `ade-worker-run --target-host` writes the local `.remote.json` sidecar (`{host, serverId, agentId, workspaceId, remoteWorktree, remoteReportPath, remoteDonePath, localReportPath, localDonePath}`).
     - **NATS-enrolled leads:** `completion-notice --send` uploads verified report bytes to NATS Object Store (`docs/nats-coordination.md`), and lead-side intake (extended in Phase 1B beyond `lib/ade-coord/delivery.js` artifact reference recording) atomically materializes `localReportPath` and writes `localDonePath` *before* dispatching the wake prompt to the lead.
     - **Non-enrolled leads (all other projects):** Lead-side `ade-worker-run --target-host` spawns a detached `bin/ade-remote-sync` watcher (and `bin/wait-file` joins `.remote.json` directly); the target worker writes `remoteReportPath` + `remoteDonePath` and passes `--defer-wake-to-sync` (or `ade-remote-sync` atomically pulls `remoteReportPath` up to `8 MiB` into `localReportPath`, touches `localDonePath`, and *then* delivers the completion wake to the local lead). If a direct notice arrives first, `ade-remote-sync --once` synchronously materializes `localReportPath` before the lead reads it. Thus a woken lead reading `localReportPath` always sees the full `DONE` report rather than a `STATUS: working` stub.
   - **Cross-host `completion-notice --lead-ack`:** When `--lead-ack --done <localDonePath>` finds sibling `.remote.json`, it inspects `{target_server_id, worker_id}` on the target daemon, sends the prompt ack via paired `{target_server_id, worker_id}` once idle, writes `localDonePath.ack`, **and** mirrors `remoteDonePath.ack` onto the target host so target-host `ade-tidy` and `archive-window` unblock cleanly.
6. **Remote archiving & cleanup:**
   - `ade-worker-run archive-window --target-host <host>` verifies `.done.ack`, pushed branch (`git ls-remote`), and clean worktree on the target host before archiving finished remote workers.

---

## VI. Part B — Automatic Cross-Host `bgrun` Local Builds & Tests

Built **together with Part A in Phase 1** so heavy local tests and builds stop heating up the interactive Mac.

### A. Exact decision order inside `bgrun`

```
bgrun <CMD...>
  ├─ 1. CI-first & local-approval gate (`load-watch ci`, `ci_release`, `bg_ticket_honour`, `bg_approval_consume`)
  │       ├─ `ci` build/full-suite -> bin/bg-offload (GitHub Actions public, Forgejo private) — UNCHANGED
  │       └─ If `ci_release`, `bg_ticket_honour`, or `bg_approval_consume` matched -> set BG_LOCAL_ONLY=1 (never offload!)
  ├─ 2. Fleet Build Offload (`bin/bg-fleet-offload`) — NEW
  │       ├─ Triggered when:
  │       │    • BG_FLEET_OFFLOAD != 0 and BG_LOCAL_ONLY != 1
  │       │    • Current host IS interactive_host, OR local `load-watch admit --wait 0` is hot
  │       │    • Command & cwd pass eligibility, OS-affinity, and security checks
  │       │    • A non-interactive fleet host passes OS/power/toolchain/admit checks
  │       └─► Syncs worktree safely -> runs `ade-fleet-exec` (deterministic `exec_path`, headless `bgrun`, `BG_FLEET_OFFLOAD=0`, NDJSON lease heartbeats) -> streams output + exact exit code
  └─ 3. Local execution (fallback or ineligible/pinned-local)
          └─► Local `load-watch admit` (interactive or headless profile) + local slots + `taskpolicy -c utility` — UNCHANGED
```

### B. Eligibility & OS-affinity rules (eliminating silent false-PASS skips)

1. **Never offload (always falls back cleanly to local — never `exit 3` for foreign targets):**
   - Non-git directory, or command referencing an existing path outside the repo top (`foreign_target` -> local fallback).
   - `ci_release` commands (`just release*`, `release.py`), `bg_ticket_honour` / `bg_approval_consume` locally approved runs, `bgrun approve-local`, `bgrun container ...`.
   - Interactive stdin (`[ -t 0 ]` REPL/editor) or host-bound tools: `adb`, `handqa`, `tart`, `container`, `launchctl`, `osascript`, `sudo`, `sudo-ask`, `paseo`, `ansible-playbook` (localhost), `open`, `pbcopy`.
   - Commands touching a path matching `.ade/fleet.toml` `local_only_paths` (e.g., `qa/**`).
   - Dirty worktrees with modified submodule gitlinks (`mode 160000` in `git status`) or unhydrated Git LFS pointers (Phase 1 safe fallback to local).
2. **OS-affinity default = `"same"` (prevents silent Darwin-skip false-PASS on Linux!):**
   - **macOS-required (`os = macos`):** `swift`, `xcodebuild`, `xcrun`, `codesign`, `brew`, paths matching `.ade/fleet.toml` `macos_only_paths`, or `build_os = "macos"`. Offloads `bigmac ↔ mac` only; never sent to `vps-hub`.
   - **Linux-preferred (`os = linux`):** `nix`, `nixos-*`, or `build_os = "linux"`. Offloads to `vps-hub`.
   - **Always portable allowlist (`os = any`):** `gradlew` / `gradle` (hits `vps-hub`'s local Gradle remote build cache!), `ruff`, `shellcheck`, `ade-lint`, `actionlint`.
   - **All other commands (`pytest`, `cargo test`, `go test`, `npm`/`bun` test):** Default to **`build_os = "same"`** (so `bigmac` offloads to headless `mac`, and `mac` offloads to headless 64 GiB `bigmac` — exact OS/arch parity!). Repos that want Linux offload on `vps-hub` declare `build_os = "any"` (plus `macos_only_paths = ["tests/test_gui_hog*.py", "macos/**"]`) in `.ade/fleet.toml`.
   - **Cross-OS all-skipped pytest guard:** Whenever a `pytest` command runs cross-OS (e.g., `macos → linux` under `build_os = "any"`), if pytest exits `5` (no tests collected) or reports `0 passed` with `> 0 skipped`, `bg-fleet-offload` treats it as an OS-skip mismatch and automatically re-runs on a `same`-OS host or locally!

### C. Safe dirty-worktree synchronization, per-shadow caches, and NDJSON lease protocol

1. **Isolated shadow directory on target host:**
   - Path: `~/.cache/ade-fleet-builds/<origin-host>/<repo-slug>-<sha256(origin_wt_path)[:12]>/` (`mode 0700` parent).
   - **Non-blocking per-shadow `flock(LOCK_EX | LOCK_NB)`:** If another build from the exact same worktree already holds this shadow, immediately try the next headless host or fall back locally (never double-queue behind a shadow lock before target `bgrun` slots).
2. **Full-tree pre-read security filter (closes `HIGH-1`):**
   - Build two distinct screening sets before reading file bytes:
     - **Touched paths** (for secret-deny + size caps): union of `git diff --name-only HEAD`, `git diff --cached --name-only`, and `git ls-files --others --exclude-standard` (never the entire unchanged index!).
     - **All tracked/staged/untracked symlinks** (for symlink-escape screening): `mode 120000` entries only from `git ls-files --stage`, plus any symlinks in the touched/untracked set.
   - Reject/block before reading bytes if:
     - Any symlink in the tree (tracked, staged, or untracked) has an absolute target or escapes the repo root lexically (`..`) or via `realpath` (`bin/review-launch:L57-L60` invariant), OR points to a denied secret path.
     - Any touched path matches `config/secret-deny.toml` OR the extended build-sync deny list (`*credentials*`, `*secret*`, `auth.json`, `.npmrc`, `.pypirc`, `*.keystore`, `*.jks`, `*.kdbx`, `*.age`, `*.tfstate*`, `*.key`, `*-key.pem`, `*.key.pem`, `privkey*.pem`, `.env`, `.env.*`), with safe template allowlist entries (`.env.example`, `.env.sample`, `.env.template`, `*.pub`) honored **only** for verified regular non-symlink files (checking both lexical path and `realpath`).
     - Any touched file exceeds `10 MiB` or total sync payload exceeds `32 MiB` (falls back to local `bgrun` with a clear reason).
3. **Git index-faithful delta sync (closes `§XI.1` index & mode edge cases):**
   - Target warms `~/.cache/ade-fleet-builds/_mirrors/<repo-slug>.git` (`git fetch origin`, bounded 60 s).
   - If caller `HEAD` has unpushed commits, first screen **every path modified/added across all unpushed commits** (`git log --name-only --pretty=format: <remote-base>..HEAD` and unpushed blob sizes via `git rev-list --objects`) against the exact same secret-deny list and size caps (falling back to local `bgrun` if any unpushed commit ever touched a denied secret path, even if later deleted!), then stream `git bundle create - <remote-base>..HEAD` over SSH; target checks out `--force <HEAD_SHA>` and cleans stale untracked files tracked in `<shadow>/.ade-synced-untracked` while preserving `-e .venv -e node_modules -e target -e .gradle`.
   - Apply **two** separate patches so `.git/index` matches the caller exactly (required by `test_ade_lint`, `test_git_guard`, `test_repo_preflight`):
     1. Staged delta: `git diff --binary --cached HEAD` → `git apply --index`
     2. Unstaged delta: `git diff --binary` → `git apply`
   - Stream filtered non-ignored untracked regular files via Python `tarfile` preserving only `0o700 if (mode & 0o111) else 0o600` (never copying symlinks, FIFOs, sockets, `.git/hooks`, or `.git/config`).
4. **Per-shadow mutable environments + shared immutable package caches (closes `HIGH-6`):**
   - **Never** share `.venv/`, `node_modules/`, or `target/` across different worktrees (avoids editable-install `.pth` cross-worktree test poisoning and Cargo lock thrashing).
   - Keep `.venv/`, `node_modules/`, and `target/` inside each worktree's own shadow directory (reused instantly on repeat runs of that worktree), backed by concurrency-safe host-global package caches: `UV_CACHE_DIR` (`uv` reflinks/hardlinks `.venv` in <200 ms), `CARGO_HOME`, pnpm content-addressable store, and `~/.gradle/caches` + `vps-hub`'s local Gradle remote cache.
5. **NDJSON lease-heartbeat execution (`bin/ade-fleet-exec`, closes `HIGH-4` & `HIGH-5`):**
   - `bg-fleet-offload` opens a dedicated stdin pipe to `ssh -o BatchMode=yes -o ConnectTimeout=3 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 <target> ~/src/djbclark-ade/bin/ade-fleet-exec` (never connecting caller stdin directly!).
   - **Line 1 (newline-framed JSON):** `{shadow_dir, rel_subdir, argv, env_allowlist, run_id, caller_host}`.
   - **Heartbeat loop:** `bg-fleet-offload` writes `{"op":"ping"}\n` every `15 s` until the remote process exits.
   - **Deterministic target `PATH`:** `ade-fleet-exec` sets `PATH` from the target host's configured `fleet.toml` `exec_path` (plus `<shadow>/.venv/bin` if present), never relying on `sshd`'s bare `/usr/bin:/bin` and never importing macOS Homebrew paths onto NixOS.
   - **Execution & cleanup:** `ade-fleet-exec` starts target `bgrun` (`BG_FLEET_OFFLOAD=0`, `ADE_FLEET_NO_RECURSION=1`, headless profile, `caffeinate -i -w` on AC-powered headless Macs, target `bin/deadline` backstop) in its own process group (`setsid`), streams stdout/stderr live, and kills the entire PGID (`SIGTERM` → 5 s → `SIGKILL`) immediately on **stdin EOF OR 45 s without a heartbeat ping** (closes half-open TCP drops on laptop lid-close!).

---

## VII. How This Covers All Other Projects

1. **Zero-touch adoption for all repos using ADE:**
   - Every repo lead already calls `~/src/djbclark-ade/bin/route_agent.py plan` + `bin/ade-worker-run` (`skills/fan-out` §3) and `~/ops/site-private-djbclark/bin/bgrun` (`~/AGENTS.md` item 34).
   - Once Phase 1 passes canary verification on `djbclark-ade` and flips `fleet.enabled = true`, **every project (`tendcf`, `plektra`, `cfengine-all`, `site-public-djbclark`, `paseo`, `techno-euphora`, `stayturgid`, etc.) automatically distributes workers and eligible local builds**.
2. **Docs, skill, and lead heads-up (at Phase 1C cutover):**
   - Update `skills/fan-out/SKILL.md` (document `--host`, `--os`, `--local-only`, `.remote.json`, and cross-host `--lead-ack`).
   - Ship `skills/fleet-host/SKILL.md` linked everywhere via `skill-everywhere`.
   - Broadcast one concise notice to active repo leads via `bin/ade-tell-all-local`.
3. **New project leads (Phase 2):**
   - Extend `bin/ade-lead-of ensure` and `bin/ade-self-session` to consult `ade-fleet` when spawning new non-interactive repo leads so they also default away from the interactive Mac.

---

## VIII. Interaction with Existing ADE Subsystems (Including PR #1350 Frontier Ledger)

| Subsystem | Interaction & Required Contract |
| --- | --- |
| **Frontier reservation ledger (`ade1c634` / PR #1350)** | **Pulled into Phase 1B (fixes `CRITICAL-2`).** Store the canonical ledger in JetStream subject `ade.fleet.v1.frontier.ledger` (on `ADE_FLEET_STATE_V1`, `max_msgs_per_subject: 64`, `discard: "old"`, atomic CAS via `expect.lastSubjectSequence`, readers using `last_by_subj`, mirrored locally at `0600`; fail closed on NATS error for `frontier`). Each reservation row carries `origin_server_id`, `target_server_id`, and host-qualified consumers `<server_id>:<agent_id>`. Lead-side `ade-worker-run --target-host` acquires `launch_claim` on the shared ledger and passes `--remote-frontier-claim-token <token>` (accepted only with `--on-behalf-of-lead` + `--lead-server-id`); target-side `ade-worker-run` verifies `(id, launch_claim == token, target_server_id == local_server_id)` and attaches `<local_server_id>:<agent_id>` on spawn. `unreserved_frontier_consumers` aggregates live agents across all fleet daemons (`active_frontier_agents` in beacons + Paseo peer census); `recover --settle` (`_verify_no_live_claim`) **must inspect `row["target_server_id"]` directly and FAIL CLOSED if unreachable**. Reconciliation watermarks add a `+5.0 s` clock-skew margin (`reading_at >= released_at + 5.0`). |
| **NATS `ade-coord` (`docs/nats-coordination.md`)** | `ADE_COORD_V1` (`ade.v1.>`) stays completely untouched. Fleet subjects live on disjoint `ade.fleet.v1.*` streams (`ADE_FLEET_HEALTH_V1`, `ADE_FLEET_STATE_V1`) plus Core NATS `ade.fleet.v1.exec.<host>` (Phase 2), accessed through `CoordDaemon`'s `coord.sock` IPC. Enrolling `mac` in NATS is a Phase 1 prerequisite. |
| **`ade-paseo-guard` & `ade_send_guard.py`** | Close the `--host` bypass (`CRITICAL-3`): cross-host sends use paired `{serverId, agentId}` and verify `Archived == False` on the target daemon before sending (resolving remote succession or failing closed with `exit 4`). |
| **`ade_claims` (`docs/git-guard.md`)** | Worktree claims stay host-local where each worktree lives (`ade-remote-worktree` creates `--ownerless`; target `ade-worker-run` binds to the worker's Paseo ID). |
| **`bin/review-launch` / `bin/review-pr`** | Pinned `--host local` in Phase 1 (preserves external-PR sandbox and per-model check cache untouched). |
| **`bin/ade-auto-permit` / `ade-yolo`** | `ade-yolo` plugin verified running on `bigmac`, `mac`, and `vps-hub` so headless workers launch unattended and never stall on permission cards. |
| **`docs/rollout.md` (`.ade/rollout.toml`)** | Rollouts still drain remote-first (`vps-hub` → headless Mac → interactive Mac last), reading `ade-fleet interactive show` to confirm which Mac is interactive. |

---

## IX. Security, Failure Modes, and Mitigations

| # | Failure Mode / Threat | Mitigation |
| --- | --- | --- |
| 1 | **JetStream `ADE_COORD_V1` exhaustion / RPC `PubAck` hijack** | Disjoint `ade.fleet.v1.*` namespace: bounded `ADE_FLEET_HEALTH_V1` (`max_msgs_per_subject: 1`, `max_age: 5m`), `ADE_FLEET_STATE_V1`, Core NATS for Phase 2 RPC; publish via `coord.sock` only. |
| 2 | **Cross-host frontier double-spend / false `--settle`** | Phase-1B NATS CAS ledger (`ade.fleet.v1.frontier.ledger`), single-claim `--remote-frontier-claim-token` handshake, fail-closed `target_server_id` inspection on `recover --settle`, `+5 s` clock margin. |
| 3 | **Zombie ex-lead resurrection (`ls-02`) & un-materialized reports** | Paired `{serverId, agentId}` sends guarded on remote `Archived` state; eager `ade-remote-sync` report materialization; `.remote.json`-aware `completion-notice --lead-ack` mirroring `<remoteDonePath>.ack`. |
| 4 | **Secret leak / host-file read in dirty-tree build sync** | Full-tree pre-read filter across staged + unstaged + `git ls-files --stage` (`120000` symlinks) + untracked; extended build-sync deny list; lexical + `realpath` symlink-escape refusal; `10 MiB` file / `32 MiB` total caps; strict env allowlist. |
| 5 | **Command injection / offload recursion** | Zero shell-string interpolation (`ade-fleet-exec` JSON argv `shell=False`); hard-set `BG_FLEET_OFFLOAD=0` and `ADE_FLEET_NO_RECURSION=1` on target. |
| 6 | **Orphaned builds on caller cancel or laptop sleep** | Dedicated NDJSON pipe sending 15 s heartbeats + `ServerAliveInterval=10` + 45 s lease timeout + stdin EOF → remote PGID `SIGTERM` → 5 s → `SIGKILL` + target `bin/deadline`. |
| 7 | **Cross-worktree `.venv` `.pth` test poisoning / Cargo lock thrash** | Mutable `.venv`/`target`/`node_modules` stay strictly per-shadow-worktree; share only global immutable caches (`UV_CACHE_DIR`, `CARGO_HOME`, pnpm store, `~/.gradle/caches`). |
| 8 | **Interactive Mac `2.5`/core defeated by calm boost or wake-from-sleep** | Interactive profile sets `LW_BOOST_PER_CORE = 2.5`; wake-gap (`gap >= 120 s`) clamps Macs to `interactive` until >= 60 s elapsed AND fresh state confirmed; beacon gossips `(hlc_ms, nats_seq, writer_host)`. |
| 9 | **False-PASS skipped Darwin tests on Linux** | Default untagged `build_os = "same"`; `macos_only_paths` in `.ade/fleet.toml`; cross-OS all-skipped pytest detector forces `same`-OS / local rerun. |
| 10 | **Headless Mac idle-sleep or battery drain** | `on_ac_power` + `battery_pct` gate in Mac beacons; `caffeinate -i -w <pid>` wraps active offloaded builds/turns on AC-powered headless Macs. |
| 11 | **Silent loss of local-only brief inputs or local approvals** | Brief path scanner auto-pins local-only sibling/tmp/state paths to `--host local`; `bgrun` forces `BG_LOCAL_ONLY=1` on `ci_release`, `bg_ticket_honour`, and `bg_approval_consume`. |
| 12 | **Asymmetric SSH (`vps-hub → Mac` blocked)** | Zero broad SSH keys on `vps-hub`; Phase 1B Mac-origin SSH + `vps-hub` local; Phase 2 scoped 5-verb Core NATS RPC allowlist. |

---

## X. Host Provisioning Prerequisites & Phased Implementation Plan

### Host provisioning prerequisites (before Phase 1C canary)

1. **`vps-hub`:**
   - Provision `ADE_FLEET_HEALTH_V1` and `ADE_FLEET_STATE_V1` JetStream streams on the NATS broker (`ade.fleet.v1.*`, disjoint from `ADE_COORD_V1`).
   - Symlink `~/src/djbclark-ade/bin/load-watch` → `~/.local/bin/load-watch` and install systemd user timer (`load-watch install --backend systemd`, 20 s sampler publishing `beacon.json` via `coord.sock`).
   - Symlink `~/ops/site-private-djbclark/bin/bgrun` → `~/.local/bin/bgrun` (verify Linux `flock` mode) and confirm `ade-yolo` plugin is running.
2. **`mac`:**
   - Enroll `mac` in NATS `ade-coord` (required for shared Phase-1B frontier ledger + real-time beacons/interactive state).
   - Verify `~/.local/bin/bgrun`, `load-watch` launchd job, and `ade-yolo` plugin are active.
   - Install `~/.config/djbclark-ade/fleet.toml` overlay.
3. **`bigmac`:**
   - Already has `paseo 0.19.1`, `load-watch`, `bgrun`, `ade-coord`, and all providers; install `~/.config/djbclark-ade/fleet.toml` overlay.
4. **`dann`:**
   - No changes; explicitly marked `eligible_workers = false`, `eligible_builds = false`.

### Phased implementation & verification

- **Phase 0 (this PR):** Merge reviewed `docs/fleet-load-distribution.md` after operator sign-off (no live behavior changes).
- **Phase 1A — Control plane, interactive switch, `load-watch` profiles, skill:**
  - `config/fleet.toml` + `bin/ade_fleet_config.py` (strict overlay loader with unique `name`/`server_id`, `O_NOFOLLOW`, same-uid checks).
  - NATS `ADE_FLEET_HEALTH_V1` / `ADE_FLEET_STATE_V1` provisioning + `coord.sock` IPC publish/read verbs in `lib/ade-coord/daemon.js`.
  - `bin/ade-fleet` (`status`, `interactive show|set|_apply-mirror` with `(hlc_ms, nats_seq, writer_host)` ordering + `gui-hog thaw --all`, `probe`, `gc` with full `ade-tidy` worktree gate, `check-repo`) + `skills/fleet-host/SKILL.md`.
  - `bin/load-watch` refactored `resolve_profile()` (including `LW_BOOST_PER_CORE = 2.5` interactive cap, wake-gap 60 s interactive clamp, Linux cgroup v2 `memory.stat` non-reclaimable + PSI headroom, macOS AC/battery gate, 300 s cached provider catalog summary, `beacon.json` + `coord.sock` publish, cross-host `watcher.json` `server_id`).
- **Phase 1B — Distributed workers + distributed `bgrun` builds + shared frontier ledger (shipped together):**
  - Shared NATS CAS frontier ledger (`ade.fleet.v1.frontier.ledger`), host-qualified consumers, `--remote-frontier-claim-token` handshake, fail-closed `recover --settle` across `target_server_id`.
  - `bin/ade_fleet_router.py` + `bin/route_agent.py plan` joint `(service × host)` scoring (`max_host_rank_tradeoff = 2`, pool-primary `frontier`, target-host catalog resolution, local-only beacon reads `< 50 ms`).
  - `bin/ade-remote-worktree` (supporting `origin` + fork `pushRemote`), `bin/ade-worker-run --target-host` (brief local-path auto-pin, target-side footer/stub/`NO-REPORT` generation), `bin/ade-remote-sync` + `bin/wait-file` `.remote.json` hook, guarded `ade-paseo-guard`/`ade_send_guard.py` remote `Archived` check, `.remote.json`-aware `completion-notice --lead-ack`, remote `archive-window`.
  - `bin/ade-fleet-exec` (NDJSON 15 s lease heartbeats, 45 s / EOF PGID kill, deterministic `exec_path`, `caffeinate -i -w`, per-shadow `.venv`/`target`/`node_modules` + global package caches) + `~/ops/site-public-djbclark/bin/bg-fleet-offload` (full-tree secret/symlink filter, two-patch index-faithful sync, `build_os = "same"` default + all-skipped pytest guard) + `bgrun` integration (`BG_LOCAL_ONLY=1` on releases/local-approvals; separate `site-public-djbclark` PR with operator yes).
- **Phase 1C — Canary verification on `djbclark-ade` & default-on cutover:**
  1. Canary 1 (worker offload + frontier + completion): With `interactive_host = bigmac`, plan + launch both a regular and a `frontier` slice on `djbclark-ade`; verify placement on `vps-hub` or `mac`, shared frontier ledger reservation & settlement, eager report materialization, `--lead-ack` mirroring `<remoteDonePath>.ack`, and clean remote archive.
  2. Canary 2a (`bgrun` clean dirty-tree offload) & Canary 2b (security rejection): Run 2a from interactive `bigmac` with `bgrun pytest` on a clean worktree containing staged + unstaged edits and an untracked test (verifying index-faithful execution on headless host, exact exit code, and Ctrl-C / SSH-drop PGID kill within 45 s); run 2b separately with a `.env` secret fixture and an escaping-symlink fixture (verifying pre-read rejection with zero remote transfer and safe local fallback).
  3. Canary 3 (interactive switch `bigmac` ↔ `mac` + wake clamp): Run `ade-fleet interactive set mac`; verify `(hlc_ms, nats_seq, writer_host)` sync to all 3 hosts, `gui-hog thaw --all` on `bigmac`, `load-watch` profile swap (`LW_BOOST_PER_CORE = 2.5` + GUI-hog on `mac`; headless limits on `bigmac`), and subsequent dispatch avoiding `mac`. Flip back to `bigmac`.
  4. Canary 4 (fault injection): Simulate stale/skewed beacon, filled slots, unreachable `target_server_id` during `recover --settle` (proves fail-closed), cross-OS all-skipped pytest (proves rerun), and archived remote ex-lead send (proves `ls-02` refusal).
  5. Flip `fleet.enabled = true` default-on across all repos, update `skills/fan-out/SKILL.md`, and send a one-line notice to active project leads.
- **Phase 2 — Full-mesh `vps-hub → Mac` NATS RPC & new project lead placement:**
  - Scoped 5-verb Core NATS RPC (`ade.fleet.v1.exec.<host>`: `admit`, `remote-worktree`, `worker-run`, `bgrun-exec`, `archive-window`) so `vps-hub` leads can offload macOS builds/workers to the non-interactive Mac with zero VPS→Mac SSH keys.
  - Interactive-aware placement for new project leads in `bin/ade-lead-of ensure` and `bin/ade-self-session`.

---

## XI. Frontier Review Resolution Log (2026-12-06)

Reviewed by `be0ca17 (be0ca176-502d-4517-9a29-b868c3ddefe0)` (`antigravity/gemini-4-carbon`, `high`); full report at `~/.local/state/agent-reports/9ff38bd2-d6cd-4fac-b362-59a42d5b4f50/fleet-design-review-report.md`.

| ID | Severity | Finding Summary | Resolution in This Revision |
| --- | --- | --- | --- |
| `CRITICAL-1` | CRITICAL | `ade.v1.fleet.*` collided with immutable `ADE_COORD_V1` (`ade.v1.>`), risking 77-day stream brick, RPC `PubAck` hijack, and `sudo-secretspec` spawn storm. | Moved all fleet subjects to disjoint `ade.fleet.v1.*` (`ADE_FLEET_HEALTH_V1`, `ADE_FLEET_STATE_V1`, Core NATS exec); 20 s beacons publish solely via `coord.sock` (§IV.A, §IV.E). |
| `CRITICAL-2` | CRITICAL | Remote `frontier` dispatch broke PR #1350 (`ade-worker-run` local ledger refusal, false `--settle` double-spend, blind local census, Day-1 `vps-hub`/`bigmac` races). | Pulled shared NATS CAS frontier ledger into Phase 1B (`ade.fleet.v1.frontier.ledger`), added `origin_server_id`/`target_server_id` + `--remote-frontier-claim-token`, fail-closed `recover --settle` across `target_server_id`, and `+5 s` clock margin (§VIII). |
| `CRITICAL-3` | CRITICAL | `paseo --host <url> send` bypassed `ade-paseo-guard` (`ls-02` zombie-lead resurrection), woke leads before `localReportPath` materialized, broke `--lead-ack`, and used fragile raw `wss://`. | Switched to paired `{serverId, agentId}`, extended `ade-paseo-guard`/`ade_send_guard.py` to check remote `Archived`, added eager `ade-remote-sync` report materialization, and made `--lead-ack` `.remote.json`-aware (§V.B.5). |
| `HIGH-1` | HIGH | `bg-fleet-offload` secret filter missed `*.key`/credentials patterns, unchecked `git diff --binary HEAD`, and tracked/staged `120000` symlinks. | Screened union of staged, unstaged, `git ls-files --stage` (`120000`), and untracked against expanded deny list + lexical/`realpath` containment + `10 MiB`/`32 MiB` caps (§VI.C.2). |
| `HIGH-2` | HIGH | Prepending `Footer values:` on lead host caused double-report refusal / skipped `STATUS: working` & `NO-REPORT` receipt; local-only sibling brief paths broke remotely. | Target-side `ade-worker-run` owns footer/stub/receipt generation; brief path scanner auto-pins local-only sibling/tmp/state paths to `--host local` (§V.B.1, §V.B.4). |
| `HIGH-3` | HIGH | Hardcoded `ADMIT_BOOST_PER_CORE = 5.0` overrode interactive `2.5`/core after 10 min calm; Linux cgroup v2 `memory.current` counted reclaimable file cache; frozen apps stayed `SIGSTOP`ped. | Added `LW_BOOST_PER_CORE = 2.5` to interactive profile, refactored import-time globals, subtracted `inactive_file` + PSI on Linux cgroup v2, and run `gui-hog thaw --all` on switch (§IV.C, §IV.D). |
| `HIGH-4` | HIGH | `bgrun` missed `ci_release` exclusion, risked burning Touch ID one-shot tokens / local tickets, and hit `sshd`'s bare `/usr/bin:/bin` `PATH`. | Forced `BG_LOCAL_ONLY=1` on `ci_release`, `bg_ticket_honour`, and `bg_approval_consume`; added per-host deterministic `exec_path` in `fleet.toml` / `ade-fleet-exec` (§III.1, §VI.A, §VI.C.5). |
| `HIGH-5` | HIGH | Stdin-JSON + stdin-EOF kill contradicted at `t=0`, half-open TCP leaked builds on laptop sleep, and shadow `flock` behavior contradicted between §VI.C lines. | Dedicated NDJSON pipe with 15 s heartbeats + 45 s timeout + `ServerAliveInterval=10` + PGID kill; standardized on non-blocking `flock(LOCK_EX \| LOCK_NB)` (§VI.C.1, §VI.C.5). |
| `HIGH-6` | HIGH | Sharing `.venv/`/`node_modules/`/`target/` across worktrees by lockfile hash caused `.pth` cross-worktree test poisoning and Cargo lock contention. | Kept `.venv`/`node_modules`/`target` per-shadow-worktree, sharing only global immutable caches (`UV_CACHE_DIR`, `CARGO_HOME`, pnpm store, `~/.gradle/caches`) (§VI.C.4). |
| `MEDIUM-1` | MEDIUM | Direct `config/ade.toml` edits break `ade-config export-unified --check` and `merge_maps()` lacks keyed AoT merge. | Added dedicated `config/fleet.toml` + `bin/ade_fleet_config.py` overlay loader with unique `name`/`server_id` and `O_NOFOLLOW`/uid checks (§III.1). |
| `MEDIUM-2` | MEDIUM | Caller-local `resolve_family()` blocked `mac` from planning `antigravity-*` or MCP-profile slices onto `vps-hub`/`bigmac`. | Embedded 300 s cached `provider_catalogs` summary in beacons so `route_agent.py` resolves against the candidate target host (§IV.E, §V.A). |
| `MEDIUM-3` | MEDIUM | Hardcoding `origin` broke forks whose `origin` is upstream. | Resolved `origin` + `pushRemote`/`pushDefault`/`bgoffload.remote` in base-ref check and `ade-remote-worktree` (§V.B.1, §V.B.3). |
| `MEDIUM-4` | MEDIUM | Headless Macs idle-sleep mid-job or drain on battery. | Exported `on_ac_power`/`battery_pct` gate in Mac beacons and wrapped active headless builds/turns in `caffeinate -i -w <pid>` (§IV.E, §VI.C.5). |
| `LOW-1` | LOW | `ade-fleet gc --days 7` could prune unpushed/active remote worker worktrees. | Scoped 7-day TTL strictly to build shadows; remote worker worktrees enforce the full `ade-tidy` safety gate (§IV.C). |
| `LOW-2` | LOW | NTP clock skew could bypass staleness or drop live hosts. | Bounded beacon validity to `-10 s <= age <= 90 s` and ordered interactive state by `(hlc_ms, nats_seq, writer_host)` (§IV.B, §IV.E). |
| Cuts / Misc | — | Phase-1 cuts & missing details (raw Paseo worktree shim, remote `review-launch`, SSH inside `plan`, `BG_GRADLE_SLOTS=1`, `watcher.json` cross-host routing, `max_host_rank_tradeoff=2`, `build_os="same"` default). | All incorporated in §III, §IV.D, §V.A, §V.B.4, §VI.B, §VIII, and §X. |
