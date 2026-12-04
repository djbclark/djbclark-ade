import assert from 'node:assert/strict';
import { fork } from 'node:child_process';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { challengeBytes } from './continuity.mjs';
import { currentHeadBytes, genesisDigest, openDurableOwnerRegistry,
  ownerEventBytes, signedEventDigest } from './durable-owner-registry.mjs';
import { digestBody, messageBytes } from './message-envelope.mjs';
import { openIntake } from '../untrusted-intake/intake.mjs';

const receiver = '01'.repeat(16);
const domain = '02'.repeat(16);
const recipient = '03'.repeat(16);
const agent = '04'.repeat(16);
const channel = i => i.toString(16).padStart(64, '0');
const spki = k => k.export({ format: 'der', type: 'spki' });
const proofSig = (key, content) => sign(null, content, key).toString('base64url');
const signerPath = fileURLToPath(new URL('./registry-restart-child.mjs', import.meta.url));

function agentKey() {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const raw = spki(publicKey);
  return {
    publicKey: raw.toString('base64url'),
    pin: createHash('sha256').update(raw).digest('hex'),
    proof(ch) { return { nonce: ch.nonce, signature: proofSig(privateKey, challengeBytes(ch)) }; },
    envelope(ch, body) {
      const header = {
        v: 1, domain, receiver, recipient, session: ch.session, channel: ch.channel, proof: ch.nonce,
        agent: ch.agent, epoch: ch.epoch, pin: ch.pin, id: 'stable_item', digest: digestBody(body),
      };
      return { header, signature: proofSig(privateKey, messageBytes(header)), body };
    },
  };
}

function makeAuthority() {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const rows = [];
  const api = {
    publicKey: spki(publicKey).toString('base64url'),
    append({ action, publicKey: replacementKey = null, label = null, expectedEpoch = null, expectedPin = null }) {
      const event = { v: 1, receiver, domain, seq: rows.length + 1, previous: api.tip(rows.length),
        action, agent, label, expectedEpoch, expectedPin, replacementKey };
      const signature = proofSig(privateKey, ownerEventBytes(event));
      rows.push({ event, signature });
      return { event, signature };
    },
    tip(seq = rows.length) {
      return seq === 0 ? genesisDigest : signedEventDigest(rows[seq - 1].event, rows[seq - 1].signature);
    },
    respond(request, { seq = rows.length, digest = api.tip(seq), nonce = request.nonce } = {}) {
      const head = { v: 1, receiver, domain, nonce, seq, digest };
      return { head, signature: proofSig(privateKey, currentHeadBytes(head)), changes: rows.slice(request.seq, seq) };
    },
  };
  return api;
}

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'ade-durable-owner-'));
  t.after(() => fs.rm(root, { force: true, recursive: true }));
  const directory = path.join(root, 'registry');
  await fs.mkdir(directory, { mode: 0o700 });
  const authority = makeAuthority();
  const opts = { directory, receiver, domain, authorityPublicKey: authority.publicKey };
  const initial = openDurableOwnerRegistry({ ...opts, initialize: true });
  t.after(() => initial.close());
  return { initial, opts, authority, root };
}

function assertSql(opts, seq, status) {
  const db = new DatabaseSync(path.join(opts.directory, 'owners.sqlite'), { readOnly: true });
  try {
    assert.deepEqual(db.prepare('PRAGMA quick_check').get().quick_check, 'ok');
    assert.equal(db.prepare('SELECT seq FROM meta').get().seq, seq);
    assert.equal(db.prepare('SELECT COUNT(*) AS count FROM changes').get().count, seq);
    assert.equal(db.prepare('SELECT status FROM pins WHERE agent=?').get(agent)?.status, status);
  } finally { db.close(); }
}

function verify(broker, handle, signer) {
  const ch = broker.issue(handle, agent);
  const proof = signer.proof(ch);
  const claim = broker.verify(handle, proof);
  return { proof, ch, claim };
}

async function freshProcess(t, config, source, signCurrent) {
  const child = fork(signerPath, [], { execArgv: [], env: {}, stdio: ['ignore', 'ignore', 'ignore', 'ipc'] });
  const exited = once(child, 'exit');
  t.after(async () => {
    if (child.exitCode === null && child.signalCode === null) child.kill();
    await exited;
  });
  const recv = async () => (await once(child, 'message', { signal: AbortSignal.timeout(2000) }))[0];
  const first = recv();
  child.send(config);
  const { request } = await first;
  const second = recv();
  child.send(source(request));
  let reply = await second;
  if (reply.challenge) {
    assert.equal(reply.priorRejected, true);
    const next = recv();
    child.send(signCurrent(reply.challenge));
    reply = await next;
  }
  const [code] = await exited;
  assert.equal(code, 0);
  return reply;
}

test('fresh receiver process reloads enrolled pin, requires new challenge after route change', async t => {
  const { initial, opts, authority } = await fixture(t);
  const A = agentKey();
  authority.append({ action: 'enroll', label: 'untrusted fixture', publicKey: A.publicKey });
  const first = await initial.refresh(req => authority.respond(req));
  assert.equal(first.state, 'available');
  const firstRoute = first.broker.openSession(channel(1));
  const { proof, claim } = verify(first.broker, firstRoute, A);
  assert.equal(claim.pin, A.pin);
  initial.close();
  assert.throws(() => first.broker.verified(firstRoute, agent), { code: 'freshness_unavailable' });
  const result = await freshProcess(t, { opts, agent, priorProof: proof },
    request => authority.respond(request), challenge => A.proof(challenge));
  assert.deepEqual(result, { state: 'available', epoch: 1, pin: A.pin });
  assertSql(opts, 1, 'active');
});

test('freshly signed stale head cannot resurrect a revoked pin with intact durable high-water', async t => {
  const { initial, opts, authority } = await fixture(t);
  const A = agentKey();
  authority.append({ action: 'enroll', label: 'fixture', publicKey: A.publicKey });
  const active = await initial.refresh(r => authority.respond(r));
  const h = active.broker.openSession(channel(2));
  const { proof } = verify(active.broker, h, A);
  authority.append({ action: 'revoke', expectedEpoch: 1, expectedPin: A.pin });
  assert.equal((await initial.refresh(r => authority.respond(r))).state, 'available');
  initial.close();
  assertSql(opts, 2, 'revoked');
  const stale = await freshProcess(t, { opts, agent, priorProof: proof }, request => authority.respond(request, { seq: 1 }));
  assert.deepEqual(stale, { state: 'unknown', reason: 'snapshot_rollback' });
  const after = openDurableOwnerRegistry(opts);
  t.after(() => after.close());
  const acceptedView = await after.refresh(r => authority.respond(r));
  const newHandle = acceptedView.broker.openSession(channel(3));
  assert.throws(() => acceptedView.broker.issue(newHandle, agent), { code: 'unknown_agent' });
  assertSql(opts, 2, 'revoked');
});

test('head replay, same-sequence conflict, invalid owner action and chain batch fail atomically', async t => {
  const { initial, opts, authority } = await fixture(t);
  const A = agentKey(), B = agentKey();
  authority.append({ action: 'enroll', label: 'fixture', publicKey: A.publicKey });
  let priorPacket;
  const first = await initial.refresh(r => { priorPacket = authority.respond(r); return priorPacket; });
  assert.equal(first.state, 'available');
  assert.deepEqual(await initial.refresh(() => priorPacket), { state: 'unknown', reason: 'freshness_proof_failed' });
  assert.deepEqual(await initial.refresh(r => authority.respond(r, { digest: 'ee'.repeat(32) })),
    { state: 'unknown', reason: 'snapshot_conflict' });
  authority.append({ action: 'rotate', expectedEpoch: 1, expectedPin: A.pin, publicKey: B.publicKey });
  authority.append({ action: 'revoke', expectedEpoch: 1, expectedPin: A.pin }); // valid owner signature; stale CAS
  assert.deepEqual(await initial.refresh(r => authority.respond(r)), { state: 'unknown', reason: 'stale_owner_decision' });
  assertSql(opts, 1, 'active');
  const repaired = await initial.refresh(r => authority.respond(r, { seq: 2 }));
  assert.equal(repaired.state, 'available');
  const h = repaired.broker.openSession(channel(4));
  assert.equal(verify(repaired.broker, h, B).claim.epoch, 2);
  assertSql(opts, 2, 'active');
});

test('unavailable freshness and monotonic lease expiry invalidate stored verified views', async t => {
  const { initial, opts, authority } = await fixture(t);
  const A = agentKey();
  authority.append({ action: 'enroll', label: 'fixture', publicKey: A.publicKey });
  assert.equal((await initial.refresh(r => authority.respond(r))).state, 'available');
  initial.close();
  let tick = 100;
  const live = openDurableOwnerRegistry({ ...opts, monotonicNow: () => tick });
  t.after(() => live.close());
  assert.deepEqual(await live.refresh(async () => { throw new Error('synthetic offline'); }),
    { state: 'unknown', reason: 'freshness_unavailable' });
  const ready = await live.refresh(r => authority.respond(r));
  const h = ready.broker.openSession(channel(5));
  verify(ready.broker, h, A);
  tick = 1100;
  assert.throws(() => ready.broker.verified(h, agent), { code: 'freshness_unavailable' });
  const again = await live.refresh(r => authority.respond(r));
  const current = again.broker.openSession(channel(6));
  verify(again.broker, current, A);
  assert.deepEqual(await live.refresh(undefined), { state: 'unknown', reason: 'freshness_unavailable' });
  assert.throws(() => again.broker.verified(current, agent), { code: 'freshness_unavailable' });
  assertSql(opts, 1, 'active'); // persisted status cannot grant on its own
});

test('owner-approved rekey preserves durable application receipt only via fresh signed active-epoch message', async t => {
  const { initial, opts, root, authority } = await fixture(t);
  const A = agentKey(), B = agentKey();
  const directory = path.join(root, 'records');
  const open = () => openIntake({ directory, epoch: 'ordinary_synthetic_policy' });
  const framed = Buffer.from(JSON.stringify({ v: 1, id: 'stable_item', kind: 'question', body: 'Ordinary fixture question.' }));
  const len = Buffer.alloc(4);
  len.writeUInt32BE(framed.length);
  const body = Buffer.concat([len, framed]);
  authority.append({ action: 'enroll', label: 'fixture', publicKey: A.publicKey });
  const first = await initial.refresh(r => authority.respond(r));
  const oldHandle = first.broker.openSession(channel(7));
  const oldCh = verify(first.broker, oldHandle, A).ch;
  const oldPacket = A.envelope(oldCh, body);
  const before = first.broker.createMessageIngress({ domain, recipient, quarantine: await open() });
  const receipt = await before.receive(oldHandle, oldPacket);
  authority.append({ action: 'rotate', expectedEpoch: 1, expectedPin: A.pin, publicKey: B.publicKey });
  assert.equal((await initial.refresh(r => authority.respond(r))).state, 'available');
  initial.close();
  const reloaded = openDurableOwnerRegistry(opts);
  t.after(() => reloaded.close());
  const current = await reloaded.refresh(r => authority.respond(r));
  const newHandle = current.broker.openSession(channel(8));
  const fresh = current.broker.issue(newHandle, agent);
  assert.equal(fresh.epoch, 2);
  assert.throws(() => current.broker.verify(newHandle, A.proof(fresh)), { code: 'wrong_proof' });
  const { ch } = verify(current.broker, newHandle, B);
  const after = current.broker.createMessageIngress({ domain, recipient, quarantine: await open() });
  await assert.rejects(after.receive(newHandle, oldPacket), { code: 'wrong_message_context' });
  assert.deepEqual(await after.receive(newHandle, B.envelope(ch, body)), receipt);
  assert.equal((await fs.readdir(directory)).length, 1);
  await reloaded.refresh(undefined);
  await assert.rejects(after.receive(newHandle, B.envelope(ch, body)), { code: 'freshness_unavailable' });
});

test('an actual SQL failure after inserting revoke rolls back journal, tombstone and high-water together', async t => {
  const { initial, opts, authority } = await fixture(t);
  const A = agentKey();
  authority.append({ action: 'enroll', label: 'fixture', publicKey: A.publicKey });
  assert.equal((await initial.refresh(r => authority.respond(r))).state, 'available');
  authority.append({ action: 'revoke', expectedEpoch: 1, expectedPin: A.pin });
  const db = new DatabaseSync(path.join(opts.directory, 'owners.sqlite'));
  try {
    // Synthetic post-write fault on our own disposable database. The
    // transaction inserts the change and writes pins before updating meta.
    db.exec(`CREATE TRIGGER test_fail_marker BEFORE UPDATE ON meta
      BEGIN SELECT RAISE(ABORT, 'synthetic post-write fault'); END;`);
    assert.deepEqual(await initial.refresh(r => authority.respond(r)),
      { state: 'unknown', reason: 'freshness_unavailable' });
    assertSql(opts, 1, 'active');
    db.exec('DROP TRIGGER test_fail_marker;');
    assert.equal((await initial.refresh(r => authority.respond(r))).state, 'available');
    assertSql(opts, 2, 'revoked');
  } finally { db.close(); }
});

test('a second local registry advancing the same durable floor fences an outstanding cached view', async t => {
  const { initial, opts, authority } = await fixture(t);
  const A = agentKey();
  authority.append({ action: 'enroll', label: 'fixture', publicKey: A.publicKey });
  const other = openDurableOwnerRegistry(opts);
  t.after(() => other.close());
  const first = await initial.refresh(r => authority.respond(r));
  const h = first.broker.openSession(channel(91));
  verify(first.broker, h, A);
  assert.equal(first.broker.verified(h, agent).pin, A.pin);
  authority.append({ action: 'revoke', expectedEpoch: 1, expectedPin: A.pin });
  assert.equal((await other.refresh(r => authority.respond(r))).state, 'available');
  assert.throws(() => first.broker.verified(h, agent), { code: 'freshness_unavailable' });
  assertSql(opts, 2, 'revoked');
});
