# Onboarding checklist for `/ade onboard <repo>`

Bring one repo onto djbclark-ade. Copy the checklist into your notes and tick each item.
Every step **checks first and writes only when the check fails**, so a re-run on an
onboarded repo is a no-op. `REPO` is the repo's shared checkout under `~/src/<name>`;
`WT` is your claimed worktree of it. Commands are verified against the scripts in
`~/src/djbclark-ade/bin/` (usage text at the top of each).

```
[ ] 0 Permission, fork check, worktree
[ ] 1 AGENTS.md + CLAUDE.md symlink
[ ] 2 graft
[ ] 3 git guard hooks + claim
[ ] 4 review bots
[ ] 5 instruction-lint baseline
[ ] 6 qa/ harness (only for device/HITL QA)
[ ] 7 fork enrollment (only for a maintained fork)
[ ] 8 ~/s registration
[ ] 9 Verify
```

## 0. Permission, fork check, worktree

- A repo other than djbclark-ade needs the operator's explicit yes before any write
  (`AGENTS.md` standing order 11). Ask once, through `steps`, naming the repo.
- Fork or own repo? `git -C REPO remote -v` and `gh repo view --json isFork,parent`.
  **A fork keeps its upstream's layout** (`~/CLAUDE.md` item 20): steps 1, 2 and 4 then
  add nothing to tracked files; local-only state goes in `.git/info/exclude`.
- Never edit `REPO` itself: `git -C REPO worktree add -b ade-onboard WT origin/<default>`,
  then claim it with `python3 ~/src/djbclark-ade/bin/ade_claims.py new --path WT --ttl 72`
  (owner fields come from `PASEO_AGENT_ID`; add `--purpose "ade onboard"`). Before you
  start, `git -C WT status` must be clean.

## 1. AGENTS.md + CLAUDE.md symlink

- Check: `test -L WT/CLAUDE.md && test "$(readlink WT/CLAUDE.md)" = AGENTS.md`.
- Own repo, check fails: if both files exist, merge `CLAUDE.md` into `AGENTS.md` first;
  then `ln -sfn AGENTS.md WT/CLAUDE.md`. A new `AGENTS.md` stays short: what the repo is,
  how to build and test (through `~/ops/site-private-djbclark/bin/bgrun`), and pointers
  to its docs. Do not copy the ADE's standing orders in; agents already load them.
- Fork: leave upstream's agent files as they are. Put any local agent notes under a
  fork-only path (for example `qa/AGENTS.md`), never in upstream's root files.

## 2. graft

- Check: `test -d WT/graft` and `graft check` in `WT`.
- Build: `graft build` in `WT` (deterministic, no API key). It may write a managed
  `<!-- graft:start -->` … `<!-- graft:end -->` block into tracked agent files
  (`AGENTS.md`, `GEMINI.md` where present) and untracked per-client hook files
  (`docs/queue.md` item 47). `instruction-lint` strips that block, so leave it.
- Own repo: commit `.ignore` (portable, re-admits `graft/` to ripgrep) and keep
  `/graft/` in `.gitignore`: `graft/.cache/` embeds local paths (djbclark-ade `AGENTS.md`
  "Graft files in git").
- Fork: commit nothing graft writes; list `graft/` and `.ignore` in
  `.git/info/exclude`, and revert graft's edits to tracked upstream files.

## 3. git guard hooks + claim

- Check: `git -C WT config --get core.hooksPath` prints nothing, and
  `~/src/djbclark-ade/bin/ade-git-guard claim ls --state active --json` lists your claim
  for `WT`.
- Install the ref hooks: `~/src/djbclark-ade/bin/ade-git-guard install WT`. Exit `2`
  not a repository; `78` `core.hooksPath` is set (another hook manager owns hooks:
  report it, do not unset it); `73` a `NAME.pre-ade` file is in the way (report it).
  `docs/git-guard.md` explains what the hooks and the PATH shim refuse.

## 4. Review bots

- The listed bots in `~/src/djbclark-ade/config/review-bots.toml` apply to every repo by
  default; nothing to add when they fit.
- Only when this repo must add or drop a bot: commit `.github/ade-review-bots.toml` <!-- optional: per-repo override --> on
  its default branch (format and rules: djbclark-ade `docs/review-boundary.md`,
  "Per-repo override"). A fork gets no such file unless the operator asks.

## 5. instruction-lint baseline

Two read-only runs (they cannot be combined):

```sh
~/src/djbclark-ade/bin/instruction-lint --root WT --check-refs --json > lint.json
~/src/djbclark-ade/bin/instruction-lint --root WT --digest --no-home --json > digest.json
```

Fix every error in files you own; record warnings and the `combined_sha256` in the PR
body as the baseline. `--since GIT_REF` limits a later run to new lines.

## 6. qa/ harness (only for device/HITL QA)

Skip unless the repo is tested on real devices or with a human in the loop. Otherwise
follow djbclark-ade `docs/qa-harness.md`: `qa/README.md` and `qa/SETUP.md` required,
`qa/Justfile` recommended, `qa/AGENTS.md` optional (recommended on forks). Real Android
devices go through `handqa` (`docs/handqa.md`).

## 7. Fork enrollment (only for a maintained fork)

A fork we patch and keep rebased is enrolled by a `[[component]]` entry in
djbclark-ade `config/forks.toml`, added by a reviewed djbclark-ade PR, never by hand on a
live checkout (`docs/fork-maintenance.md`, `docs/fork-sync.md`). Check it afterwards with
`~/src/djbclark-ade/bin/ade-fork-sync --id COMPONENT plan` (read-only). Desired
cherry-picks go in `config/fork-picks.toml` (`docs/fork-picks.md`). Every local change is
also filed upstream (`AGENTS.md` standing order 8).

## 8. ~/s registration

- Check: `just -f ~/s/justfile check` (exit `1` when the farm is out of date).
- Fix: `just -f ~/s/justfile` (the default `update` recipe). Needed only when the repo
  is a new `~/src/*` entry.

## 9. Verify

Read-only; every line must hold before you open the PR:

1. `readlink WT/CLAUDE.md` prints `AGENTS.md` (own repo).
2. `graft check` in `WT` exits `0`; `git -C WT status --short` shows no `graft/` path.
3. `git -C WT config --get core.hooksPath` prints nothing, and the claim is listed.
4. The step 5 lint has no errors in files you changed.
5. `just -f ~/s/justfile check` exits `0`.

Then commit with `git-commit-own`, push the branch, and open a PR in that repo (its own
review rules apply). Release the claim after the merge.
