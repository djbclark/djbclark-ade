import assert from 'node:assert/strict';
import { execFile, fork } from 'node:child_process';
import { generateKeyPairSync, sign } from 'node:crypto';
import { once } from 'node:events';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { challengeBytes, makeContinuityFixture } from './continuity.mjs';

const r = 'aa'.repeat(16);
const a = 'a1'.repeat(16);
const b = 'b2'.repeat(16);
const channel = i => i.toString(16).padStart(64, '0');
const expected = p => ({ agent: p.agent, expectedEpoch: p.epoch, expectedPin: p.pin });
const childEntry = fileURLToPath(new URL('./signer-child.mjs', import.meta.url));

function localTestKey() {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  return {
    publicKey: publicKey.export({ format: 'der', type: 'spki' }).toString('base64url'),
    proof(ch) {
      return { nonce: ch.nonce, signature: sign(null, challengeBytes(ch), privateKey).toString('base64url') };
    },
  };
}

async function startPrivateFixtureSigner(t, agent, epoch = 1) {
  const child = fork(childEntry, [],
    { execArgv: [], stdio: ['ignore', 'ignore', 'ignore', 'ipc'], env: {} });
  const exited = once(child, 'exit');
  t.after(async () => {
    if (child.connected) child.disconnect();
    try {
      await Promise.race([exited, new Promise((_, reject) => {
        const timer = setTimeout(() => reject(new Error('signer did not exit')), 1000);
        timer.unref();
      })]);
    } catch (error) {
      if (child.exitCode === null && child.signalCode === null) child.kill();
      await exited;
      throw error;
    }
  });
  const ready = once(child, 'message', { signal: AbortSignal.timeout(1500) });
  child.send({ agent, receiver: r, epoch });
  const [{ publicKey }] = await ready;
  assert.equal(typeof publicKey, 'string');

  // This adapter is private to the trusted owner-side test harness. An agent
  // fixture receives neither this object for another agent nor the raw pipe.
  async function nativeRequest(message) {
    const response = once(child, 'message', { signal: AbortSignal.timeout(1500) });
    child.send(message);
    const [res] = await response;
    if (res.error === 'signer_denied') throw Object.assign(new Error(res.error), { code: res.error });
    return res;
  }
  return Object.freeze({
    publicKey,
    setOwnerContext: ({ channel, session }) => nativeRequest({ op: 'owner_context', channel, session }),
    prove: challenge => nativeRequest({ op: 'prove', challenge }),
    checkNoExport: () => nativeRequest({ op: 'export_private_key' }),
  });
}

test('two legitimate same-label agents sharing a host channel prove only their own owner pins', async t => {
  const { owner, broker } = makeContinuityFixture({ receiver: r });
  const [signerA, signerB] = await Promise.all([startPrivateFixtureSigner(t, a), startPrivateFixtureSigner(t, b)]);
  const pinA = owner.enroll({ agent: a, label: 'same display label', publicKey: signerA.publicKey });
  const pinB = owner.enroll({ agent: b, label: 'same display label', publicKey: signerB.publicKey });
  assert.equal(pinA.label, pinB.label);
  assert.notEqual(pinA.pin, pinB.pin);
  const transport = broker.openSession(channel(1));
  assert.throws(() => broker.issue(transport, pinA.label), { code: 'unknown_agent' });
  assert.throws(() => broker.issue(transport, 'Ref: previous-turn'), { code: 'unknown_agent' });
  assert.throws(() => broker.issue(transport, channel(1)), { code: 'unknown_agent' });
  const ca = broker.issue(transport, a);
  const cb = broker.issue(transport, b);
  await Promise.all([signerA.setOwnerContext(ca), signerB.setOwnerContext(cb)]);
  const ordinary = await promisify(execFile)(process.execPath, ['-e',
    'process.stdout.write(String(process.connected === undefined && process.send === undefined))'], { env: {} });
  assert.equal(ordinary.stdout, 'true');
  await assert.rejects(signerB.prove(ca), { code: 'signer_denied' });
  await assert.rejects(signerA.checkNoExport(), { code: 'signer_denied' });
  await assert.rejects(signerB.checkNoExport(), { code: 'signer_denied' });
  const proofB = await signerB.prove(cb);
  assert.equal(broker.verify(transport, proofB).agent, b);
  assert.equal(broker.verified(transport, a), null);
  const proofA = await signerA.prove(ca);
  assert.equal(broker.verify(transport, proofA).pin, pinA.pin);
  assert.equal(broker.verified(transport, b).pin, pinB.pin);
});

test('successful proof is single-use, old session is closed, fresh reconnect succeeds', async t => {
  const { owner, broker } = makeContinuityFixture({ receiver: r });
  const signer = await startPrivateFixtureSigner(t, a);
  const pin = owner.enroll({ agent: a, label: 'first station', publicKey: signer.publicKey });
  const first = broker.openSession(channel(1));
  const initial = broker.issue(first, a);
  await signer.setOwnerContext(initial);
  const proof = await signer.prove(initial);
  const second = broker.openSession(channel(2));
  assert.throws(() => broker.verify(second, proof), { code: 'no_matching_challenge' });
  assert.equal(broker.verify(first, proof).pin, pin.pin); // wrong route did not spend it
  assert.throws(() => broker.verify(first, proof), { code: 'no_matching_challenge' });
  const beforeClose = broker.issue(second, a);
  assert.throws(() => broker.verify(second, { nonce: beforeClose.nonce,
    signature: Buffer.alloc(64).toString('base64url') }), { code: 'wrong_proof' });
  assert.equal(broker.verified(first, a).pin, pin.pin);
  broker.closeSession(first);
  assert.throws(() => broker.verified(first, a), { code: 'unknown_session' });
  const fresh = broker.issue(second, a);
  await assert.rejects(signer.prove(fresh), { code: 'signer_denied' });
  await signer.setOwnerContext(fresh);
  await assert.rejects(signer.prove(initial), { code: 'signer_denied' });
  assert.notEqual(initial.session, fresh.session);
  assert.notEqual(initial.nonce, fresh.nonce);
  assert.equal(fresh.pin, initial.pin);
  assert.equal(broker.verify(second, await signer.prove(fresh)).pin, pin.pin);
});

test('same key cannot displace a current session without a close', () => {
  const { owner, broker } = makeContinuityFixture({ receiver: r });
  const key = localTestKey();
  owner.enroll({ agent: a, label: 'same agent', publicKey: key.publicKey });
  const first = broker.openSession(channel(1));
  const second = broker.openSession(channel(2));
  broker.verify(first, key.proof(broker.issue(first, a)));
  const proof = key.proof(broker.issue(second, a));
  assert.throws(() => broker.verify(second, proof), { code: 'agent_session_active' });
  assert.equal(broker.verified(first, a).agent, a);
  broker.closeSession(first);
  assert.throws(() => broker.verify(second, proof), { code: 'no_matching_challenge' });
  assert.equal(broker.verify(second, key.proof(broker.issue(second, a))).agent, a);
});

test('expiration is exact and cannot be reset by resubmitting an otherwise valid proof', () => {
  let now = 3000;
  const { owner, broker } = makeContinuityFixture({ receiver: r, now: () => now });
  const key = localTestKey();
  owner.enroll({ agent: a, label: 'fixture', publicKey: key.publicKey });
  const handle = broker.openSession(channel(1));
  const ch = broker.issue(handle, a);
  assert.throws(() => broker.issue(handle, a), { code: 'challenge_pending' });
  const stale = key.proof(ch);
  now = ch.expires;
  assert.throws(() => broker.verify(handle, stale), { code: 'expired_challenge' });
  assert.throws(() => broker.verify(handle, stale), { code: 'no_matching_challenge' });
  const fresh = broker.issue(handle, a);
  now = fresh.issued - 1;
  assert.throws(() => broker.verify(handle, key.proof(fresh)), { code: 'expired_challenge' });
});

test('typed encoding binds receiver, reconnect session, channel, agent, epoch and pin', () => {
  const { owner, broker } = makeContinuityFixture({ receiver: r });
  const key = localTestKey();
  owner.enroll({ agent: a, label: 'fixture', publicKey: key.publicKey });
  const h = broker.openSession(channel(1));
  const changes = { receiver: b, session: b, channel: channel(2), agent: b, epoch: 2, pin: channel(3) };
  for (const [field, value] of Object.entries(changes)) {
    const real = broker.issue(h, a);
    const altered = { ...real, [field]: value };
    assert.throws(() => broker.verify(h, key.proof(altered)), { code: 'wrong_proof' }, field);
    assert.throws(() => broker.verify(h, key.proof(real)), { code: 'no_matching_challenge' });
  }
  const ch = broker.issue(h, a);
  assert(challengeBytes(ch).equals(challengeBytes(Object.fromEntries(Object.entries(ch).reverse()))));
  assert.throws(() => challengeBytes({ ...ch, Ref: 'decorative' }), { code: 'bad_challenge' });
  assert.throws(() => broker.verify(h, localTestKey().proof(ch)), { code: 'wrong_proof' });
});

test('owner rotation/revocation compare exact old pin, invalidate pending and fail closed', async t => {
  const { owner, broker } = makeContinuityFixture({ receiver: r });
  const [original, replacement] = await Promise.all([
    startPrivateFixtureSigner(t, a), startPrivateFixtureSigner(t, a, 2),
  ]);
  const first = owner.enroll({ agent: a, label: 'same agent', publicKey: original.publicKey });
  const h = broker.openSession(channel(4));
  const current = broker.issue(h, a);
  await original.setOwnerContext(current);
  broker.verify(h, await original.prove(current));
  const old = await original.prove(broker.issue(h, a));
  assert.throws(() => owner.rotate({ ...expected(first), expectedEpoch: 2,
    replacementPublicKey: replacement.publicKey }), { code: 'stale_owner_decision' });
  assert.equal(broker.verified(h, a).pin, first.pin);
  const rotated = owner.rotate({ ...expected(first), replacementPublicKey: replacement.publicKey });
  assert.equal(rotated.epoch, 2);
  assert.notEqual(rotated.pin, first.pin);
  assert.equal(broker.verified(h, a), null);
  assert.throws(() => broker.verify(h, old), { code: 'no_matching_challenge' });
  const next = broker.issue(h, a);
  await assert.rejects(original.prove(next), { code: 'signer_denied' });
  await replacement.setOwnerContext(next);
  broker.verify(h, await replacement.prove(next));
  const pending = await replacement.prove(broker.issue(h, a));
  assert.throws(() => owner.revoke(expected(first)), { code: 'stale_owner_decision' });
  assert.equal(owner.revoke(expected(rotated)).status, 'revoked');
  assert.equal(broker.verified(h, a), null);
  assert.throws(() => broker.verify(h, pending), { code: 'no_matching_challenge' });
  assert.throws(() => broker.issue(h, a), { code: 'unknown_agent' });
  assert.throws(() => owner.enroll({ agent: a, label: 'again', publicKey: localTestKey().publicKey }),
    { code: 'agent_already_known' });
  for (const signer of [original, replacement]) {
    assert.throws(() => owner.enroll({ agent: b, label: 'reuse', publicKey: signer.publicKey }),
      { code: 'key_already_enrolled' });
  }
});

test('mismatched receiver, malformed proof, duplicate session, and pending limits fail closed', () => {
  let clock = 8000;
  const { owner, broker } = makeContinuityFixture({ receiver: r, now: () => clock });
  const first = localTestKey();
  owner.enroll({ agent: a, label: 'one', publicKey: first.publicKey });
  owner.enroll({ agent: b, label: 'two', publicKey: localTestKey().publicKey });
  const h = broker.openSession(channel(1));
  assert.throws(() => broker.openSession(channel(1)), { code: 'channel_already_open' });
  assert.throws(() => broker.issue(Object.freeze({}), a), { code: 'unknown_session' });
  const copies = [h, ...Array.from({ length: 7 }, (_, i) => broker.openSession(channel(i + 2)))];
  assert.throws(() => broker.openSession(channel(9)), { code: 'sessions_full' });
  for (const handle of copies) for (const id of [a, b]) broker.issue(handle, id);
  owner.enroll({ agent: 'cc'.repeat(16), label: 'three', publicKey: localTestKey().publicKey });
  assert.throws(() => broker.issue(h, 'cc'.repeat(16)), { code: 'pending_full' });
  clock += 1000;
  const ch = broker.issue(h, a);
  assert.throws(() => broker.verify(h, { ...first.proof(ch), displayName: 'ignored?' }), { code: 'bad_proof' });
  assert.throws(() => broker.verify(h, { nonce: ch.nonce, signature: '*' }), { code: 'bad_encoding' });
  assert.throws(() => broker.verify(h, first.proof(ch)), { code: 'no_matching_challenge' });
});
