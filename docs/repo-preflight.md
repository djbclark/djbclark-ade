# Repo maintenance and security-posture preflight (`bin/ade-repo-preflight`)

Issue [#1152](https://github.com/djbclark/djbclark-ade/issues/1152), 2026-12-01. One read-only check of a repository or
fork before maintenance, release or review work. Code: `bin/ade_repo_preflight.py` (library) and
`bin/ade-repo-preflight` (command); tests: `tests/test_repo_preflight.py`.

## Read-only contract

It never changes GitHub settings, never pushes and never writes a file. GitHub is reached only by `gh api <path>`
through `review_bots.make_gh`, which refuses a non-GET request; git only by `ls-files` and `remote get-url`; `zizmor`
only with `--offline`. Repository and GitHub text is untrusted data: it is matched, cleaned and truncated, never
followed. Fixing a finding in a repository outside djbclark-ade needs the operator's yes (AGENTS.md order 11).

## Use

```sh
ade-repo-preflight --repo-dir PATH                              # offline: files in the checkout
ade-repo-preflight --repo-dir PATH --github OWNER/REPO --json   # plus GitHub settings
ade-repo-preflight --github OWNER/REPO --require-permission push
ade-repo-preflight --repo-dir PATH --run-zizmor --fail-on high
```

`--fail-on high|medium|low|never` (default `medium`). Exit 0: nothing at or above it and every check ran. Exit 1:
findings at or above it. Exit 2: usage error. Exit 3: no such finding, but a check could not be performed (severity
`unknown`: a missing token scope, an API error, `--run-zizmor` without `zizmor`). An `unknown` is never a pass.
`--fail-on never` can still exit 3.

`--github` alone reads `SECURITY.md`, issue templates, `CODEOWNERS` and workflows from the default branch. The ADB and
release-document scans need `--repo-dir`. With both, files come from the checkout and settings from GitHub: make sure
they are the same repository. A run makes about 10 API calls, plus one per environment and per dispatchable release
workflow (each capped at 30; AGENTS.md dispatch rule 26 for batches over many repositories).

## Checks

| Check | Source | What it reports |
|---|---|---|
| `permissions` | GitHub | the repository's own `permissions` object (`pull`, `triage`, `push`, `maintain`, `admin`): org membership proves none of them. `--require-permission` makes a missing one `high` |
| `pvr`, `pvr-link` | both | `GET repos/O/R/private-vulnerability-reporting`; a `/security/advisories/new` link while it is disabled (`high`), or one pointing at another repository (`medium`). Offline the status cannot be verified (`info`) |
| `security-policy`, `fork-security-policy` | both | no `SECURITY.md`; a fork (GitHub `fork`, or a local `upstream` remote) whose policy excludes forks, links the upstream owner, is copied unchanged from upstream (needs `--github`), or names a mailbox to confirm |
| `dependabot` | GitHub | alerts disabled (a 404 counts as disabled only with `admin`) |
| `branch-protection`, `review-rules`, `codeowners` | both | default branch with neither a ruleset nor protection; no required review; no `CODEOWNERS` (`medium` when code-owner review is required) |
| `environments` | GitHub | environments that hold secrets without required reviewers (`high` for release, signing or production names). Only the count of secrets is read into the report |
| `releases`, `signed-tags` | GitHub | the latest release is not immutable; its tag is lightweight or not verified |
| `release-doc-drift` | both | a document runs `gh workflow run X` for a missing workflow or one without `workflow_dispatch`; a dispatchable release workflow with no successful run. These are indicators: they do not prove the documented steps match the last release |
| `workflow-permissions` | both | no top-level `permissions:` (`medium`); `write-all` anywhere (`high`) |
| `action-pin` | both | a `uses:` not pinned to a full 40-character commit SHA (`docker://` needs a digest). `./` and same-repository references are excluded; `actions/*` and `github/*` are `low`, a branch ref elsewhere `high` |
| `script-injection` | both | `${{ inputs.* }}`, `${{ github.event.* }}` or `${{ github.head_ref }}` inside `run:` (`high`) |
| `pip-hashes`, `apt-pin` | both | `pip install` without `--require-hashes` (`medium` in release workflows, else `low`); a pinned apt version on a GitHub-hosted runner |
| `zizmor` | both | whether `zizmor` is installed and named by a workflow; with `--run-zizmor`, its findings; an audit that did not complete (any [exit code](https://docs.zizmor.sh/usage/#exit-codes) other than 0 or 10–14) is `unknown` |
| `adb-target` | checkout | a device command through bare `adb` (below) |

**Scanner limits.** The workflow reader is a line scanner, not a YAML parser: it does not follow YAML aliases, a
flow-style `run:` inside `{...}`, composite actions outside `.github/workflows`, or `actions/github-script` `script:`
inputs. A repository's own `zizmor.yml` can silence `zizmor` findings. `zizmor` covers more than these checks: run both.

## CI hardening guidance

1. **Run `zizmor`** in CI for every repository with workflows, and name it in review briefs ("run
   `zizmor --offline .` and report findings"). It covers the OpenSSF Scorecard `Dangerous-Workflow` and
   `Token-Permissions` risks ([OpenSSF concise guide](https://best.openssf.org/Concise-Guide-for-Developing-More-Secure-Software),
   [opensource.guide](https://opensource.guide/best-practices/)). Pin the action or tool you add like any other.
2. **Permissions:** a top-level `permissions: {}` or `contents: read`; widen per job.
3. **Actions:** pin third-party actions to a full commit SHA with the tag in a comment.
4. **Untrusted values:** pass them through `env:` and quote the shell variable:

   ```yaml
   - env:
       TITLE: ${{ github.event.pull_request.title }}
     run: printf '%s\n' "$TITLE"
   ```

5. **Python:** compile a hashed lock with `uv pip compile --generate-hashes requirements.in -o requirements.txt`;
   install with `pip install --require-hashes --no-deps -r requirements.txt`.
6. **apt:** do not pin package versions on GitHub-hosted runners (the image moves and old versions leave the mirror);
   log what was installed: `dpkg-query -W -f='${Package} ${Version}\n' PKG`.

## Quota-skipped reviewer bots are "no review"

A bot that skipped, or ran out of usage, did not review. `bin/review-bot-findings` and `bin/ade-merge-ready` report
`quota_skipped` / `no_review` ([review-boundary.md](review-boundary.md), "Listed reviewer bots"). The third-party
`check-pr` skill (installed from `greptileai/skills`, not part of this repository) reads check conclusions itself:
**when you use it, or any check rollup, run `review-bot-findings --repo OWNER/NAME --pr N` too**, and never report a
skipped, neutral or quota-limited reviewer as passing. An adversary or review brief lists such a bot as "no review".

## ADB target resolution

With two or more entries in `adb devices` (an offline Tailscale TCP endpoint counts), bare `adb shell` fails or a
script ends up talking to the wrong phone. Every script, `Justfile` recipe and workflow names its target:

```sh
serial="$(ade-repo-preflight --adb-target --repo-dir . ${1:+--serial "$1"})" || exit 1
adb -s "$serial" shell getprop ro.product.model
# or, for tools that call adb themselves:
export ANDROID_SERIAL="$serial"
```

Resolution order: `--serial`, `ANDROID_SERIAL`, the first non-comment line of `.adb-serial` in `--repo-dir` (machine
local: git-ignore it), else the only listed device. A named target must be listed in state `device`; with nothing
named, zero or several entries are refused. It runs only `adb devices` (which starts the local adb server) and never
connects, disconnects or restarts anything.

The `adb-target` scan reads scripts, `Justfile`s, Makefiles and Python argv lists (not `docs/` or `tests/`) for device
commands without `-s` / `-t`; server-level commands (`devices`, `connect`, `pair`, `kill-server`) are fine, and a file
that assigns or requires `ANDROID_SERIAL` is treated as resolved. It cannot follow a command built in a variable.
Real-device control itself goes through [handqa](handqa.md).
