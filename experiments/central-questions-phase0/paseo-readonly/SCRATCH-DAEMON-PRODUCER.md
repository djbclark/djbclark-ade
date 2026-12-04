# Scratch daemon: verifying read-only question provenance

**Executive summary.** One enrolled synthetic Paseo seat can show a generic question to an independently authorized viewer in the local read-only console. The updated console uses short-lived view leases and rechecks them before painting or handing a viewer their draft. A working connection alone cannot authorize a view, including a zero count. There is no answer or approval path.

## Trust boundary

- The test starts the unmodified [Paseo v0.19.1 source](https://github.com/getpaseo/paseo/tree/v0.19.1) in its upstream isolated daemon harness, with one built-in mock provider implementation, disposable workspace/state, loopback port, empty home, MCP/relay/plugins/resume off, and no secrets, production seat, model inference or extension. A mock override fails if an approval function is called. The wire client only creates scratch mock workspaces/seats, starts canned mock turns, observes a synthetic timeline, and stops its mock turns.
- The experiment’s adapter is a private in-process subscriber to the known `AgentManager`, read-only. The exact daemon ID, workspace, seat, process-local provider session object and stable session ID, plus separate local owner/epoch/category enrollment, are rechecked before each view/transition. This is local process capability, not a new wire format, signature, more trustworthy provider content or production policy store. It has no ingress from the WebSocket client.
- Fresh enrollment requires an empty pending set. A `permission_requested` event must correspond to the exact current pending object for the enrolled seat; the adapter mints one opaque occurrence/revision 1 and retains a transient reference for identity checking plus a keyed digest of the bounded structured request until its retirement. The generic category is selected by local policy and neither text nor digests cross the console boundary. Lost events, clock regression, expiry, rewind, identity/scope/owner change, late enrollment and unrecognized contexts are withheld, not treated as zero. A verified withdrawal of the exact native request retires at revision 2. Native same-ID changed data has **no authoritative revision**, so it is withheld rather than treated as an update.
- The native timeline response carried a typed question, not a producer identity/session, occurrence, current owner epoch, decision revision or grant scope. This demo does not edit or extrapolate that payload. Its console shows only an enrolled mock seat, no fleet-wide coverage. The scratch keys, fences and enrollment are process-local; no distributed trust, persistence, revocation protocol or restart recovery is claimed.

## Scoped view lease and local drafts

- Separately register a process-local viewer capability against the particular scope. The trusted authorization source must provide a change subscription; it is separate from producer enrollment. No unsigned network message, client-supplied permissions payload, old render array, or fabricated row/lease can serve as authority. The internal DTO consists of copied, bounded data fields only; accessors and wrong shapes are refused. Arbitrary JavaScript objects/Proxies or untrusted frames are not this interface.
- A scope report (including empty) requires a witnessed, enrolled stream transition, a successful bounded native mock inventory equal to the manager's current pending map, and the unchanged local stream watermark during that synchronous read. It also requires reconciliation with the tracked occurrences/retirements. Regressing or conflicting same-watermark views cannot refresh a lease. An initial empty manager map, read failure, missing event, ambiguous replacement, or inventory disagreement is unknown, not empty. This proves only the enrolled local observation; it is not a durable complete stream barrier for installed production workers.
- A version-1 local view lease expires after five seconds or at the earliest question expiry, whichever comes first. Paint clears on unfavorable source/authority events, typed disconnect/resume and timer expiry; every display/storage access also revalidates against fresh authority. A completed capture must still be strictly before the original deadline, which starts at acquisition time even for an empty view; timer setup uses only the time remaining after capture. Resume and refresh require a newly issued opaque lease and row handles. Screen text or copies from outside this controller cannot be retracted; this fixture supplies no network/browser display.
- Drafts use a separate local namespace keyed from the authorized viewer's process-local capability plus producer/owner generation, occurrence, revision and exact request context; the storage key is opaque. Same-binding refresh/navigation/UI resume can keep a draft. Viewer, owner, context, revision, occurrence or producer change cannot read that draft; old storage is left inert. No drafts are put into status metadata, model input, logs or transport. Recheck the grant after local storage read before returning text.
- The mock occurrence evidence has a fixed 30 s lifetime; fresh UI leases do not extend it. A late retirement after expiry can invalidate that producer, and the 33rd distinct occurrence exceeds its bounded tombstone budget and invalidates it. Restart/re-enrollment creates fresh process-local identities and never reuses earlier bindings. Native upstream diagnostic TRACE may include raw events; this sandbox uses the silent test harness and does not alter production logs.

## Run

From this directory, using an independent, dependency-built source checkout of the exact v0.19.1 release (a9a803be528e84971cfd31ea960f9bd9c1ee2c6d):

```sh
node --test scratch-console-lease.test.cjs scratch-question-producer.test.cjs live-host-status.test.cjs projection.test.cjs source-binding.test.cjs producer-contract.test.cjs ../drafts.test.cjs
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

The daemon and workspace are created for the test and removed. The harness asserts the old port stops answering. Do not point this at an existing daemon home or use real messages. The two-seat test verifies one scoped row, unrelated/unauthorized suppression, a cleared paint and denied draft after viewer revocation, and draft continuity only through a fresh authorized lease. Stopping the mock turn retires the manager occurrence at revision 2, but the native v0.19.1 mock provider still reports the canceled request. The correct answer is therefore **unknown** rather than an empty list. Separate deterministic fixtures prove complete verified empty, missed-event and expiry fencing, owner/scope rotation, and bound-draft behavior. No answer/approval is called.

## Next operator check

The separate [keyboard inbox proof](OPERATOR-INBOX-PROOF.md) uses the local view lease with two fictional scopes. It does not enroll a production caller or change the blocker below.

Build a reviewed native extension or daemon-side observer that can read current scope ownership independently, use a real policy epoch, and attest all pending occurrences through a snapshot fence the console can verify on reconnect; keep it inaccessible to agent code and user payloads. Start with one newly enrolled scratch seat plus one unrelated seat: verify known-empty for the enrolled scope only, one synthetic asking card, a dropped or lost event with unknown state, owner rotation without old drafts becoming reusable, and startup with nonempty state remaining unknown until complete reconciliation. Add the separate conditional receiver only after this read path has passed independent review. Do not use an ad hoc approval route.
