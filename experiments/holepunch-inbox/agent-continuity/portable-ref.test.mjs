import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import test from 'node:test';
import { makePortableRefVerifier, refRecordBytes } from './portable-ref.mjs';

const domain = '61'.repeat(16), a = 'a1'.repeat(16), b = 'b2'.repeat(16);
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const r1 = 'Ref-fixture-1', r2 = 'Ref-fixture-2';

function actor(agent, epoch) {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const der = publicKey.export({ type: 'spki', format: 'der' });
  return {
    agent, epoch, pin: digest(der),
    enrollment: (status = 'active') => ({ agent, epoch, status, publicKey: der.toString('base64url') }),
    signed: record => sign(null, refRecordBytes(record), privateKey).toString('base64url'),
  };
}

function packageFor(signer, ref, artifact, overrides = {}) {
  const record = {
    v: 1, alg: 'ed25519', domain, ref, agent: signer.agent, epoch: signer.epoch, pin: signer.pin,
    kind: 'handoff', claimedTimeMs: 12345, artifactDigest: digest(artifact), ...overrides,
  };
  return { record, signature: signer.signed(record), artifact };
}

function anchor(bundle) {
  return { ref: bundle.record.ref, recordDigest: digest(refRecordBytes(bundle.record)),
    artifactDigest: bundle.record.artifactDigest };
}

function forwarded(bundle) {
  // An ordinary forward changes JSON property order, not versioned canonical
  // semantics or payload bytes. No mutable authorization/replay state exists.
  const copy = JSON.parse(JSON.stringify({
    record: Object.fromEntries(Object.entries(bundle.record).reverse()),
    signature: bundle.signature,
    artifact: bundle.artifact.toString('base64url'),
  }));
  return { ...copy, artifact: Buffer.from(copy.artifact, 'base64url') };
}

test('ordinary forwarded detached record verifies exact immutable Ref/bytes, never authority', () => {
  const key = actor(a, 1);
  const bundle = packageFor(key, r1, Buffer.from('An ordinary invented handoff.'));
  const v = makePortableRefVerifier({ domain, anchors: [anchor(bundle)], keyHistory: [key.enrollment()] });
  const result = v.verifyCopy(r1, forwarded(bundle));
  assert.deepEqual(result, { reason: 'signature_verified', signatureValid: true, refBinding: 'matched',
    artifactIntegrity: 'matched', enrolledKeyStatus: 'active', claimedTimeMs: 12345,
    currentAuthorization: 'unknown' });
  assert.deepEqual(v.verifyCopy(r1, forwarded(bundle)), result);
  assert.deepEqual(Object.keys(v), ['verifyCopy']);
});

test('even valid other Ref or signer cannot substitute for an existing immutable anchor', () => {
  const A = actor(a, 1), B = actor(b, 1);
  const bytes = Buffer.from('An ordinary invented result.');
  const original = packageFor(A, r1, bytes);
  const other = packageFor(B, r2, bytes);
  const providedAnchor = anchor(original);
  const v = makePortableRefVerifier({ domain, anchors: [providedAnchor, anchor(other)],
    keyHistory: [A.enrollment(), B.enrollment()] });
  assert.equal(v.verifyCopy(r1, other).reason, 'wrong_ref_or_domain');
  const wrongAgent = packageFor(B, r1, bytes);
  assert.equal(v.verifyCopy(r1, wrongAgent).reason, 'ref_anchor_mismatch');
  const wrongDomain = packageFor(A, r1, bytes, { domain: '88'.repeat(16) });
  assert.equal(v.verifyCopy(r1, wrongDomain).reason, 'wrong_ref_or_domain');
  // The trusted caller cannot accidentally mutate an already created verifier.
  Object.assign(providedAnchor, anchor(wrongAgent));
  assert.equal(v.verifyCopy(r1, wrongAgent).signatureValid, null);
  assert.equal(v.verifyCopy(r1, original).signatureValid, true);
  assert.equal(v.verifyCopy('UnknownRef', original).reason, 'unknown_ref');
});

test('modified bytes/signature, unsupported formats and unknown enrolled public keys are rejected', () => {
  const A = actor(a, 1), unrelated = actor(b, 1);
  const bundle = packageFor(A, r1, Buffer.from('One ordinary invented handoff.'));
  const v = makePortableRefVerifier({ domain, anchors: [anchor(bundle)], keyHistory: [A.enrollment()] });
  const body = { ...bundle, artifact: Buffer.from('A different benign handoff.') };
  assert.deepEqual(v.verifyCopy(r1, body), { reason: 'artifact_digest_mismatch', signatureValid: null,
    refBinding: 'matched', artifactIntegrity: 'failed', enrolledKeyStatus: 'unknown', claimedTimeMs: null,
    currentAuthorization: 'unknown' });
  const record = { ...bundle, record: { ...bundle.record, claimedTimeMs: 0 } };
  assert.equal(v.verifyCopy(r1, record).reason, 'ref_anchor_mismatch');
  const changedSig = Buffer.from(bundle.signature, 'base64url');
  changedSig[0] ^= 1;
  assert.equal(v.verifyCopy(r1, { ...bundle, signature: changedSig.toString('base64url') }).signatureValid, false);
  for (const changed of [{ v: 2 }, { alg: 'none' }]) {
    assert.equal(v.verifyCopy(r1, { ...bundle, record: { ...bundle.record, ...changed } }).reason, 'unsupported_record');
  }
  const untouched = makePortableRefVerifier({ domain, anchors: [anchor(bundle)], keyHistory: [unrelated.enrollment()] });
  assert.equal(untouched.verifyCopy(r1, bundle).reason, 'unknown_enrolled_key');
  assert.equal(v.verifyCopy(r1, { ...bundle, publicKey: unrelated.enrollment().publicKey }).reason, 'invalid_bundle');
});

test('retired key can prove original portable provenance, not backdated authority or a rebound Ref', () => {
  const old = actor(a, 1), replacement = actor(a, 2);
  const oldBundle = packageFor(old, r1, Buffer.from('Original benign handoff.'));
  const currentBundle = packageFor(replacement, r2, Buffer.from('Current benign handoff.'));
  const afterRotate = makePortableRefVerifier({ domain, anchors: [anchor(oldBundle), anchor(currentBundle)],
    keyHistory: [old.enrollment('retired'), replacement.enrollment()] });
  const oldResult = afterRotate.verifyCopy(r1, oldBundle);
  assert.equal(oldResult.signatureValid, true);
  assert.equal(oldResult.enrolledKeyStatus, 'retired');
  assert.equal(oldResult.currentAuthorization, 'unknown');
  assert.equal(afterRotate.verifyCopy(r2, currentBundle).signatureValid, true);
  const backdated = packageFor(old, r1, Buffer.from('Different ordinary handoff.'), { claimedTimeMs: 1 });
  assert.equal(afterRotate.verifyCopy(r1, backdated).reason, 'ref_anchor_mismatch');
  assert.equal(afterRotate.verifyCopy(r1, backdated).currentAuthorization, 'unknown');
  const afterRevoke = makePortableRefVerifier({ domain, anchors: [anchor(oldBundle)],
    keyHistory: [old.enrollment('revoked'), replacement.enrollment()] });
  const historical = afterRevoke.verifyCopy(r1, oldBundle);
  assert.equal(historical.signatureValid, true); // mathematical, not trustworthy provenance or authority
  assert.equal(historical.enrolledKeyStatus, 'revoked');
  assert.equal(historical.reason, 'signature_matches_revoked_key');
  assert.equal(historical.currentAuthorization, 'unknown');
});

test('conflicting anchors, repeated enrolled key and effect-like record kinds fail closed', () => {
  const key = actor(a, 1);
  const bundle = packageFor(key, r1, Buffer.from('A benign handoff.'));
  const one = anchor(bundle);
  assert.throws(() => makePortableRefVerifier({
    domain, anchors: [one, { ...one, artifactDigest: '00'.repeat(32) }], keyHistory: [key.enrollment()],
  }), { code: 'invalid_catalog' });
  assert.throws(() => makePortableRefVerifier({
    domain, anchors: [one], keyHistory: [key.enrollment(), { ...key.enrollment('retired'), agent: b }],
  }), { code: 'invalid_key_history' });
  assert.throws(() => refRecordBytes({ ...bundle.record, kind: 'permission_approval' }), { code: 'invalid_record' });
});
