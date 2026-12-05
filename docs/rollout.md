# Rollout hook file (`.ade/rollout.toml`) and `bin/ade-rollout-check`

Created 2026-12-05 (operator request relayed by the Paseo fork-10 lead). The generic rollout procedure is the
[`rollout` skill](../skills/rollout/SKILL.md); this document is the contract between that core and each
project. The lessons behind every rule are in
[skills/rollout/references/lessons.md](../skills/rollout/references/lessons.md).

## A. Where the file lives

One canonical name: **`.ade/rollout.toml`** at the root of the project's own repository, on the revision being
rolled out. The core reads it when present and **refuses to guess** when it is absent or invalid: no facts
from memory, an older runbook or another project. A project with no hook file gets a draft proposed to its
owner first.

The first project is Paseo (`frdminc/paseo`). Its draft is
[skills/rollout/examples/paseo.rollout.toml](../skills/rollout/examples/paseo.rollout.toml), derived from the
fork 10 cutover kit (FLEET.md and RUNBOOK.md rev 36, 2026-12-05). It is **to be proposed to frdminc/paseo** as
`.ade/rollout.toml`; it is not live until it lands there. djbclark-ade does not edit the Paseo repository.

Prior art checked (2026-12-05): Ansible's one-host-at-a-time pattern (`serial: 1` with a zero failure budget,
stop and roll back from the run log) and staged-rollout runbooks generally; none gives a per-project facts file
with an agent quiet gate, which is what this adds. The validator does not duplicate an existing tool
(`tool-find` matched only host-mutating deploy scripts in other repositories).

## B. The validator

```sh
~/src/djbclark-ade/bin/ade-rollout-check --repo <project repo> [--json]
~/src/djbclark-ade/bin/ade-rollout-check --file skills/rollout/examples/paseo.rollout.toml
```

Read-only: it parses the file, checks it against schema 1 below and prints the host order. It never runs a
check command, contacts a host or writes a file. Exit `0`: valid, `order` is the rollout order. Exit `1`:
invalid, each problem listed (`errors`); `warnings` never fail. Exit `2`: no hook file, unreadable, not TOML,
or a usage error. `--json` prints `{file, ok, errors, warnings, order}`. Tests:
`tests/test_ade_rollout_check.py`.

## C. Schema 1

### Top level

| Key | Required | Meaning |
|---|---|---|
| `schema` | yes | `1` |
| `project`, `repo` | yes | Name and `owner/repo` of the project. |
| `runbook` | yes | Path in the project repo to its reviewed step-by-step procedure. The core wraps it. |
| `lessons` | no | Path in the project repo where project-specific lessons are recorded. |

### `[hold]`

`auto_lift` (bool, required): when true, the hold lifts with no new "go" once every condition is recorded
true. `[[hold.conditions]]` (at least one): `id` (unique) and `describe`.

### `[run]`

`base` (required): the private directory every run is a **direct child** of (mode 0700). A host may override
it with `run_base`. Every run (primary, online smoke, renewed gate, recovery) is a fresh sibling, never nested
and never reusing another run's receipt or flag.

### `[quiet]`

| Key | Required | Meaning |
|---|---|---|
| `max_age_minutes` | yes | 1-60. The quiet receipt's time budget; stated before starting. |
| `listing` | yes | Agent-listing argv the gate uses. A `paseo` listing must pass `--background`. |
| `pass_line`, `override_line` | yes | The gate's measured-pass and override output. `override_line` must not contain `pass_line`. |
| `override` | yes | How the operator rules to proceed despite activity: `dialog` (a fresh dialog showing the counts), `operator-message` (an authenticated operator message id, quoted in the promotion notice) or `none`. A host may override it with `quiet_override`. |
| `[[quiet.allow]]` | no | Narrow exceptions, below. |

**`[[quiet.allow]]`** is the only way a non-quiet process passes the gate without an override, and it is a
per-project fact backed by an operator ruling, never core behaviour. Every field is an exact match; a process
that misses any one still stops the host and goes back to the operator.

| Key | Meaning |
|---|---|
| `id` | Unique name. |
| `hosts` | The exact host names the ruling covers. `platforms` is refused (that would be a blanket exemption). |
| `process` | The exact process command, for example `codex app-server`. |
| `parent` | The exact parent in its process chain, for example `plugin-process.js`. |
| `unit` | The service unit whose restart terminates it; each named host must have that `service`. |
| `conditions` | Everything that must also hold, for example `idle`, `no Paseo agent id`. |
| `terminated_by_restart` | Must be `true`: the ruling covers killing it with the unit. |
| `ruling` | Who ruled, when (UTC) and where. |

No field may hold a wildcard (`*`, `?`, `[`, `]`, `any`, `all`).

### `[approvals]`

`apply` (required): `fresh-dialog` (a new Allow dialog per mutating step) or `operator-message`.
`console_confirmation` (required): `all`, `offline-hosts` or `none`; a host with an offline window needs it.
`secrets`: `sudo-secretspec` key names only (UPPER_SNAKE_CASE), never values.

### `[[hosts]]`

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | Unique. |
| `platform` | yes | Free text that checks select by (`nixos`, `macos`, ...). |
| `role` | yes | `remote` (a server reached over the network), `local` (another machine at the operator's site) or `operator-mac` (the operator's own Mac that runs the orchestrating lead; at most one). |
| `order` | yes | Unique integer. Remote hosts first, then local, then the operator's Mac last; otherwise an error unless `[order] exception = "<reason>"` downgrades it to a warning. |
| `data_root`, `rollback_copy` | unless skipped | The real data root and the verified rollback copy or previous deploy ref. |
| `readiness` | unless skipped | Inline table: the service's own ready signal that post-install and post-rollback verification wait for. `run` (a command that answers only when ready, polled) or `log` plus `log_pattern` (where to read the supervisor's ready line, and the line), and `timeout_s` (1-1800). A port probe (`nc`, `ss -l`, `lsof -i`) or a `sleep` is refused: a port can listen a minute before the service is ready (vps-hub, 2026-12-05). A not-ready answer inside the bound is not a failure; only the timeout is. |
| `offline_window` | no | `true` when a step must run with every network path down. Then `offline_recovery` (how to get back online when a gate holds while offline) is required. |
| `service`, `kill_mode` | no | The service unit a restart affects and what the restart terminates (`kill_mode` is required with `service`). |
| `skip` | no | A reason; a skipped host is left out of the order and needs no checks. |
| `access`, `service_account`, `install_paths`, `run_base`, `quiet_override` | no | Context for the operator and runbook. |

### `[[checks]]`

| Key | Required | Meaning |
|---|---|---|
| `id` | yes | Unique. |
| `phase` | yes | `baseline`, `drain`, `preflight`, `apply`, `verify`, `rollback` or `post`. |
| `hosts` or `platforms` | one of them | Which hosts it covers; every name must exist. |
| `run` and/or `describe` | at least one | A command (documentation; the validator never runs it) or a manual step. |
| `on_fail` | yes | `hold`, `rollback` or `stop`. |
| `mutates` | no | `true` when it changes installed software, its data or its service state. Then `approval` (`fresh-dialog` or `operator-message`) is required, and the phase may not be `baseline`, `drain` or `verify`. |
| `offline_only` | no | `true` when it must run offline; every covered host needs `offline_window = true`. |

Every non-skipped host needs at least one `baseline`, `drain`, `verify` and `rollback` check: the core refuses
to guess any of them.

### Secrets

Any string anywhere in the file shaped like a credential (private-key header, GitHub, OpenAI-style, Slack, AWS
or 1Password service-account tokens) is an error, and the value is never printed.

## D. Full example

A small two-host project. The Paseo draft is the larger, real one.

```toml
schema = 1
project = "demo"
repo = "frdminc/demo"
runbook = "docs/RUNBOOK.md"
lessons = "docs/rollout-lessons.md"

[hold]
auto_lift = true
[[hold.conditions]]
id = "ci"
describe = "CI green on the exact release SHA; adversary APPROVE of that head and of the runbook hashes."

[run]
base = "~/.local/state/demo-rollout"

[quiet]
max_age_minutes = 15
listing = ["paseo", "ls", "-g", "--background", "--json"]
pass_line = "QUIET PASS"
override_line = "QUIET OVERRIDE"
override = "dialog"

[[quiet.allow]]
id = "plugin-helper"
hosts = ["vps"]
process = "codex app-server"
parent = "plugin-process.js"
unit = "demo.service"
conditions = ["idle", "no agent id"]
terminated_by_restart = true
ruling = "operator, 2026-12-05T22:21:26Z, question card in the lead session"

[approvals]
apply = "fresh-dialog"
console_confirmation = "offline-hosts"
secrets = ["DEMO_DEPLOY_TOKEN"]

[[hosts]]
name = "vps"
platform = "linux"
role = "remote"
order = 1
data_root = "/var/lib/demo"
rollback_copy = "previous deploy ref"
readiness = { log = "journalctl -u demo.service --since <service start>", log_pattern = "Worker ready", timeout_s = 180 }
service = "demo.service"
kill_mode = "control-group"

[[hosts]]
name = "bigmac"
platform = "macos"
role = "operator-mac"
order = 2
data_root = "~/.demo"
rollback_copy = "~/.local/state/demo-rollback/app"
readiness = { run = "demo status --ready", timeout_s = 120 }
offline_window = true
offline_recovery = "Before quit: keep the app open and ask the lead out of band. After quit: keep it closed, reconnect, start a fresh run."

[[checks]]
id = "baseline"
phase = "baseline"
platforms = ["linux", "macos"]
run = "demo-baseline --json > \"$RUN/baseline.json\""
on_fail = "hold"

[[checks]]
id = "drain"
phase = "drain"
platforms = ["linux", "macos"]
run = "demo-drain-check"
describe = "Exit 0 empty, 1 rows (hold), 2 unverifiable (hold)."
on_fail = "hold"

[[checks]]
id = "swap"
phase = "apply"
hosts = ["bigmac"]
mutates = true
offline_only = true
approval = "fresh-dialog"
describe = "Quit the old app offline, swap the bundle, relaunch."
on_fail = "rollback"

[[checks]]
id = "verify"
phase = "verify"
platforms = ["linux", "macos"]
run = "demo-smoke --agents-before \"$RUN/before.json\""
describe = "Version, identity equal to the baseline, every prior agent ID still present."
on_fail = "rollback"

[[checks]]
id = "rollback"
phase = "rollback"
platforms = ["linux", "macos"]
mutates = true
approval = "fresh-dialog"
describe = "Restore the stopped snapshot or the previous deploy ref, then verify it the same way."
on_fail = "stop"
```

## E. Changing the schema

The schema and validator change here, with tests, a changelog fragment and an adversary review; project facts
change in the project's repository. Add a lesson to `skills/rollout/references/lessons.md` when a new rule
comes from a real rollout.
