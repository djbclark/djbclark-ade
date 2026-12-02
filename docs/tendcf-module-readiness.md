# djbclark-ade as a host-native tendcf/fiefd module: readiness and impact (Issue #1177)

Research slice, read-only. Written 2026-12-01 against `djbclark/djbclark-ade` master `5a7262b9e80a3f0bfde4aeece2855ec741f7c9b4`,
`frdminc/fiefd` main `7c6f7bf` (docs 01–06, Wave 0 rulings), and `frdminc/tendcf` local main `2850dad` (goal-file schema `const 9`).
It is meant to land in `docs/`, e.g. as `docs/tendcf-module-readiness.md`. Nothing here repeats or reopens a fiefd ruling.
Where the evidence on disk disagrees with a fiefd doc, section 4 says so and gives the evidence.

Prior art / docs checked: fiefd `docs/04`, `05`, `06` (local checkout, matches origin); Issue #1177 body and comments
(`gh issue view`); tendcf `schema/goal-file.schema.json` (v9, no file/symlink kind); Home Manager `modules/files.nix`
(firecrawl scrape: `checkLinkTargets`, `homeFilePattern`, `legacyCleanup`, `HOME_MANAGER_BACKUP_EXT`/`_COMMAND`/`_OVERWRITE`,
`force`); chezmoi `reference/target-types` and `reference/commands/verify` (firecrawl scrape: `modify_` stdin contract,
`exact_`, `run_onchange_`, verify exit 0/1); systemd 262 `systemd-sysext(8)` (firecrawl scrape: `/usr`+`/opt` only, confext
`/etc` only, read-only by default, no per-user scope). Firecrawl's LLM `query` extraction failed on 2 of 4 scrapes ("sipb: HTTP 400;
gemini-free: HTTP 429") and fell back to page markdown. The markdown was enough, so nothing went unfetched.

---

## 1. Summary and alignment with the settled fiefd rulings

**What is settled (taken as given):** fiefd Rulings 1–10 (2026-12-01). The ones that matter here are these.
Ring 1 imports djbclark-ade **last** in Wave 2 as `projects/djbclark-ade/`, after the ADE project-key and merge-gate changes
(docs/05 §2). MIT/SIPB-specific material moves to `forgejo.mit.edu/djbclark/sipb-agent-skills` before that (Ruling 7).
The first host-native deliverable is the **Wave 4 Minimal State-1 capsule**. It is the djbclark-ade user-scope
symlink/hook links only, darwin-only, dry-run first on a macOS canary VM. It uses tendcf **Schema v11+** `file`/`symlink`
domains with compile-time digest-bound bytes, validator-held privilege, unprivileged `cf-agent` under `~/.cfagent`,
`managed-links.tsv` and a read-only `doctor` (docs/04 §5). Touch-ID-consented daily-driver apply comes only after the canary
passes (Ruling 3). The following are all State 2 or later: `ade_sched.py` backends, owned-key JSON merges, Linux/Termux, `adopt`
and Landlock.

**Main findings from djbclark-ade's side:**

1. **djbclark-ade already has most State-1 parts, as imperative glue.**
   - `config/ade.toml` already holds a declarative install catalog: 54 `[[install.component]]`, 17 `[[install.jobs]]`,
     15 `[[install.retired_jobs]]` (a tombstone analogue: doctor checks they are absent) and 6 `[[install.login]]`.
   - `bin/skill-everywhere` already writes a per-entry ownership ledger named **`managed-links.tsv`**
     (`$XDG_STATE_HOME|~/.local/state/skill-everywhere/managed-links.tsv`, rows `set|del <kind> <dest> <target>`, flock-merged by
     `bin/ade_ops_paths.py merge-ledger`). This is the file name docs/04 §5 asks for. Today it records **only
     site/private skill links and Grok Bot copies**. ADE's own links are deliberately left out (`skill-everywhere` lines 161–165),
     and the live file is empty (0 rows).
   - `bin/ade-update` step 3e already installs **copies, not symlinks** (`LIBEXEC_COPIES`: `mcp-lazy` → `~/.local/libexec/ade/`).
     Step 3a does the same for the graft helper, from a committed blob with validation, backup and atomic replace. The reason is
     "so another branch or dirty tree never breaks live sessions". That is the same problem docs/04's Enforcing Mode solves in
     general, already worked out for two files.
   - `bin/ade_ops_paths.py` already implements the tendcf #98 Stage-0 dual-read (`~/tendcf-ops/tendcf-{private,public}-<slug>`
     with a legacy `~/ops` fallback, plus a fail-closed selector).
2. **By fiefd's own definition, every ADE link today is Developer Link Mode (`not-yet-migrated`).** Every link points into the
   live git checkout `~/src/djbclark-ade`, and `git pull` (ade-update) changes their bytes without a goal diff. So the State-1 capsule
   must point links at a digest-verified generation tree, not at the checkout. That change is the main architectural impact on
   djbclark-ade: the module has to work from a **read-only, non-git copy** of itself (section 3.3, contract R3/R6).
3. **Almost every ADE surface lands on docs/04 §4.1's validator-held privileged list.** That list covers `~/.claude/settings.json`,
   `~/.claude/hooks/`, `~/.local/bin/` and `~/Library/LaunchAgents/`. The **skill directories are missing from it**, although a skill
   is executable instruction text. Section 5 proposes adding them.
4. **Correction to fiefd docs/05 §1.2 and Ruling 7's premise.** `sipb-llm-bench` and `barnowl` are **not** in
   `djbclark-ade/skills/`. They live in `~/src/sipb-llms/skills/` and `~/ops/site-public-djbclark/skills/` and are linked by
   `skill-everywhere`. djbclark-ade's real MIT/SIPB surface is different (section 4). The ruling's intent still applies as written.
5. **Hardcoded paths are mostly a docs problem.** Of 699 `~/src/djbclark-ade` references in tracked files, 49 are in code. Of those,
   many are advice strings that hooks print to agents. Only a handful are resolution defaults. A small root resolver
   (section 3.3) unblocks Ring 1 without a sweeping rewrite.

---

## 2. Inventory of host-installed surfaces

Live counts are a snapshot of this Mac, 2026-12-01 (symlinks resolved with `realpath`). "Ledgered" means an ownership record
exists today.

| # | Surface | Installer today | Live footprint | Fit for State-1 capsule | Why |
|---|---|---|---|---|---|
| S1 | Public skill links (`skills/<name>/`) into `~/.claude/skills`, `~/.agents/skills` (Codex+Pi), `~/.gemini/skills`, `~/.local/share/skill-everywhere/skills`, Hermes | `bin/skill-everywhere` (via `ade-update` step 2) | 48 / 49 / 38 / 56 links into ADE; these directories also hold 38 / 101 / 1 / 0 foreign real dirs and 38 / 27 / 24 / 20 foreign links | **Yes (core of State 1)** | Pure symlinks, per entry. They share each directory with Paseo's skill sync, vendor skills and other repos, so claims must be **per entry, never per directory** (no chezmoi `exact_`). Not ledgered for ADE today. |
| S2 | Grok Bot skill **copies** | `skill-everywhere` copy target | rendered copies | **Later (Enforcing `file`)** | Already a copy with source-symlink safety checks; maps to `file` entries with digests. |
| S3 | `claude/{hooks,agents,commands}` → `~/.claude/<kind>/` | `ade-update` step 3 (checks and prints the fix; does not link) | 21 hook, 4 agent, 1 command links into ADE | **Yes, privileged** | `~/.claude/hooks/` is on the validator-held list, so it needs Touch-ID/root-baseline consent even in user scope. |
| S4 | Repo tools on PATH (`BIN_LINKS`, 16 names) → `~/.local/bin/<name>` | `ade-update` step 3d | 27 links into ADE (16 BIN_LINKS + others), 19 into `~/ops`, 124 foreign links, 48 real files | **Yes, privileged** | `~/.local/bin/` is validator-held. ade-update repairs only links matching `<root>/bin/<name>`, the same ownership-by-pattern idea as Home Manager's `homeFilePattern`. |
| S5 | Standalone copies `~/.local/libexec/ade/mcp-lazy`; graft helper `~/.claude/helpers/graft-hooks.cjs` | `ade-update` 3e / 3a | 1 + 1 files | **Yes (Enforcing `file`)** | Already committed-blob copies with validation and atomic replace. Good first `file` entries. |
| S6 | `~/.claude/settings.json` ADE-owned hooks, `permissions.deny`, `/sandbox` | `bin/ade-settings-apply` (owned-key merge from `agents/claude/settings.json.tmpl`, run by `ade-update`) | 114 `"command"` entries in template | **No: State 2 ("owned-keys JSON merge")** | The merge runs **on the device against the live file**, which is the device-side interpreter docs/04 §3.3 forbids for Enforcing Mode. It stays imperative and `not-yet-migrated`. |
| S7 | Codex / Hermes config templates (`agents/codex/modify_merge.py`, `agents/hermes/config.yaml.tmpl`) | `modify_` helpers (refuse live files until chezmoi wiring, queue 12) | not applied | **No: State 2** | Same reason as S6. The chezmoi `modify_` stdin→stdout contract is the closest prior art. |
| S8 | launchd / systemd jobs (`[[install.jobs]]`) | `bin/ade-sched` / `bin/ade_sched.py` (4,503 lines) renders **real plist files** | 17 catalogued: 12 `ade-sched` (8 mac+linux, 3 mac-only, 1 linux-only), 3 Paseo schedules, 2 observed dependency services. 88 `com.djbclark.*` LaunchAgents on disk, none symlinked into ADE (the rest are outside ADE's catalog; owners not traced here) | **No: State 2** (fiefd: freeze new OS backends) | `~/Library/LaunchAgents/` is validator-held, and tendcf v9 already models `unit.launchd.domain`. Hand over to tendcf service schemas in State 2. |
| S9 | Paseo plugins (`plugins/ade-{claim,coord,retired-guard,window-name,yolo}`, `herdr-sleeper`) | Manual `paseo plugin install <abs path>`; `ade-install` doctor only probes `paseo plugin ls --json` | Paseo-held registry | **Never by the capsule (observe only)** | Paseo owns the install record and its upgrade path (Ring 3 fork). The capsule may `requires`/`doctor` them. fiefd plans the move to `packages/fief-paseo-runtime/`. |
| S10 | PATH shims `libexec/agent-bin/{git,gh,paseo}` | **Not installed by ADE.** Docs say "nothing links the shim"; `ade-claim` plugin W4 would prepend `PATH` at `agent.open.before` (plugin observe-only, not installed) | none | **No (runtime injection)** | Not a file placement. It is a per-agent environment change inside Paseo, and must stay with the plugin. |
| S11 | Git ref hooks `libexec/git-hooks/{pre-push,reference-transaction}` | `ade-git-guard install [DIR]` writes chain-preserving stubs into each repo's `$(git rev-parse --git-common-dir)/hooks` | per repo | **No (outside `$HOME` namespace, per repo)** | Targets each repo's `.git`. Refuses when `core.hooksPath` is set. State 3 or never. |
| S12 | MCP servers | `config/mcp-registry.toml` + `bin/mcp-find`; docs/mcp-on-demand.md is "proposals only, no live config" | none applied | **No** | Client configs (`~/.claude.json`, Codex, Hermes) are owned and written by the apps. Treat as S6/S7 class later. |
| S13 | Component installs (`[[install.component]]`, 54: 17 hard, 22 offered, 10 optional, 1 suggested, 4 never) | `bin/ade-install` / `ade_user_install.py` (release binaries to `~/.local/bin`, vendor scripts) | various | **No: `not-yet-migrated` package domain** | docs/04 §3.5: packages are not digest-pinned (DC-11). `ade_user_install` already checks `.sha256` for sudo-secretspec Linux media. |
| S14 | Agent-TUI updater drop-ins `libexec/ade-updates.d/{10..60}` | `bin/ade-tool-updates` (scheduled) | n/a | **No (imperative updater)** | "No version pins" policy (`~/CLAUDE.md` item 5) is at odds with digest-bound goal files. Stays outside the capsule by design. |
| S15 | State dirs | each tool | at least 18 distinct namespaces under `~/.local/state/` referenced in code; main ones `djbclark-ade` (54 refs), `ade` (47), `load-watch` (15), `ade-coord` (10), `agent-reports` (7) | **Never (mutable app state)** | docs/04 §6 / sysext lesson: keep verified generation bytes apart from mutable state. Two overlapping roots (`state/djbclark-ade` and `state/ade`) should be unified before a capsule declares ownership of either (section 6, P5). |
| S16 | Secrets (`secrets/secretspec.toml`, `[keys.*]` names) | `sudo-secretspec` (external broker) | names only | **`requires` token only** | Per docs/04 §3.1, never a capsule lifecycle. Capsule secret-name declarations are validator-held. |

**State-1 capsule content recommended for djbclark-ade:** S1 + S3 + S4 + S5. That is about 200 entries
(48+49+38+56 skill links, 26 `~/.claude` links, 16 BIN_LINKS, 2 copies). All of them are already enumerable without running a
device-side interpreter. Everything else is `not-yet-migrated` or owned by another tool.

---

## 3. Hardcoded path and coupling audit

Method: regex over `git ls-files` at `5a7262b9`, excluding `graft/`, `CHANGELOG.md` and `changelog.d/`. "Code" means
`bin/ lib/ libexec/ tools/ scripts/ plugins/ pi-extensions/ opencode-plugins/ companion/ macos/ omp/ claude/hooks/`.
Code counts include advice strings that hooks and tools print to agents, not only
path resolution.

### 3.1 Counts

| Pattern | Occurrences / files (all) | Code | Tests | Skills | Docs | Code hotspots |
|---|---|---|---|---|---|---|
| `~/src/djbclark-ade` (also `$HOME/…`, `/Users/djbclark/…`) | **699 / 178** | 49 / 20 | 56 / 16 | 91 / 20 | 495 / 117 | `bin/skill-everywhere` 6, `bin/context-budget-check` 5, `bin/load-watch` 5, `claude/hooks/context_size_nudge.py` 5, `bin/ade-update` 4 (`DEFAULT_REPO`), `adversary_marker_gate.py`, `ade-supervisor-scan` |
| `~/ops/site-*`, `site-{private,public}-djbclark` | **504 / 151** | 46 / 17 | 88 / 16 | 27 / 10 | 323 / 105 | `skill-everywhere` 10, `ade_ops_paths.py` 7 (legitimate: the resolver), `load-watch` 7, `ade_approval_window.py` 3, `claude/hooks/bg_test_gate.py` 3, `ade-tool-updates`, `bm-lint`, `instruction-lint` |
| `/Users/djbclark` literal | **443 / 76** | 8 / 2 (both plugin READMEs) | 53 / 14 | 3 / 3 | 366 / 54 | `plugins/ade-yolo/README.md` 7, `plugins/ade-claim/README.md` 1; 9 occurrences in 2 config files |
| `tendcf-ops` (Stage-0 dual-read) | 121 / 20 | 8 files | 9 files | – | 2 files | `ade_ops_paths.py`, `skill-everywhere`, `opencode-plugins/bg-cargo-gate.js`, `ops-post-checkout-guard` |
| Sibling repos `~/src/{handqa,sudo-secretspec,chrome-use,aiuse,tendcf,paseo}` | 104 / 48 | 2 files | 5 | 2 | 38 | `skill-everywhere` (overridable `SKILL_EVERYWHERE_{HANDQA,SECRETSPEC,CHROME}`), `route_agent.py` |
| `launchctl` | 300 / 69 | 7 files | 13 | 3 | 46 | `ade_sched.py` 55, `load-watch` 17, `ade_self_session.py` 5, `ade_approval_window.py` 4 |
| `~/Library/{LaunchAgents,Application Support,Logs,…}` | 152 / 41 | 6 files | 3 | 2 | 30 | `ade_self_session.py`, `ade_sched.py`, `ade_approval_window.py`, `bm-lint`, `deadline` |
| `/opt/homebrew` | 124 / 82 | **21 files** | 15 | 1 | 25 | `firecrawl_mit_bridge.py` 4, `firecrawl_oa_fallback.py` 3, `ade_approval_window.py`, `bash_habits_gate.py`, `ade-git-guard`; **18 config files** |
| GNU `g*` tools (`gsed`, `grealpath`, `gtimeout`, …) | 137 / 45 | 11 files | 10 | – | 23 | `skill-everywhere` 20, `bash_habits_gate.py` 14, `opencode-plugin-guard` 6, `scripts/github-ci-run` 4 |
| `osascript` / `pbcopy` | 23 / 11; 10 / 8 | 3 + 1 files | – | – | – | `ade_approval_window.py`, `secret_read_gate.py`, `archived_send_gate.py` |
| Explicit darwin checks | 15 / 13 | 7 files | 5 | 1 | – | `gui_hog.py`, `ade-bootstrap`, `ade-update`, `ade_claims.py`, `paseo_identity.py`, `ram-census` |
| `com.djbclark.*` labels | 823 / 114 | 12 files | 21 | 4 | 56 | `ade_self_session.py` 7, `ade_sched.py` 4, `load-watch` 4; 19 config files |
| `git rev-parse --show-toplevel` | – | **15 files** | – | – | – | These break once the module root ≠ git toplevel (after `projects/djbclark-ade/`) |

**Already relocatable:** 167 of 307 code files find their own location (`Path(__file__)`, `BASH_SOURCE`, `import.meta.url`).
Existing root overrides are scattered and do not agree with each other:
- `SKILL_EVERYWHERE_ADE` (13 refs; `ade-update.canonical_repo()` honours it)
- `ADE_ROOT` (6 refs, only `ade-tool-updates` and `ade_fork_guard.py`)
- `DEFAULT_REPO = "~/src/djbclark-ade"` (`bin/ade-update:125`)
- `OPS_ROOT`, `TENDCF_OPS_ROOT`, `TENDCF_SITE` (in `ade_ops_paths.py`)

17 files already set `dont_write_bytecode`/`PYTHONDONTWRITEBYTECODE`. `__pycache__` is gitignored, but it still lands in the tree:
`claude/hooks/__pycache__` and `agents/**/*.cpython-314.pyc` exist on disk.

### 3.2 Categories

- **C1 Resolution defaults (fix in code, small):** `ade-update DEFAULT_REPO`/`canonical_repo()`, `skill-everywhere` root
  discovery, `load-watch`, `context-budget-check`, the 17 code files with direct `~/ops/site-*` references (all should go through
  `ade_ops_paths`).
- **C2 Advice strings to agents (render from the resolver):** for example `context_size_nudge.py` printing
  `~/src/djbclark-ade/bin/ade-self-session …`. On a relocated install these are wrong advice, not crashes.
- **C3 Platform assumptions:** `launchctl`/`~/Library`/`osascript`/`/opt/homebrew`/GNU `g*`. These are fine for State 1
  (darwin-only by ruling). They need declared `platforms` before Linux (State 2). `[[install.jobs]].platforms` already does this
  for jobs.
- **C4 Docs/tests/skills (bulk, low risk):** 495 + 56 + 91 checkout references. These are operator-specific prose. The fiefd
  `lint.yml` home-path gate will **fail on all of them at Ring 1 import**. Plan for a `filter-repo` blob callback that rewrites
  them, or a scoped lint exemption for `projects/djbclark-ade/docs/history/**` and `docs/handoffs/**`, not a hand edit.
- **C5 Self-is-a-git-checkout:** `ade-update` (pulls itself), the 15 `--show-toplevel` users, graft (`graft/` inside the tree), and
  repo-root write paths (`tmp/`, the untracked `error.log`, `__pycache__`). These conflict with an immutable generation tree.

### 3.3 Minimal relocatability and root-resolution contract (before Ring 1)

Each item below is small. Together they let the same code run from `~/src/djbclark-ade` (today), from
`<fiefd>/projects/djbclark-ade` (Ring 1) and from a read-only generation tree (Wave 4).

- **R1 One resolver.** Add `ade_root()` / `ade_dev_checkout()` to the existing stdlib module `bin/ade_ops_paths.py`, not a new
  module, plus a shell entry `python3 bin/ade_ops_paths.py ade-root`. Precedence: explicit `--root` > `ADE_ROOT` > self-location
  (nearest ancestor holding `bin/ade-update` and `skills/`, the anchor `ade-update.ade_link_root()` already uses) > legacy
  `~/src/djbclark-ade`. `SKILL_EVERYWHERE_ADE` becomes a deprecated alias that is read only for compatibility. **No new marker or
  manifest file**: fiefd docs/04 §3 rejects a fourth authoring parser, and the anchor files are enough.
- **R2 Two roots, not one.** `ADE_ROOT` is where the module's bytes are (may be read-only, may not be git). `ADE_DEV_CHECKOUT` is the
  git working copy that `ade-update` pulls and links from in Developer Link Mode. Today both are the same directory. After Wave 4
  they differ.
- **R3 Module root ≠ git toplevel.** Replace `git rev-parse --show-toplevel` (15 files) with the resolver where the intent is "ADE's
  root". Keep it only where the intent really is "the repo the user is working in" (for example `git-commit-own`, `ade-git-guard`).
- **R4 Site paths only via `ade_ops_paths`.** Move the 17 code files with direct `~/ops/site-*` references onto it. This also finishes
  the tendcf #98 Stage-0 migration.
- **R5 Advice strings render from R1.** A helper `ade_path("bin/ade-self-session")` replaces literal `~/src/djbclark-ade/...` in hook
  output.
- **R6 Read-only tolerance.** No tool writes into `ADE_ROOT`. Hooks set `sys.dont_write_bytecode = True` (17 files already do; extend
  to all `claude/hooks/*.py` and anything a hook imports). Scratch goes to `$XDG_STATE_HOME`. A test runs one hook pass from a
  `chmod -R a-w` copy of the tree. Otherwise every activation makes stray files, which the digest re-verify step (docs/04 §4,
  Stage 4) would flag as extra entries.
- **R7 Platform declaration.** Every surface row (section 2) states `platforms`. The State-1 generator refuses non-darwin rather than
  emitting partial maps (docs/04 §5 already says "explicitly refuse").

---

## 4. MIT/SIPB split readiness (pre-Wave 2 gate, Ruling 7)

**Correction to fiefd docs/05 §1.2 and the Ruling 7 wording.** Neither named skill is in this repo:

| Named in fiefd | Actual home (live `~/.claude/skills` link target, 2026-12-01) | Action needed in djbclark-ade |
|---|---|---|
| `sipb-llm-bench` | `~/src/sipb-llms/skills/sipb-llm-bench` | none (only `skill-everywhere` root discovery) |
| `barnowl` | `~/ops/site-public-djbclark/skills/barnowl` | none here. The move is a site-repo change (order 11: operator yes) |
| `forgejo`, `hyades-docker` | `~/src/sipb-agent-skills/skills/…` | none (already on MIT Forgejo) |
| `forgejo-ci` | `~/src/loopback-port-shim/skills/forgejo-ci` | none |

`skills/` in djbclark-ade (41 entries) has **no MIT/SIPB-specific skill**. The MIT/SIPB material actually in this repo is below.
Each item is tagged **Move** (to `sipb-agent-skills` or a sibling MIT repo), **Site** (private site parameter, out of the public
module) or **Keep** (a generic mechanism that only names MIT as one configured backend).

| Item | Files | Tag | Note |
|---|---|---|---|
| MITnet paper-access bridge | `bin/firecrawl_mit_bridge.py` (+ `tests/test_firecrawl_*`), `bin/firecrawl_wiley_tdm.py`, `bin/firecrawl_oa_fallback.py` (MIT branch), `~/.local/state/firecrawl-mit-bridge` | **Move** backend / **Keep** router | `bin/firecrawl-router` (25 hits) is generic routing. The MIT bridge is feature-flagged, default OFF, uses `MIT_SIPB_*` env, and is MIT-affiliation-specific. Make it a pluggable backend loaded from an MIT repo path. |
| SIPB LLM pool | `bin/route_agent.py` (`"sipb"` in the subscription-pool frozenset), `config/pi-pool-acceptance.toml [pools.sipb]`, `pi-extensions/service-context/index.mjs` (SIPB context fitting), `agents/hermes/config.yaml.tmpl` (`sipb-llms` provider via `land.charm.sipb-llms-proxy`), `agents/opencode/opencode.json.tmpl` (retired TUI), `companion/operator.toml.example [sipb]` | **Site** | Routing pools are site parameters. The pool names and host placeholders belong in the private site overlay, and the module keeps a generic "extra OpenAI-compatible pool" shape. The Pi extension's context-fitting is generic once the provider id is configurable. |
| Forgejo publish path | `bin/git-commit-own` (`forgejo.mit.edu` → `git-forgejo`), `config/pr-policy.toml host = "forgejo.mit.edu"`, `bin/load-watch` advice ("Forgejo/Hyades for MIT/SIPB work") | **Site** | Mechanism is generic (a host → publisher map). The MIT hostname is a site value. |
| Mirrors / secret-scan config | `config/gitleaks-mirrors.json` (`djbcsipb/*` repos) | **Site** | Org names are operator inventory. |
| Hardening evidence | `config/hardening.toml` (`barnowl-test-evidence`) | **Move** with barnowl | Tie it to wherever barnowl lands. |
| MCP registry note | `config/mcp-registry.toml` (Hyades Firecrawl loopback) | **Site** | Endpoint is site infra. |
| Skill text pointers | `skills/ci-resources/SKILL.md`, `skills/research/SKILL.md` + `scripts/research_check.py`, `skills/loose/SKILL.md` | **Keep** | They point to MIT-hosted options among others. Re-check wording at import. |
| History docs | `docs/handoffs/HANDOFF_*{barnowl,forgejo-mit,hyades}*` (6 files), `docs/history/barnowl-sandbox-reviews.md`, ~77 docs files mentioning SIPB/Hyades/Forgejo | **Move or exempt** | Decide whether history ships in Ring 1 at all (see C4). Moving MIT handoffs to `sipb-agent-skills/docs/history/` is the clean option. |
| Instruction text | `AGENTS.md` (order 11 names `sipb-agent-skills`), `agents/README.md` | **Keep** | Policy text, not MIT functionality. |

**Readiness verdict:** the skill move named in Ruling 7 is a no-op for this repo. The real pre-Wave-2 work here is the
**Site** extraction (SIPB pool and Forgejo host into the private overlay) plus the MITnet bridge backend move. Both are
order-11-gated where they touch other repos.

---

## 5. Prior-art lessons beyond fiefd docs/04

Only lessons docs/04 does not already state.

1. **Home Manager: ownership is proven per link by target pattern, and cleanup is old∖new.** `checkLinkTargets` refuses to clobber
   an unmanaged file unless `force = true` or a backup is set (`HOME_MANAGER_BACKUP_EXT` / `_COMMAND` / `_OVERWRITE`). A path counts
   as managed only if its link resolves into `*-home-manager-files/*` (`homeFilePattern`). `legacyCleanup` removes only paths that
   are in the old generation **and** absent from the new one **and** still point into a managed generation, then runs
   `rmdir -p --ignore-fail-on-non-empty`.
   *Lesson for the capsule:* `managed-links.tsv` should be cross-checked against the live link target before any delete. A
   ledger row alone is not proof: the operator may have repointed the link since. ADE's `ade_link_root()` already applies this
   rule for BIN_LINKS. Also, `force`/backup must be an explicit, validator-visible per-entry field, never a global flag.
2. **chezmoi: `modify_` is the right shape for app-co-written files, and it is a device-side interpreter.** A `modify_` script gets
   the current target on stdin and must write the new file to stdout. This is exactly what `agents/*/modify_merge.py` and
   `ade-settings-apply` do. It confirms docs/04's placement of owned-key merges in State 2: a merge result depends on live bytes the
   compiler cannot see, so the goal file can bind only to (a) the merge program's digest and (b) the owned-key subset's post-merge
   projection. That should be stated as the State-2 design constraint. chezmoi's `exact_` (delete everything unlisted in a directory)
   is the **wrong** model for `~/.claude/skills` and `~/.agents/skills`, which have up to 101 foreign entries plus Paseo's own skill
   sync writing there. `verify` (exit 0/1, no diff) is a fine model for the read-only `doctor` exit contract.
3. **A "link-writer" claim, like tendcf's `unit-writer`.** Paseo's daemon writes `paseo*` skills into the same directories (memory:
   "Paseo skill sync writes through symlinks", 2026-10-23), and so do vendor installers. tendcf v8/v9 already has `unit-writer` claims
   for launchd labels. The user-scope `symlink` domain needs a matching **name-prefix writer claim** (for example
   `~/.claude/skills/paseo*` → writer `paseo`), so the compiler reports a planned collision with another tool and does not flag
   Paseo's writes as extra entries.
4. **systemd-sysext/confext do not help in user scope.** sysext merges only `/usr` and `/opt`, confext only `/etc`. Both are
   read-only by default, have no per-user mode, and do no dependency resolution ("should not be misunderstood as a generic software
   packaging framework"). For a future Linux State 2 they fit tendcf **system** scope (for example shipping `cf-agent` or ADE's
   `bin/` as a signed, verity-protected sysext). User-scope ADE surfaces stay with unprivileged `cf-agent`. One useful idea to
   borrow: the `extension-release.d` ID/VERSION match is a ready-made model for a capsule's `requires` host-compatibility check.
5. **Skill directories should join the validator-held privileged list.** docs/04 §4.1 lists settings, hooks, `~/.local/bin` and
   LaunchAgents, but not `~/.claude/skills`, `~/.agents/skills`, `~/.gemini/skills`, `~/.claude/agents`, `~/.claude/commands`,
   `~/.paseo/config.json` or `~/.paseo` plugin state. A skill or agent definition is instruction text that every session loads
   and follows (here, often under yolo permissions). Changing it is equivalent to changing a hook. Proposed as a tendcf §9.8
   input, not decided here.

---

## 6. Phased djbclark-ade change plan

### 6.1 Prep PRs that can land now (no tendcf/fiefd dependency, all inside this repo, reversible)

| # | PR | Size | Value for Wave 2/4 |
|---|---|---|---|
| P1 | **Root resolver (R1/R2):** `ade_root()`, `ade_dev_checkout()`, `ade_path()` in `bin/ade_ops_paths.py` + `ade-root` CLI; `ade-update.canonical_repo()` and `skill-everywhere` call it; `SKILL_EVERYWHERE_ADE`/`ADE_ROOT` aliases kept; tests for precedence and the anchor | S | Prerequisite for everything below. |
| P2 | **Code-path sweep (R3/R4/R5):** migrate the 17 `~/ops/site-*` code files onto `ade_ops_paths`; replace intent-"ADE root" `--show-toplevel` uses; render hook advice strings from `ade_path()` | M | Removes C1/C2 and finishes tendcf #98 Stage-0 in code. |
| P3 | **Read-only tolerance (R6):** `dont_write_bytecode` in all hooks and their imports; a test that runs a hook pass and `ade-update --check` from a `chmod -R a-w` copy; `tmp/`/`error.log` writers moved to `$XDG_STATE_HOME` | S | Makes generation trees viable. |
| P4 | **Read-only surface manifest:** `ade-update --manifest --json` (or `skill-everywhere --plan --json`) prints the deterministic S1/S3/S4/S5 entry set (`kind, dest, source-relpath, platforms, privileged`) with sha256 of each source file. Changes nothing | S–M | This is the exact input a tendcf v11 compile step needs, so the State-1 dry-run can diff it against the live host before any validator code exists. Run `tool-find "surface manifest"` first (docs/tool-discovery.md). |
| P5 | **Ledger ADE's own links (dry-run first):** extend `managed-links.tsv` rows to ADE-owned S1/S3/S4 links, adding an owner column, recorded only when the live target resolves into `ADE_ROOT` (the Home Manager rule) | M | Gives Wave 4 a ready ownership set. Also unify the state roots `state/djbclark-ade` vs `state/ade` (pick one, read both for one release). |
| P6 | **Exclude fiefd/tendcf consent from `bin/ade-approval-window`** (docs/04 §4.1, docs/05 §1.2): `ade_approval_window.py` and `approval_window_permit.py` have **no** fiefd/tendcf match today; add a fail-closed deny for those consent cards plus a test | S | Closes the self-approval hole before any consent card exists. |
| P7 | **Freeze `ade_sched.py` OS backends** (docs/05 §1.2): a docs + `docs/queue.md` note (queue #35 is Paseo-native schedules only) and a lint or CODEOWNERS-style comment | XS | Prevents more work on code that is planned for replacement. |
| P8 | **Platform declarations (R7):** add a `platforms` field to the P4 manifest rows; State-1 generator refuses non-darwin | XS | |
| P9 | **MIT/SIPB Site extraction (repo-local half):** make the SIPB pool, the Forgejo publish host and the MITnet bridge **configurable** (read from site overlay or env), keep current values as the overlay's content | M | Needed before Ring 1. The actual move of values into site repos and `sipb-agent-skills` waits for the operator's order-11 yes. |

Recommended order: P1 → P3 → P4 → P6, in parallel with P2, then P5. P7/P8 can be included in any of them.

### 6.2 Changes that need operator or other-repo approval (order 11), not tendcf code

- Move MITnet bridge backend and MIT history docs to `sipb-agent-skills`; move SIPB pool / Forgejo host values into the private site
  repo (P9's second half).
- **Fix fiefd docs/05 §1.2 and the Ruling 7 text** (wrong skill locations, section 4). Also file a tendcf issue for the v11
  user-scope `file`/`symlink` domain: `gh issue list -R frdminc/tendcf` shows none yet (closing search, 2026-12-01). `frdminc/fiefd`
  has no issues or PRs at all, so tracking for Waves 1–5 does not exist yet.
- Propose the validator-held list additions (section 5.5) and the link-writer claim (5.3) to tendcf §9.8 / the v11 design review.

### 6.3 Gated on Wave 2 (Ring 1 import)

- "one repo = one project" changes: `ade-merge-ready`, `ade_claims`, `ade-worker-run` box naming, `config/review-bots.toml`,
  `docs/queue.md` (already listed in fiefd docs/05; not repeated).
- A `filter-repo` blob callback, or a scoped lint exemption, for the C4 home-path prose (section 3.2). Otherwise fiefd `lint.yml`
  fails on 495+ docs references.
- `ADE_ROOT` = `<fiefd>/projects/djbclark-ade` while `ADE_DEV_CHECKOUT` = the fiefd worktree. P1/R3 make this a config change.

### 6.4 Gated on tendcf Schema v11+ and the Wave 4 canary

- Generate the S1/S3/S4/S5 entries (from P4) as a Nix or YAML capsule recipe under a tendcf frontend (D49). This is not ADE code:
  the recipe lives in the fiefd/tendcf tree and consumes P4's manifest.
- `ade-update` gains a **capsule mode**. It stops creating links when a validated generation owns them, and becomes `doctor`
  plus Developer Link Mode only, labelled `not-yet-migrated` in every briefing.
- Daily-driver apply (Ruling 3) only after the canary passes. `ade-approval-window` must already refuse those cards (P6).

### 6.5 State 2 and later (do not start)

S6/S7 owned-key merges (bind the merge-program digest plus the owned-subset projection, section 5.2), S8 launchd/systemd via tendcf
service schemas (retire `ade_sched.py` backends), S13 package domain (DC-11), Linux/Termux, `adopt`, Landlock.
