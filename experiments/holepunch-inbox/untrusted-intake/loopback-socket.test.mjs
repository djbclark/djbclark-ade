import assert from 'node:assert/strict';
import { once } from 'node:events';
import net from 'node:net';
import { readFile } from 'node:fs/promises';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import { frameTag } from './authenticated-frame.mjs';
import { startLoopbackFixture } from './loopback-socket-fixture.mjs';

const issuer = 'fixture-loopback';
const key = Buffer.alloc(32, 0x91);
const registry = new Map([[issuer, key]]);
function header(size) {
  const h = Buffer.alloc(21, 2);
  h[0] = 1;
  h.writeUInt32BE(size, 1);
  return h;
}
function frame() {
  const text = Buffer.from(JSON.stringify({ v: 1, id: 'test_wire', kind: 'status', body: 'synthetic' }));
  const inner = Buffer.alloc(4 + text.length);
  inner.writeUInt32BE(text.length);
  inner.set(text, 4);
  const h = header(inner.length);
  return { inner, wire: Buffer.concat([h, inner, frameTag(key, issuer, h, inner)]) };
}
async function until(fn, ms = 1000) {
  const deadline = performance.now() + ms;
  while (!fn()) {
    if (performance.now() >= deadline) throw new Error('fixture condition did not become true');
    await delay(2);
  }
}
async function linuxReceiveQueue(localPort, remotePort) {
  if (process.platform !== 'linux') return null;
  const loopback = port => '0100007F:' + port.toString(16).padStart(4, '0').toUpperCase();
  try {
    for (const line of (await readFile('/proc/net/tcp', 'utf8')).split('\n')) {
      const [, local, remote, state, queue] = line.trim().split(/\s+/);
      if (local === loopback(localPort) && remote === loopback(remotePort) && state === '01') {
        return Number.parseInt(queue.split(':')[1], 16);
      }
    }
  } catch { /* OS metric is advisory, not a precondition. */ }
  return null;
}
async function setup(t, options = {}) {
  const writes = [];
  const fixture = await startLoopbackFixture({
    registry, issuer, intake: { record: async (...args) => { writes.push(args); return { state: 'recorded' }; } },
    readMs: 200, totalMs: 450, ...options,
  });
  const clients = new Set();
  t.after(async () => {
    for (const c of clients) c.destroy();
    await fixture.close();
    assert.deepEqual(fixture.counts(), { sockets: 0, tasks: 0 });
  });
  async function connect() {
    const socket = net.createConnection({ port: fixture.port, host: '127.0.0.1' });
    clients.add(socket);
    socket.once('close', () => clients.delete(socket));
    const chunks = [];
    socket.on('data', chunk => chunks.push(chunk));
    socket.on('error', () => {});
    const done = new Promise(resolve => socket.once('close', () => resolve(Buffer.concat(chunks).toString())));
    await once(socket, 'connect');
    return { socket, done };
  }
  return { fixture, writes, connect };
}

test('fragmented real TCP stream is pulled in capped slices and recorded only after EOF', async t => {
  const { fixture, writes, connect } = await setup(t, { maxChunkBytes: 12 });
  const { socket, done } = await connect();
  const { inner, wire } = frame();
  socket.write(wire.subarray(0, 3));
  await until(() => fixture.metrics.appReadBytes === 3);
  socket.write(wire.subarray(3, 17));
  await until(() => fixture.metrics.appReadBytes === 17);
  socket.write(wire.subarray(17));
  await until(() => fixture.metrics.appReadBytes === wire.length);
  assert.equal(writes.length, 0, 'complete bytes are not a delimiter or permission');
  socket.end();
  assert.equal(await done, 'recorded\n');
  assert.deepEqual(writes, [[issuer, inner]]);
  assert(fixture.metrics.appMaxChunk <= 12);
});
test('short stream and invalid tag from TCP do not record', async t => {
  const { fixture, writes, connect } = await setup(t);
  const a = await connect();
  a.socket.end(frame().wire.subarray(0, 11));
  assert.equal(await a.done, 'truncated_frame\n');
  const b = await connect();
  const { wire } = frame();
  wire[wire.length - 1] ^= 1;
  b.socket.end(wire);
  assert.equal(await b.done, 'invalid_tag\n');
  assert.equal(fixture.metrics.appReadBytes, 11 + wire.length);
  assert.deepEqual(writes, []);
});
test('oversize declared via TCP after a split header never allocates a body', async t => {
  let allocated = 0;
  const { fixture, writes, connect } = await setup(t, {
    allocateBody(n) { allocated += n; return Buffer.alloc(n); },
  });
  const c = await connect();
  const h = header(0xffffffff);
  c.socket.write(h.subarray(0, 7));
  await until(() => fixture.metrics.appReadBytes === 7);
  c.socket.write(h.subarray(7));
  assert.equal(await c.done, 'bad_header\n');
  assert.equal(allocated, 0);
  assert.equal(fixture.metrics.appReadBytes, 21);
  assert.deepEqual(writes, []);
});
test('readable-mode backpressure holds application pulls while bounded test sender runs ahead', async t => {
  let allocated = 0;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const { fixture, writes, connect } = await setup(t, {
    highWaterMark: 512, readMs: 400, totalMs: 700,
    allocateBody(n) { allocated += n; return Buffer.alloc(n); },
    beforePull: signal => new Promise(resolve => {
      const done = () => { signal.removeEventListener('abort', done); resolve(); };
      signal.addEventListener('abort', done, { once: true });
      gate.then(done);
    }),
  });
  const c = await connect();
  const burst = 512 * 1024;
  c.socket.write(Buffer.concat([header(0xffffffff), Buffer.alloc(burst - 21)]));
  await until(() => fixture.metrics.nodeBytesReadPeak > 21);
  await delay(12);
  const before = fixture.metrics.nodeBytesReadPeak;
  await delay(12);
  assert.equal(fixture.metrics.nodeBytesReadPeak, before, 'Node stopped draining while no pulls occurred');
  assert.equal(fixture.metrics.appReadBytes, 0);
  assert(before < burst, 'not all bytes entered the Node buffer');
  const buffered = fixture.metrics.bufferedPeak;
  const stalledKernelReceiveQueueBytes = await linuxReceiveQueue(fixture.port, c.socket.localPort);
  release();
  await until(() => fixture.metrics.replies.bad_header === 1);
  assert.equal(fixture.metrics.appReadBytes, 21);
  assert.equal(allocated, 0);
  assert.deepEqual(writes, []);
  t.diagnostic(JSON.stringify({ offeredBytes: burst, highWaterMark: 512,
    stalledNodeReadBytes: before, peakNodeReadableBytesBeforePull: buffered,
    stalledKernelReceiveQueueBytes,
    adapterPulledBytes: fixture.metrics.appReadBytes, bodyAllocatedBytes: allocated }));
});
test('stalled connection times out and native concurrent cap rejects an extra connection', async t => {
  const { fixture, writes, connect } = await setup(t, { maxSockets: 1, readMs: 100, totalMs: 250 });
  const stalled = await connect();
  stalled.socket.write(Buffer.of(1, 0, 0));
  await until(() => fixture.metrics.appReadBytes === 3);
  const extra = await connect();
  assert.equal(await extra.done, '');
  await until(() => fixture.metrics.dropped === 1);
  assert.equal(await stalled.done, 'read_timeout\n');
  assert.equal(fixture.metrics.accepted, 1);
  assert.equal(fixture.metrics.peakSockets, 1);
  assert.deepEqual(writes, []);
  await until(() => fixture.counts().sockets === 0);
  const next = await connect();
  next.socket.end(frame().wire);
  assert.equal(await next.done, 'recorded\n');
});

test('explicit cleanup stops admissions, closes stalled sockets and removes handlers', async t => {
  const { fixture, connect, writes } = await setup(t);
  const client = await connect();
  client.socket.write(Buffer.of(1));
  await until(() => fixture.metrics.appReadBytes === 1);
  await fixture.close();
  await client.done;
  assert.deepEqual(fixture.counts(), { sockets: 0, tasks: 0 });
  const probe = net.createConnection({ port: fixture.port, host: '127.0.0.1' });
  try {
    const [error] = await once(probe, 'error');
    assert.equal(error.code, 'ECONNREFUSED');
  } finally { probe.destroy(); }
  assert.deepEqual(writes, []);
});
