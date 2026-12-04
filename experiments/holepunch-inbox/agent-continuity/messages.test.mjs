import assert from 'node:assert/strict';
import { fork } from 'node:child_process';
import { generateKeyPairSync, sign } from 'node:crypto';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { challengeBytes, makeContinuityFixture } from './continuity.mjs';
import { digestBody, messageBytes, senderNamespace } from './message-envelope.mjs';
import { openIntake } from '../untrusted-intake/intake.mjs';

const receiver = '11'.repeat(16);
const recipient = '22'.repeat(16);
const domain = '33'.repeat(16);
const a = 'aa'.repeat(16);
const b = 'bb'.repeat(16);
const channel = n => n.toString(16).padStart(64, '0');
const filepath = fileURLToPath(new URL('./signer-child.mjs', import.meta.url));

function bodyFrame(id = 'synthetic_message', body = 'An ordinary invented question.') {
  const bytes = Buffer.from(JSON.stringify({ v: 1, id, kind: 'question', body }));
  const length = Buffer.alloc(4);
  length.writeUInt32BE(bytes.length);
  return Buffer.concat([length, bytes]);
}

function headerFor(ch, body, id = 'synthetic_message') {
  return {
    v: 1, domain, receiver, recipient, session: ch.session, channel: ch.channel, proof: ch.nonce,
    agent: ch.agent, epoch: ch.epoch, pin: ch.pin, id, digest: digestBody(body),
  };
}

async function childSigner(t, agent) {
  const child = fork(filepath, [], { execArgv: [], env: {},
    stdio: ['ignore', 'ignore', 'ignore', 'ipc'], serialization: 'advanced' });
  const exit = once(child, 'exit');
  t.after(async () => {
    if (child.connected) child.disconnect();
    const timer = setTimeout(() => child.kill(), 1000).unref();
    try { const [code] = await exit; assert.equal(code, 0); }
    finally { clearTimeout(timer); }
  });
  async function ask(message) {
    const ready = once(child, 'message', { signal: AbortSignal.timeout(1500) });
    child.send(message);
    const [reply] = await ready;
    if (reply.error) throw Object.assign(new Error(reply.error), { code: reply.error });
    return reply;
  }
  const { publicKey } = await ask({ agent, epoch: 1, receiver, recipient, domain });
  return {
    publicKey,
    async prove(ch) {
      await ask({ op: 'owner_context', session: ch.session, channel: ch.channel });
      return ask({ op: 'prove', challenge: ch });
    },
    async packet(header, body) {
      const { signature } = await ask({ op: 'sign_message', header, body });
      return { header, signature, body };
    },
  };
}

async function store(t) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'ade-signed-message-'));
  t.after(() => fs.rm(directory, { force: true, recursive: true }));
  const open = () => openIntake({ directory, epoch: 'synthetic_rules' });
  return { directory, open };
}

function gate(broker, intake, seen) {
  return broker.createMessageIngress({ domain, recipient, quarantine: {
    record(scope, bytes) { seen.push(scope); return intake.record(scope, bytes); },
  } });
}

async function prove(broker, handle, id, signer) {
  const ch = broker.issue(handle, id);
  broker.verify(handle, await signer.prove(ch));
  return ch;
}

test('two genuine agents on one host get separate verified sender/dedupe namespaces', async t => {
  const { owner, broker } = makeContinuityFixture({ receiver, domain });
  const [A, B] = await Promise.all([childSigner(t, a), childSigner(t, b)]);
  owner.enroll({ agent: a, label: 'same name', publicKey: A.publicKey });
  owner.enroll({ agent: b, label: 'same name', publicKey: B.publicKey });
  const sharedHost = broker.openSession(channel(1));
  const ca = await prove(broker, sharedHost, a, A);
  const cb = await prove(broker, sharedHost, b, B);
  const { directory, open } = await store(t);
  const seen = [];
  const intake = await open();
  assert.throws(() => broker.createMessageIngress({ domain: '55'.repeat(16), recipient, quarantine: intake }),
    { code: 'invalid_message_ingress' });
  const ingress = gate(broker, intake, seen);
  const body = bodyFrame();
  const hhA = headerFor(ca, body), hhB = headerFor(cb, body);
  await assert.rejects(B.packet(hhA, body), { code: 'signer_denied' });
  const bPacket = await B.packet(hhB, body);
  await assert.rejects(ingress.receive(sharedHost, { ...bPacket, header: hhA }),
    { code: 'wrong_message_signature' });
  assert.deepEqual(seen, []);
  const recA = await ingress.receive(sharedHost, await A.packet(hhA, body));
  const recB = await ingress.receive(sharedHost, bPacket);
  assert.equal(recA.state, 'recorded');
  assert.equal(recB.state, 'recorded');
  assert.notEqual(recA.receipt, recB.receipt);
  assert.equal((await fs.readdir(directory)).length, 2);
  assert.deepEqual(seen, [senderNamespace(domain, receiver, recipient, a),
    senderNamespace(domain, receiver, recipient, b)]);
  assert(!seen.includes(channel(1)));
});

test('reconnect needs a fresh signed envelope but reuses the durable application receipt', async t => {
  const { owner, broker } = makeContinuityFixture({ receiver, domain });
  const A = await childSigner(t, a);
  owner.enroll({ agent: a, label: 'invented tag', publicKey: A.publicKey });
  const first = broker.openSession(channel(11));
  const challenge = await prove(broker, first, a, A);
  const { directory, open } = await store(t);
  const seen = [];
  let ingress = gate(broker, await open(), seen);
  const body = bodyFrame();
  const original = await A.packet(headerFor(challenge, body), body);
  const rec = await ingress.receive(first, original);
  await assert.rejects(ingress.receive(broker.openSession(channel(12)), original),
    { code: 'agent_not_proven' });
  broker.closeSession(first);
  const next = broker.openSession(channel(13));
  const fresh = await prove(broker, next, a, A);
  ingress = gate(broker, await open(), seen);
  await assert.rejects(ingress.receive(next, original), { code: 'wrong_message_context' });
  await assert.rejects(ingress.receive(first, original), { code: 'unknown_session' });
  assert.equal(seen.length, 1);
  const retry = await A.packet(headerFor(fresh, body), body);
  assert.notEqual(retry.signature, original.signature);
  assert.deepEqual(await ingress.receive(next, retry), rec);
  assert.deepEqual(await ingress.receive(next, retry), rec); // same-connection duplicate is still a receipt
  const changed = bodyFrame('synthetic_message', 'Another ordinary invented question.');
  await assert.rejects(ingress.receive(next, await A.packet(headerFor(fresh, changed), changed)),
    { code: 'conflict' });
  const files = await fs.readdir(directory);
  assert.equal(files.length, 1);
  const saved = JSON.parse(await fs.readFile(path.join(directory, files[0]), 'utf8'));
  assert.equal(saved.handle, rec.receipt);
  assert.equal(saved.state, 'conflict');
  assert.equal(saved.body, 'An ordinary invented question.'); // first body not overwritten
  assert.equal(new Set(seen).size, 1);
});

test('wrong scope, stale proof, modified body and handshake signature never reach quarantine', async t => {
  const { owner, broker } = makeContinuityFixture({ receiver, domain });
  const A = await childSigner(t, a);
  const enrollment = owner.enroll({ agent: a, publicKey: A.publicKey, label: 'synthetic' });
  const h = broker.openSession(channel(21));
  const ch = broker.issue(h, a);
  const handshake = await A.prove(ch);
  broker.verify(h, handshake);
  const seen = [];
  const { open } = await store(t);
  const ingress = gate(broker, await open(), seen);
  const body = bodyFrame();
  const header = headerFor(ch, body);
  const packet = await A.packet(header, body);
  for (const k of ['domain', 'recipient', 'receiver', 'session', 'channel', 'proof']) {
    const wrong = { ...header, [k]: '55'.repeat(header[k].length / 2) };
    await assert.rejects(ingress.receive(h, { ...packet, header: wrong }), { code: 'wrong_message_context' });
  }
  await assert.rejects(ingress.receive(h, { ...packet, header: { ...header, epoch: 2 } }),
    { code: 'message_pin_changed' });
  await assert.rejects(ingress.receive(h, { ...packet, signature: handshake.signature }),
    { code: 'wrong_message_signature' });
  await assert.rejects(ingress.receive(h, { ...packet, body: bodyFrame('synthetic_message', 'Changed benign text.') }),
    { code: 'bad_body_digest' });
  await assert.rejects(ingress.receive(h, { ...packet, header: { ...header, id: 'another' } }),
    { code: 'wrong_message_signature' });
  await assert.rejects(A.packet({ ...header, id: 'another' }, body), { code: 'signer_denied' });
  assert.deepEqual(seen, []);
  const newProof = await prove(broker, h, a, A);
  await assert.rejects(ingress.receive(h, packet), { code: 'wrong_message_context' });
  const reissued = await A.packet(headerFor(newProof, body), body);
  owner.revoke({ agent: a, expectedEpoch: enrollment.epoch, expectedPin: enrollment.pin });
  await assert.rejects(ingress.receive(h, reissued), { code: 'agent_not_proven' });
  assert.deepEqual(seen, []);
});

test('signature valid for a mismatched application ID still cannot become a quarantine record', async () => {
  const { owner, broker } = makeContinuityFixture({ receiver, domain });
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  owner.enroll({ agent: a, label: 'unit fixture', publicKey: publicKey.export({ format: 'der', type: 'spki' }).toString('base64url') });
  const h = broker.openSession(channel(31));
  const ch = broker.issue(h, a);
  broker.verify(h, { nonce: ch.nonce, signature: sign(null, challengeBytes(ch), privateKey).toString('base64url') });
  let called = false;
  const ingress = broker.createMessageIngress({ domain, recipient, quarantine: {
    record() { called = true; },
  } });
  const body = bodyFrame();
  const header = headerFor(ch, body, 'different_application_id');
  const signature = sign(null, messageBytes(header), privateKey).toString('base64url');
  await assert.rejects(ingress.receive(h, { body, header, signature }), { code: 'message_id_mismatch' });
  assert.equal(called, false);
});
