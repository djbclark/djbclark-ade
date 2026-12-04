import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createFrameSeam, frameTag } from './authenticated-frame.mjs';
import { openIntake } from './intake.mjs';

const issuer = 'test-issuer';
const alternate = 'second-test-issuer';
const fixtureKey = Buffer.alloc(32, 0xf3);
const registry = new Map([[issuer, fixtureKey], [alternate, fixtureKey]]);
function bodyFrame(text = 'synthetic private fixture', id = 'synthetic_id') {
  const data = Buffer.from(JSON.stringify({ v: 1, id, kind: 'question', body: text }));
  const header = Buffer.alloc(4);
  header.writeUInt32BE(data.length);
  return Buffer.concat([header, data]);
}
function header(length, nonce = 1, version = 1) {
  const h = Buffer.alloc(21, nonce);
  h[0] = version;
  h.writeUInt32BE(length, 1);
  return h;
}
function frame({ body = bodyFrame(), nonce = 1, name = issuer } = {}) {
  const h = header(body.length, nonce);
  return Buffer.concat([h, body, frameTag(fixtureKey, name, h, body)]);
}
const chunks = (...parts) => async function* () { yield* parts; };
function capture(options = {}) {
  const writes = [];
  const seam = createFrameSeam({
    registry, intake: { record: async (...args) => { writes.push(args); return { state: 'recorded' }; } },
    ...options,
  });
  return { seam, writes };
}
test('max-sized length claim is cut after the fixed header without payload allocation or read', async () => {
  let pulledBody = false;
  let allocated = 0;
  const { seam, writes } = capture({ allocateBody(n) { allocated += n; return Buffer.alloc(n); } });
  await assert.rejects(seam.receive(issuer, async function* () {
    const h = header(0xffffffff);
    yield h.subarray(0, 7);
    yield h.subarray(7);
    pulledBody = true;
    yield Buffer.alloc(12);
  }), { code: 'bad_header' });
  assert.equal(pulledBody, false);
  assert.equal(allocated, 0);
  assert.deepEqual(writes, []);
});
test('in-range but invalid version, zero length, oversized chunks and chunk flood are rejected', async () => {
  const { seam, writes } = capture({ maxChunkBytes: 32, maxChunks: 2 });
  await assert.rejects(seam.receive(issuer, chunks(header(5, 1, 9))), { code: 'bad_header' });
  await assert.rejects(seam.receive(issuer, chunks(header(0))), { code: 'bad_header' });
  await assert.rejects(seam.receive(issuer, chunks(Buffer.alloc(33))), { code: 'chunk_limit' });
  await assert.rejects(seam.receive(issuer, chunks(Buffer.of(1), Buffer.of(0), Buffer.of(0))), { code: 'chunk_limit' });
  await assert.rejects(seam.receive(issuer, chunks(Buffer.alloc(0))), { code: 'chunk_limit' });
  assert.deepEqual(writes, []);
});
test('verified full message passes intact across arbitrary bounded chunks', async () => {
  const { seam, writes } = capture({ maxChunkBytes: 40 });
  const wire = frame();
  const parts = [];
  for (let i = 0; i < wire.length; i += 17) parts.push(wire.subarray(i, i + 17));
  assert.deepEqual(await seam.receive(issuer, chunks(...parts)), { state: 'recorded' });
  assert.deepEqual(writes, [[issuer, bodyFrame()]]);
});
test('bit flips in body, length-independent nonce, or tag and issuer substitution never reach intake', async () => {
  const { seam, writes } = capture();
  for (const offset of [6, 26, frame().length - 1]) {
    const wire = frame();
    wire[offset] ^= 1;
    await assert.rejects(seam.receive(issuer, chunks(wire)), { code: 'invalid_tag' });
  }
  await assert.rejects(seam.receive(alternate, chunks(frame())), { code: 'invalid_tag' });
  let opened = false;
  await assert.rejects(seam.receive('unregistered', () => { opened = true; }), { code: 'unknown_issuer' });
  assert.equal(opened, false);
  assert.deepEqual(writes, []);
});
test('truncation and trailing data never reach intake, even after a valid tag', async () => {
  const { seam, writes } = capture();
  const complete = frame();
  await assert.rejects(seam.receive(issuer, chunks(complete.subarray(0, 4))), { code: 'truncated_frame' });
  await assert.rejects(seam.receive(issuer, chunks(complete.subarray(0, -1))), { code: 'truncated_frame' });
  await assert.rejects(seam.receive(issuer, chunks(complete, Buffer.of(1))), { code: 'trailing_bytes' });
  assert.deepEqual(writes, []);
});
test('issuer-scoped nonce reservation fences replay before intake, refuses overflow without eviction', async () => {
  const { seam, writes } = capture({ replayLimit: 2 });
  await seam.receive(issuer, chunks(frame()));
  await assert.rejects(seam.receive(issuer, chunks(frame())), { code: 'replay' });
  const changed = frame({ body: bodyFrame('new authenticated content') });
  await assert.rejects(seam.receive(issuer, chunks(changed)), { code: 'replay' });
  await seam.receive(alternate, chunks(frame({ name: alternate })));
  await assert.rejects(seam.receive(issuer, chunks(frame({ nonce: 2 }))), { code: 'replay_fence_full' });
  assert.equal(writes.length, 2);
});
test('aborts a slow read, does not queue concurrent receives, and holds debt until canceled read settles', async () => {
  const { seam, writes } = capture({ maxConcurrent: 1, readMs: 20, totalMs: 40 });
  let unblock;
  let abort;
  const active = seam.receive(issuer, signal => {
    abort = signal;
    return { [Symbol.asyncIterator]() { return {
      next: () => new Promise(resolve => { unblock = resolve; }),
      return: async () => ({ done: true }),
    }; } };
  });
  await assert.rejects(seam.receive(issuer, chunks(frame())), { code: 'busy' });
  await assert.rejects(active, { code: 'read_timeout' });
  assert.equal(abort.aborted, true);
  await assert.rejects(seam.receive(issuer, chunks(frame())), { code: 'busy' });
  unblock({ done: true });
  await new Promise(resolve => setImmediate(resolve));
  await seam.receive(issuer, chunks(frame()));
  assert.equal(writes.length, 1);
});
test('a complete frame without end-of-envelope times out before intake', async () => {
  const { seam, writes } = capture({ readMs: 20, totalMs: 40 });
  await assert.rejects(seam.receive(issuer, async function* (signal) {
    yield frame();
    if (!signal.aborted) await new Promise(resolve => signal.addEventListener('abort', resolve, { once: true }));
  }), { code: 'read_timeout' });
  assert.deepEqual(writes, []);
});
test('actual quarantine projects no issuer, nonce, input ID or raw body; fresh envelope cannot duplicate record', async t => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'ade-wire-test-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const intake = await openIntake({ directory, epoch: 'test-v1' });
  const seam = createFrameSeam({ registry, intake });
  const receipt = await seam.receive(issuer, chunks(frame()));
  assert.deepEqual(await seam.receive(issuer, chunks(frame({ nonce: 2 }))), receipt);
  assert.equal((await fs.readdir(directory)).length, 1);
  const result = await intake.review(issuer, 'synthetic_id');
  assert.deepEqual(result.projection, { v: 1, item: receipt.receipt, kind: 'question' });
  for (const secret of [issuer, 'synthetic_id', 'synthetic private fixture', 'nonce', 'tag'])
    assert(!JSON.stringify(result.projection).includes(secret));
});
test('a valid tag cannot make a malformed inner frame readable or grant any authority', async t => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'ade-wire-bad-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const intake = await openIntake({ directory, epoch: 'test-v1' });
  const seam = createFrameSeam({ registry, intake });
  await assert.rejects(seam.receive(issuer, chunks(frame({ body: Buffer.of(0, 0, 0, 1, 255) }))), { code: 'bad_message' });
  assert.deepEqual(await fs.readdir(directory), []);
});

test('regular tiny reads cannot extend the total frame budget', async () => {
  const { seam, writes } = capture({ readMs: 30, totalMs: 45 });
  await assert.rejects(seam.receive(issuer, async function* (signal) {
    for (let i = 0; i < 100 && !signal.aborted; i++) {
      await new Promise(resolve => setTimeout(resolve, 10));
      yield Buffer.of(1);
    }
  }), { code: 'read_timeout' });
  assert.deepEqual(writes, []);
});
