#!/usr/bin/env bash
# Node standard library only. No daemon, credentials, install, or network.
set -eu
cd -- "$(dirname -- "$0")"
node --test ../drafts.test.cjs
result=0
for arm in continuing fresh reference known-good-start; do
  for cp in 1 2 3; do
    module="$PWD/$arm/cp$cp.cjs"
    [[ -f "$module" ]] || continue
    printf '\n=== %s / checkpoint %s ===\n' "$arm" "$cp"
    PILOT_STAGE="$cp" PILOT_MODULE="$module" node --test --test-reporter=tap acceptance.cjs || result=1
  done
done
exit "$result"
