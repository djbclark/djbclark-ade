import { createHash, randomUUID } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';

const idPattern = /^[a-zA-Z0-9_-]{1,64}$/;
const kinds = ['status', 'question'];
const strictObject = (o, names) => o !== null && typeof o === 'object' &&
  [null, Object.prototype].includes(Object.getPrototypeOf(o)) &&
  Reflect.ownKeys(o).length === names.length && names.every(k => {
    const d = Object.getOwnPropertyDescriptor(o, k);
    return d?.enumerable === true && 'value' in d;
  });
const hex = x => createHash('sha256').update(x).digest('hex');
const fingerprint = (peer, id) => hex(JSON.stringify([peer, id]));
const hold = () => ({ state: 'held' });
const fail = (code) => Object.assign(new Error(code), { code });

export function decodeFrame(bytes, maxFrameBytes) {
  if (!(bytes instanceof Uint8Array) || bytes.length < 5 || bytes.length > maxFrameBytes + 4) {
    throw fail('bad_frame');
  }
  const data = Buffer.from(bytes);
  const size = data.readUInt32BE();
  if (size !== data.length - 4 || size > maxFrameBytes) throw fail('bad_frame');
  try {
    const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(data.subarray(4));
    const o = JSON.parse(text);
    if (!strictObject(o, ['v', 'id', 'kind', 'body']) || o.v !== 1 ||
        typeof o.id !== 'string' || !idPattern.test(o.id) ||
        !kinds.includes(o.kind) || typeof o.body !== 'string' || o.body.length === 0 ||
        Buffer.from(o.body, 'utf8').toString('utf8') !== o.body ||
        text !== JSON.stringify({ v: 1, id: o.id, kind: o.kind, body: o.body })) throw fail('bad_message');
    return o;
  } catch {
    throw fail('bad_message');
  }
}

// Optional receiver helper: reject declared oversize after the first four
// bytes, and reject trailing bytes without adding them to a buffer. The
// transport still owns authenticated framing deadlines and connection limits.
export async function collectFrame(chunks, maxFrameBytes) {
  if (!Number.isSafeInteger(maxFrameBytes) || maxFrameBytes < 1 || maxFrameBytes > 16384) {
    throw fail('bad_config');
  }
  const scratch = Buffer.alloc(maxFrameBytes + 4);
  let count = 0;
  let expected;
  for await (const chunk of chunks) {
    if (!(chunk instanceof Uint8Array) || count + chunk.length > scratch.length ||
        (expected !== undefined && count + chunk.length > expected)) throw fail('bad_frame');
    scratch.set(chunk, count);
    count += chunk.length;
    if (expected === undefined && count >= 4) {
      expected = 4 + scratch.readUInt32BE();
      if (expected < 5 || expected > scratch.length || count > expected) throw fail('bad_frame');
    }
  }
  if (count !== expected) throw fail('bad_frame');
  return scratch.subarray(0, count);
}

async function syncDir(dir) {
  const fd = await fs.open(dir, 'r');
  try { await fd.sync(); } finally { await fd.close(); }
}

async function replaceRecord(dir, key, row) {
  const tmp = path.join(dir, '.tmp-' + randomUUID());
  try {
    const fd = await fs.open(tmp, 'wx', 0o600);
    try { await fd.writeFile(JSON.stringify(row)); await fd.sync(); }
    finally { await fd.close(); }
    await fs.rename(tmp, path.join(dir, key + '.json'));
    await syncDir(dir);
  } finally {
    await fs.unlink(tmp).catch(e => { if (e.code !== 'ENOENT') throw e; });
  }
}

// The embedding broker, not an agent, is the only caller. The private
// directory is exclusively owned by one running broker instance.
export async function openIntake({
  directory, epoch, mode = 'rules', classifyLocal,
  maxFrameBytes = 8192, maxRecords = 128, minConfidenceBps = 9800, timeoutMs = 100,
}) {
  const inRange = (n, min, max) => Number.isSafeInteger(n) && n >= min && n <= max;
  if (typeof directory !== 'string' || typeof epoch !== 'string' || !idPattern.test(epoch) ||
      !inRange(maxFrameBytes, 128, 16384) || !inRange(maxRecords, 1, 4096) ||
      !inRange(timeoutMs, 1, 5000) || !inRange(minConfidenceBps, 0, 10000) ||
      !['rules', 'classifier'].includes(mode) ||
      (mode === 'classifier' ? typeof classifyLocal !== 'function' : classifyLocal !== undefined)) {
    throw fail('bad_config');
  }
  directory = path.resolve(directory);
  await fs.mkdir(directory, { mode: 0o700 }).catch(e => { if (e.code !== 'EEXIST') throw e; });
  const info = await fs.lstat(directory);
  if (!info.isDirectory() || (info.mode & 0o077) ||
      (process.getuid && info.uid !== process.getuid())) throw fail('non_private_store');
  // Single-owner startup recovery after interruption between write and rename.
  for (const name of await fs.readdir(directory)) {
    if (/^\.tmp-[0-9a-f-]{36}$/.test(name)) await fs.unlink(path.join(directory, name));
    else if (!/^[0-9a-f]{64}\.json$/.test(name)) throw fail('unexpected_store_entry');
  }
  await syncDir(directory);
  await syncDir(path.dirname(directory));
  const policy = hex(JSON.stringify([epoch, mode, minConfidenceBps, timeoutMs]));
  let busy = false;
  let classifierBusy = false;
  async function exclusive(fn) {
    if (busy) throw fail('busy');
    busy = true;
    try { return await fn(); } finally { busy = false; }
  }
  const keyFor = (peer, id) => {
    if (typeof peer !== 'string' || typeof id !== 'string' ||
        !idPattern.test(peer) || !idPattern.test(id)) throw fail('bad_binding');
    return fingerprint(peer, id);
  };
  async function read(key) {
    try {
      const p = path.join(directory, key + '.json');
      const stat = await fs.lstat(p);
      if (!stat.isFile() || stat.size > 110000 || stat.mode & 0o077) throw fail('invalid_store_record');
      const row = JSON.parse(await fs.readFile(p, 'utf8'));
      if (!strictObject(row, ['handle', 'digest', 'kind', 'body', 'policy', 'state']) ||
          typeof row.handle !== 'string' ||
          !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(row.handle) ||
          !kinds.includes(row.kind) || typeof row.body !== 'string' ||
          row.digest !== hex(JSON.stringify([row.kind, row.body])) ||
          typeof row.policy !== 'string' || !/^[0-9a-f]{64}$/.test(row.policy) ||
          !['recorded', 'held', 'released', 'conflict'].includes(row.state)) throw fail('invalid_store_record');
      return row;
    } catch (e) {
      if (e.code === 'ENOENT') return null;
      throw fail('invalid_store_record');
    }
  }
  async function modelAllows(row) {
    if (classifierBusy) return false;
    classifierBusy = true;
    const controller = new AbortController();
    const request = { kind: row.kind, text: row.body, epoch, signal: controller.signal };
    const work = Promise.resolve().then(() => classifyLocal(Object.freeze(request)))
      .catch(() => null).finally(() => { classifierBusy = false; });
    let timer;
    try {
      const started = performance.now();
      const result = await Promise.race([work, new Promise(resolve => {
        timer = setTimeout(() => { controller.abort(); resolve(null); }, timeoutMs);
      })]);
      return controller.signal.aborted === false && performance.now() - started < timeoutMs &&
        strictObject(result, ['verdict', 'kind', 'confidenceBps', 'epoch']) &&
        result.verdict === 'allow' && result.kind === row.kind && result.epoch === epoch &&
        inRange(result.confidenceBps, minConfidenceBps, 10000);
    } catch {
      return false;
    } finally { clearTimeout(timer); }
  }

  function record(authenticatedPeer, frame) {
    return exclusive(async () => {
      const data = decodeFrame(frame, maxFrameBytes);
      const key = keyFor(authenticatedPeer, data.id);
      const digest = hex(JSON.stringify([data.kind, data.body]));
      const prior = await read(key);
      if (prior) {
        if (prior.digest !== digest || prior.state === 'conflict') {
          if (prior.state !== 'conflict') {
            await replaceRecord(directory, key, { ...prior, state: 'conflict' });
          }
          throw fail('conflict');
        }
        // Recorded acknowledges durable storage only, even for a previous release.
        await syncDir(directory);
        return { state: 'recorded', receipt: prior.handle };
      }
      if ((await fs.readdir(directory)).length >= maxRecords) throw fail('store_full');
      const handle = randomUUID();
      await replaceRecord(directory, key, {
        handle, digest, kind: data.kind, body: data.body, policy, state: 'recorded',
      });
      return { state: 'recorded', receipt: handle };
    });
  }

  function review(authenticatedPeer, id) {
    return exclusive(async () => {
      const key = keyFor(authenticatedPeer, id);
      const row = await read(key);
      if (!row || row.policy !== policy ||
          row.state === 'held' || row.state === 'conflict') return hold();
      if (row.state === 'recorded') {
        const allow = mode === 'rules' ? kinds.includes(row.kind) : await modelAllows(row);
        await replaceRecord(directory, key, { ...row, state: allow ? 'released' : 'held' });
        if (!allow) return hold();
      } else {
        await syncDir(directory);
      }
      return { state: 'released', projection: Object.freeze({ v: 1, item: row.handle, kind: row.kind }) };
    });
  }
  return Object.freeze({ record, review });
}
