# Scratch daemon: verifying read-only question provenance

**Executive summary.** One enrolled synthetic Paseo seat can show a generic pending question in the local read-only console. The real daemon must observe it in that exact seat and the operator’s separate policy must still select its owner and scope. A working connection alone does not qualify, an unrelated question cannot block the display, and a missing or changed binding remains unknown. There is no answer or approval path.

## Trust boundary

- The test starts the unmodified [Paseo v0.19.1 source](https://github.com/getpaseo/paseo/tree/v0.19.1) in its upstream isolated daemon harness, with one built-in mock provider implementation, disposable workspace/state, loopback port, empty home, MCP/relay/plugins/resume off, and no secrets, production seat, model inference or extension. A mock override fails if an approval function is called. The wire client only creates scratch mock workspaces/seats, starts canned mock turns, observes a synthetic timeline, and stops its mock turns.
- The experiment’s adapter is a private in-process subscriber to the known `AgentManager`, read-only. The exact daemon ID, workspace, seat, process-local provider session object and stable session ID, plus separate local owner/epoch/category enrollment, are rechecked before each view/transition. This is local process capability, not a new wire format, signature, more trustworthy provider content or production policy store. It has no ingress from the WebSocket client.
- Fresh enrollment requires an empty pending set. A `permission_requested` event must correspond to the exact current pending object for the enrolled seat; the adapter mints one opaque occurrence/revision 1 and retains a transient reference for identity checking plus a keyed digest of the bounded structured request until its retirement. The generic category is selected by local policy and neither text nor digests cross the console boundary. Lost events, clock regression, expiry, rewind, identity/scope/owner change, late enrollment and unrecognized contexts are withheld, not treated as zero. A verified withdrawal of the exact native request retires at revision 2. Native same-ID changed data has **no authoritative revision**, so it is withheld rather than treated as an update.
- The native timeline response carried a typed question, not a producer identity/session, occurrence, current owner epoch, decision revision or grant scope. This demo does not edit or extrapolate that payload. Its console shows only an enrolled mock seat, no fleet-wide coverage. The scratch keys, fences and enrollment are process-local; no distributed trust, persistence, revocation protocol or restart recovery is claimed.

## Run

From this directory, using an independent, dependency-built source checkout of the exact v0.19.1 release (a9a803be528e84971cfd31ea960f9bd9c1ee2c6d):

```sh
node --test scratch-question-producer.test.cjs live-host-status.test.cjs projection.test.cjs source-binding.test.cjs producer-contract.test.cjs ../drafts.test.cjs
python3 -B conditional-receiver.test.py

PASEO_SRC=/path/to/isolated/paseo-0.19.1
fixture_root=$(mktemp -d) || exit
mkdir "$fixture_root/home" "$fixture_root/tmp"
trap 'rm -rf -- "$fixture_root"' EXIT
env -i HOME="$fixture_root/home" TMPDIR="$fixture_root/tmp" PATH="$PATH" \
  GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null PASEO_NODE_ENV=test \
  PASEO_GIT_MAX_PROCESSES_PER_SECOND=10000 \
  node --conditions=source --import "$PASEO_SRC/node_modules/tsx/dist/loader.mjs" \
  "$PWD/scratch-question-producer.e2e.mts" "$PASEO_SRC"
```

The daemon and workspace are created for the test and removed. The harness asserts the old port stops answering. Do not point this at an existing daemon home or use real messages. The two-seat test proves one scoped pending row and unrelated-scope suppression, then stops a mock turn and checks revision 2 retirement and a new revision 1 occurrence. An owner change fails closed; no answer/approval is called.

## Next operator check

Build a reviewed native extension or daemon-side observer that can read current scope ownership independently, use a real policy epoch, and attest all pending occurrences through a snapshot fence the console can verify on reconnect; keep it inaccessible to agent code and user payloads. Start with one newly enrolled scratch seat plus one unrelated seat: verify known-empty for the enrolled scope only, one synthetic asking card, a dropped or lost event with unknown state, owner rotation without old drafts becoming reusable, and startup with nonempty state remaining unknown until complete reconciliation. Add the separate conditional receiver only after this read path has passed independent review. Do not use an ad hoc approval route.
