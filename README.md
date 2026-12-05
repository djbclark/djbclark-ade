# djbclark-ade — an agentic development environment

One operator, one Mac, many coding agents run as one environment: the skills every agent loads, the few tools
that start, steer and review them, and the docs that record what was verified. **Paseo is the only harness**
(2026-10-31). Providers kept (pool audit 2026-11-06, rulings 2026-11-07; Pi sole-TUI 2026-11-08/09): **claude, codex,
cursor, antigravity, pi, hermes**, each on its own paid pool, and **grok-bot** (Cursor-billed, through peer-link).
omp/OpenCode are retired as live TUIs (routing `retired = true`; packaging may remain until Wave 6 cleanup). Agents
read [AGENTS.md](AGENTS.md) (`CLAUDE.md` links to it) first; this page is the map.

## The loop

1. **Find**: `paseo ls -a -g --json` lists every live agent and where it works; `paseo agent inspect ID --json` says
   what one is doing. Continue a topic by messaging its agent, by `/baton` from its handoff, or start fresh.
2. **Start**: `paseo run --provider P/M --title T [--thinking E] [--mode M] "<prompt>"`, in its own worktree with
   `--new-workspace worktree`. Which provider, model and effort: `bin/route_agent.py plan`, [`model-routing`](skills/model-routing/SKILL.md).
3. **Answer**: `paseo permit ls` lists pending permission cards; the asks / questions-please plugins (installed at the final merge) are the
   operator's inbox. Agents message each other with `paseo send --json` (positional id + message / `--prompt`; ask for
   `ack <your id>` and prove the return path). The one-cycle relay shim and the `acp-dispatch` / `acp-run` shims were deleted 2026-11-14
   ([docs/slim/wave6-follow-up.md](docs/slim/wave6-follow-up.md)).
4. **Carry**: [`self-handoff`](skills/self-handoff/SKILL.md) (whole-session acknowledged self-handoff and Tier 2 document; [`handoff`](skills/handoff/SKILL.md) and [`hand`](skills/hand/SKILL.md) are deprecated aliases to `/paseo-handoff`), [`session-handoff`](skills/session-handoff/SKILL.md)
   (Tier 1 pointer), [`baton`](skills/baton/SKILL.md) (`/resume`); [`loose`](skills/loose/SKILL.md) and [`steps`](skills/steps/SKILL.md) walk what is open.
5. **Fan out**: [`fan-out`](skills/fan-out/SKILL.md): the Agent tool or a Workflow in process; `paseo run --no-wait` for a
   slice in its own worktree; `paseo wait` to collect. Rules: [docs/orchestration-practices.md](docs/orchestration-practices.md).

## Layout

| Path | What |
|---|---|
| `skills/` | the canonical copy of every hand-written skill (edit here, never through a TUI's path); [published roster](https://github.com/djbclark/djbclark-ade/blob/generated-roster/ROSTER.md) |
| `bin/` | the tools; [published roster](https://github.com/djbclark/djbclark-ade/blob/generated-roster/ROSTER.md). `libexec/git-hooks/` and `libexec/agent-bin/git` are the git guard's hooks and shim; `libexec/agent-bin/paseo` is the archived-send guard's `paseo` shim |
| `claude/` | Claude Code `agents/` (`adversary`, `backend`, `fable-deep`, `ux`), `hooks/`, `commands/` (only `resume.md`), linked from `~/.claude/` |
| `agents/<tui>/*.tmpl` | live Claude, Codex and Hermes config templates (opencode tmpl is residual packaging); secrets as `{{ secret "NAME" }}`; `bin/ade-template-check` is their gate ([agents/README.md](agents/README.md)) |
| `config/` | `ade.toml` (routing, model tiers, frontier allowance, install catalog, context budget), `secret-deny.toml`, `pr-policy.toml`, schemas |
| `opencode-plugins/`, `omp/` | OpenCode plugins; omp's commands — Pi is the sole 3rd-party TUI policy ([docs/tui-security-and-pi-migration.md](docs/tui-security-and-pi-migration.md)) |
| `docs/` | the [task reference](#task-reference) indexes the operating docs; `docs/history/` holds retired designs and records, `docs/slim/` the slim-down's plan and log |
| `changelog.d/`, `graft/` | one changelog fragment per PR (review rule 10); the generated context graph (`graft build`) |

## Install and update (this machine)

```sh
~/src/djbclark-ade/bin/skill-everywhere <name>          # link one skill into every TUI's skills dir
~/src/djbclark-ade/bin/skill-everywhere --all           # every public, private and site skill
~/src/djbclark-ade/bin/ade-update --check               # report only; exit 10 when behind
~/src/djbclark-ade/bin/ade-update                       # fast-forward, relink skills, link repo tools onto PATH, check links, print the changelog delta
```

Repo tools named bare in the instructions (`git-commit-own`, `load-watch`, `agent-id`: the `BIN_LINKS` table in
`bin/ade-update`) are linked as `~/.local/bin/<name>` -> the canonical checkout's `bin/<name>` by `ade-update`; it never
overwrites a regular file or a symlink that is not into a djbclark-ade checkout (it reports those, exit 10).

Targets: `~/.claude/skills` (cursor-agent reads it too), `~/.agents/skills` (Codex + Pi),
Hermes' external dir, a copy for Grok Bot; roots: this repo, `~/ops/site-private/skills`,
`~/ops/site-public-djbclark/skills`. Then `/reload-skills` in running Claude sessions. Paseo's `paseo*` skills come
from Paseo (`npx skills add getpaseo/paseo`). Details: [docs/skill-everywhere.md](docs/skill-everywhere.md).

Use [`/tell-all-local`](skills/tell-all-local/SKILL.md) to broadcast through owning
leads on this host or gracefully quiesce local agents. Use `ade-tell-all-local plan --quiet`
to preview routing. `ade-tell-all-local quiet` sends when each target is idle with
clear permissions, and `ade-tell-all-local status` reads the latest three-minute
progress or completion report. `ade-update` links the CLI onto PATH, and
`skill-everywhere tell-all-local` links the skill into the local TUIs.

## The review gate

Master takes changes **by PR only** (branch protection, admins included). The PR body carries the adversary's
verdict marker ([docs/code-review.md](docs/code-review.md) rule 1; AGENTS.md keeps a short pointer); the
`adversary-marker` Action (logic in `bin/adversary_marker.py`) reads it and posts the required
`adversary-marker` status beside the Tests checks. `bin/review-pr PR` is the local review (rule 11: Claude
inside `bin/review-launch`'s boundary, or its trusted YOLO mode for a PR the operator authored and pushed the head of, [docs/review-boundary.md](docs/review-boundary.md)) and prints the
marker. After a body edit `gh workflow run adversary-marker.yml -f pr=N`; wait with `gh pr checks N --watch --required
--interval 60` (the gate denies a watcher below 60 s); merge with `gh pr merge --squash --match-head-commit <reviewed sha>`.

## Where things went

herdr (bar the `herdr4paseo`/`paseo4herdr` bridges and its server runner), Orca and BB left this repo on 2026-10-31
(still installed on the Mac, untouched). The slim-down of 2026-11-06/07 ([`docs/slim/log.md`](docs/slim/log.md)
records every merge and every behaviour lost on purpose) removed what Paseo or Claude Code now does natively, or what
served a retired provider: session-finder's search and launch, helm, self-slash, autorename, bigteam (now `fan-out`),
the watch family, the quota guard and fleet governor (Paseo's session-guard and usage-auto-resume plugins, installed at the final merge), pr-wait
and the Codex local review (now the `adversary-marker` Action and `bin/review-pr`, review rule 11), SkillOpt-Sleep, the web ladder, and the agy, crush, pi,
zcode, kiro, goose, qwen, devin, copilot CLI, cline, muse and grok CLI integrations; fifteen site skills and five
tools moved to site-djbclark. Retired designs are in [`docs/history/`](docs/history/), the old README at tag
`pre-slim-2026-11-06`, each retired TUI's lessons in [docs/tui-lessons-learned.md](docs/tui-lessons-learned.md).
[docs/queue.md](docs/queue.md) holds what is carried.

## Task reference

Read the matching reference before working on its subject. Design studies describe proposals and their implementation status.

**Routing and quota** — [model routing](docs/model-routing.md), [frontier allowance](docs/gates.md), [Pi pool acceptance](docs/pi-defaults.md). Proposed routing changes — [adaptive model effort](docs/dynamic-model-effort.md), [dated quota and price changes](docs/dated-quota-overrides.md).

**Agent dispatch and recovery** — [orchestration practices](docs/orchestration-practices.md), [dispatch footer](docs/dispatch-footer.md), [bound long waits](docs/deadline.md), [detect stalled workers](docs/subagent-stalls.md), [measure context use](docs/context-hygiene.md), [session replacement and finish requests](docs/self-session.md), [launch a successor](skills/self-handoff/SKILL.md), [graph audit](.claude/workflows/graph-audit.js). Recovery and verification designs — [verify-until-pass](docs/ade-verifycmd.md), [checkpoint](docs/checkpoint.md).

**Workspace ownership and operations** — [git guard](docs/git-guard.md), [workspace layout](docs/workspace-layout.md), [workspace setup hooks and services](docs/paseo-workspace-setup.md), [inspect the Paseo GUI](skills/ade-paseo-gui/SKILL.md), [tidy finished workspaces](skills/tidy/SKILL.md), [broadcast and quiesce agents](skills/tell-all-local/SKILL.md), [schedule jobs](docs/scheduling.md), [Paseo host RAM plugins](docs/paseo-host-ram-plugins.md), [desktop load and freeze controls](docs/gui-hog-dialog.md). Worktree pilot proposal — [jj worktree pilot](docs/jj-vs-paseo-worktrees.md).

**Trust, permissions and review** — [peer trust](docs/peer-trust.md), [archived send guard](docs/archived-send-guard.md), [approval window](docs/approval-window.md), [GitHub write guard](docs/adversary-gh-shim.md), [threat model](docs/threat-model.md), [code review](docs/code-review.md), [review boundary](docs/review-boundary.md).

**Publishing and CI** — [upstream review gate](docs/upstream-review-gate.md), [secret-read exclusions](docs/secret-deny.md), [Claude denyRead trial](docs/claude-denyread-trial.md), [PR authorship policy](docs/pr-policy.md), [wait for PR checks and reviews](skills/gh-event-streams/SKILL.md). Signed message design — [signed agent messages](docs/signed-agent-message.md).

**Cross-host coordination** — [NATS enrollment and inboxes](docs/nats-coordination.md), [per-host coordination daemon](docs/nats-plugin-packaging-and-scale.md). Cloud integration design — [S9 cloud to Paseo](docs/s9-cloud-paseo.md).

**Tools, skills and integrations** — [maintain fork cherry-picks](docs/fork-picks.md), [update non-brew tools](docs/ade-tool-updates.md), [background Claude Code Mode worker](docs/claude-codemode-worker.md), [install skills across clients](docs/skill-everywhere.md), [skill inventory](docs/skills.md).

**Assets, QA and developer tools** — [generate images, game art and video](docs/rfab-api.md), [device QA layout](docs/qa-harness.md), [operate a real Android device](docs/handqa.md), [search before building tools](docs/tool-discovery.md), [audit repository security and maintenance](docs/repo-preflight.md), [run correctness lint](docs/lint-gate.md), [MCP roster](docs/mcp-servers.md), [handoff aliases](docs/hand-alias.md), [post-edit syntax checks](docs/post-edit-check.md), [OpenCode 2 plugin contract](docs/opencode-plugin-v2.md). Integration studies and offline prototypes — [normalize offline chat exports](docs/ingest-web-ai.md), [MCP discovery and footprint](docs/mcp-on-demand.md), [tendcf module readiness](docs/tendcf-module-readiness.md).

**Project history and dependencies** — [slim-down plan](docs/slim/PLAN.md), [decision log](docs/slim/log.md), [Wave 6 deletions](docs/slim/wave6-follow-up.md), [paseo only rearchitecture](docs/paseo-only-rearchitecture.md), [upstream issue drafts](docs/upstream-issues.md), [retired TUI lessons](docs/tui-lessons-learned.md), [external dependencies](vendor/README.md). Carried work and blockers — [queue](docs/queue.md).

## Roster

[Current skill and tool roster](https://github.com/djbclark/djbclark-ade/blob/generated-roster/ROSTER.md)
— generated automatically after every merge to master by the
[Roster workflow](https://github.com/djbclark/djbclark-ade/actions/workflows/roster.yml).
The generated page records its source commit and links to that snapshot. It lives on a separate
branch so inventory changes cannot conflict with open PRs. To inspect a local checkout, run
`bin/ade-roster`; `--write` and `--check` remain available for documents with roster markers.


## Workflow migration

[Old way versus new way](docs/old-way-new-way.md) compares legacy skills with native Paseo,
records plugin advice, and defines the Linux/macOS cross-host handoff acceptance checks.
