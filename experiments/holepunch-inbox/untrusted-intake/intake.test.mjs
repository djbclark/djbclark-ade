import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { collectFrame, decodeFrame, openIntake } from './intake.mjs';

const makeFrame = (body = 'synthetic', id = 'a', kind = 'question') =>
  textFrame(JSON.stringify({ v: 1, id, kind, body }));
function textFrame(text) {
  const data = Buffer.from(text);
  const header = Buffer.alloc(4);
  header.writeUInt32BE(data.length);
  return Buffer.concat([header, data]);
}
const peer = 'test-only-peer';
async function fixture(t, opts = {}) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'ade-intake-test-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const open = o => openIntake({ directory, epoch: 'test-v1', ...opts, ...o });
  return { directory, open, intake: await open() };
}

test('bounds chunk buffering, declared length and exact end of frame', async () => {
  const good = makeFrame();
  assert.deepEqual(await collectFrame([good.subarray(0, 2), good.subarray(2, 15), good.subarray(15)], 256), good);
  const huge = Buffer.from([0, 1, 0, 0]);
  let readFurther = false;
  const chunks = (async function* () { yield huge; readFurther = true; })();
  await assert.rejects(collectFrame(chunks, 256), { code: 'bad_frame' });
  assert.equal(readFurther, false);
  await assert.rejects(collectFrame([good.subarray(0, -1)], 256), { code: 'bad_frame' });
  await assert.rejects(collectFrame([good, Uint8Array.of(1)], 256), { code: 'bad_frame' });
  assert.throws(() => decodeFrame(makeFrame('x'.repeat(256)), 256), { code: 'bad_frame' });
});

test('invalid bytes, duplicate fields, extra keys, and bad types persist nothing', async t => {
  const { intake, directory } = await fixture(t);
  const invalid = [
    Buffer.from([0, 0, 0, 1, 255]),
    textFrame('{"v":1,"id":"a","id":"b","kind":"status","body":"x"}'),
    textFrame('{"v":1,"id":"a","kind":"status","body":"x","extra":1}'),
    makeFrame({ text: 'x' }),
    makeFrame('x', 'abc/../../def'),
    makeFrame('x', 'abc', 'approval'),
    makeFrame('\ud800'),
  ];
  for (const frame of invalid) await assert.rejects(intake.record(peer, frame), { code: 'bad_message' });
  assert.deepEqual(await fs.readdir(directory), []);
});

test('recorded is separate from released; only enum and random opaque item are projected', async t => {
  const { open, intake, directory } = await fixture(t);
  const frame = makeFrame('private synthetic text', 'privateSyntheticId');
  const rec = await intake.record(peer, frame);
  assert.deepEqual(Object.keys(rec), ['state', 'receipt']);
  assert.equal(rec.state, 'recorded');
  const files = await fs.readdir(directory);
  assert.equal(files.length, 1);
  assert.equal((await fs.stat(path.join(directory, files[0]))).mode & 0o777, 0o600);
  assert.equal(JSON.parse(await fs.readFile(path.join(directory, files[0]))).state, 'recorded');
  const reopened = await open();
  assert.deepEqual(await reopened.record(peer, frame), rec);
  const review = await reopened.review(peer, 'privateSyntheticId');
  assert.deepEqual(review, { state: 'released', projection: { v: 1, item: rec.receipt, kind: 'question' } });
  for (const x of ['private synthetic text', 'privateSyntheticId', peer, 'grant', 'authority'])
    assert(!JSON.stringify(review).includes(x));
  assert.deepEqual(await (await open()).review(peer, 'privateSyntheticId'), review);
});

test('conflicting replay holds rather than overwriting; message IDs are peer-scoped', async t => {
  const { intake, open } = await fixture(t);
  const first = await intake.record(peer, makeFrame());
  const second = await intake.record('a-different-peer', makeFrame());
  assert.notEqual(first.receipt, second.receipt);
  await assert.rejects(intake.record(peer, makeFrame('replacement')), { code: 'conflict' });
  assert.deepEqual(await (await open()).review(peer, 'a'), { state: 'held' });
  await assert.rejects(intake.record(peer, makeFrame()), { code: 'conflict' });
  assert.equal((await intake.review('a-different-peer', 'a')).state, 'released');
});

test('one local typed classifier allow is persisted without leaking its input', async t => {
  let calls = 0;
  const classifyLocal = x => {
    calls++;
    assert.equal(x.text, 'synthetic');
    return { epoch: x.epoch, confidenceBps: 9900, verdict: 'allow', kind: x.kind };
  };
  const { intake, open } = await fixture(t, { mode: 'classifier', classifyLocal });
  const rec = await intake.record(peer, makeFrame());
  assert.equal(calls, 0);
  const expected = { state: 'released', projection: { v: 1, item: rec.receipt, kind: 'question' } };
  assert.deepEqual(await intake.review(peer, 'a'), expected);
  assert.deepEqual(await (await open()).review(peer, 'a'), expected);
  assert.equal(calls, 1);
});

test('malformed, low confidence, wrong kind, stale and hostile-looking replies hold', async t => {
  const allow = { epoch: 'test-v1', verdict: 'allow', kind: 'question', confidenceBps: 9900 };
  const variants = [{ ...allow, confidenceBps: 5000 }, { ...allow, kind: 'status' },
    { ...allow, epoch: 'previous-run' }, { ...allow, confidenceBps: Infinity },
    { ...allow, freeText: 'synthetic hostile free text' }, { ...allow, verdict: 'deny' },
    'allow', null];
  let index = 0;
  const { intake, open } = await fixture(t, { mode: 'classifier', classifyLocal: () => variants[index++] });
  for (let i = 0; i < variants.length; i++) {
    await intake.record(peer, makeFrame('synthetic', 'x' + i));
    assert.deepEqual(await intake.review(peer, 'x' + i), { state: 'held' });
  }
  assert.deepEqual(await (await open()).review(peer, 'x0'), { state: 'held' });
  assert.equal(index, variants.length);
});

test('timeout persists hold, ignores a late allow, and cannot pile up classifier jobs', async t => {
  let finish;
  let signal;
  let calls = 0;
  const classifyLocal = x => {
    calls++;
    signal = x.signal;
    return new Promise(resolve => { finish = () => resolve({
      epoch: x.epoch, verdict: 'allow', kind: x.kind, confidenceBps: 9900,
    }); });
  };
  const { intake, open } = await fixture(t, { mode: 'classifier', timeoutMs: 10, classifyLocal });
  await intake.record(peer, makeFrame());
  await intake.record(peer, makeFrame('second', 'b'));
  assert.deepEqual(await intake.review(peer, 'a'), { state: 'held' });
  assert.equal(signal.aborted, true);
  assert.deepEqual(await intake.review(peer, 'b'), { state: 'held' });
  assert.equal(calls, 1);
  finish();
  assert.deepEqual(await (await open()).review(peer, 'a'), { state: 'held' });
});

test('policy reload or tighter threshold makes a previous result stale', async t => {
  const { intake, open } = await fixture(t);
  await intake.record(peer, makeFrame());
  assert.equal((await intake.review(peer, 'a')).state, 'released');
  assert.deepEqual(await (await open({ epoch: 'test-v2' })).review(peer, 'a'), { state: 'held' });
  assert.deepEqual(await (await open({ minConfidenceBps: 9999 })).review(peer, 'a'), { state: 'held' });
});

test('global persistent cap, concurrent rejection and orphan cleanup bound retained work', async t => {
  const { intake, open, directory } = await fixture(t, { maxRecords: 1 });
  const first = intake.record(peer, makeFrame());
  await assert.rejects(intake.record(peer, makeFrame('second', 'b')), { code: 'busy' });
  const rec = await first;
  const orphan = path.join(directory, '.tmp-00000000-0000-0000-0000-000000000000');
  await fs.writeFile(orphan, 'crash fixture', { mode: 0o600 });
  const reopened = await open();
  await assert.rejects(fs.stat(orphan), { code: 'ENOENT' });
  assert.deepEqual(await reopened.record(peer, makeFrame()), rec);
  await assert.rejects(reopened.record(peer, makeFrame('new', 'b')), { code: 'store_full' });
});

test('a non-private store or corrupt record fails closed', async t => {
  const { intake, open, directory } = await fixture(t);
  await intake.record(peer, makeFrame());
  const [record] = await fs.readdir(directory);
  await fs.writeFile(path.join(directory, record), '{"state":"released"}', { mode: 0o600 });
  await assert.rejects(intake.review(peer, 'a'), { code: 'invalid_store_record' });
  await fs.chmod(directory, 0o755);
  await assert.rejects(open(), { code: 'non_private_store' });
});
