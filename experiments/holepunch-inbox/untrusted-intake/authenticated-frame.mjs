import { createHmac, timingSafeEqual } from 'node:crypto';

const headerBytes = 21; // version (1), length (4), nonce (16)
const tagBytes = 32;
const scope = Buffer.from('ade-inbox-synthetic-frame-v1\0');
const validIssuer = /^[a-zA-Z0-9_-]{1,64}$/;
const fail = code => Object.assign(new Error(code), { code });
const integer = (x, min, max) => Number.isSafeInteger(x) && x >= min && x <= max;

// Key and issuer come from the local fixture registry, never from the frame.
export function frameTag(key, issuer, header, body) {
  return createHmac('sha256', key).update(scope).update(issuer, 'ascii')
    .update(Buffer.of(0)).update(header).update(body).digest();
}

export function createFrameSeam({
  registry, intake, maxBodyBytes = 8196, maxChunkBytes = 1024,
  maxChunks = 128, maxConcurrent = 2, replayLimit = 256,
  readMs = 100, totalMs = 1000, allocateBody = Buffer.alloc,
}) {
  if (!(registry instanceof Map) || !integer(registry.size, 1, 64) ||
      [...registry].some(([id, key]) => typeof id !== 'string' || !validIssuer.test(id) ||
        !Buffer.isBuffer(key) || key.length !== 32) ||
      !intake || typeof intake.record !== 'function' ||
      !integer(maxBodyBytes, 5, 16388) || !integer(maxChunkBytes, 1, 16388) ||
      !integer(maxChunks, 1, 4096) || !integer(maxConcurrent, 1, 16) ||
      !integer(replayLimit, 1, 4096) || !integer(readMs, 1, 5000) ||
      !integer(totalMs, readMs, 10000) || typeof allocateBody !== 'function') {
    throw fail('bad_config');
  }
  const keys = new Map([...registry].map(([id, key]) => [id, Buffer.from(key)]));
  const seen = new Set();
  let active = 0;

  async function receive(issuer, makeSource) {
    const key = keys.get(issuer);
    if (!key || typeof makeSource !== 'function') throw fail('unknown_issuer');
    if (active >= maxConcurrent) throw fail('busy');
    active++;
    const controller = new AbortController();
    const deadline = performance.now() + totalMs;
    const pending = new Set();
    let iterator;
    let closed = false;
    function track(fn) {
      const work = Promise.resolve().then(fn);
      pending.add(work);
      work.then(() => pending.delete(work), () => pending.delete(work));
      return work;
    }
    async function pull() {
      const remaining = deadline - performance.now();
      if (remaining <= 0) throw fail('read_timeout');
      const readDeadline = performance.now() + Math.min(readMs, remaining);
      let timer;
      try {
        const next = await Promise.race([
          track(() => iterator.next()),
          new Promise((_, reject) => {
            timer = setTimeout(() => reject(fail('read_timeout')), Math.max(1, Math.ceil(readDeadline - performance.now())));
          }),
        ]);
        if (performance.now() >= readDeadline) throw fail('read_timeout');
        if (!next || typeof next.done !== 'boolean') throw fail('bad_stream');
        return next;
      } finally { clearTimeout(timer); }
    }

    try {
      iterator = makeSource(controller.signal)[Symbol.asyncIterator]();
      const header = Buffer.alloc(headerBytes);
      const tag = Buffer.alloc(tagBytes);
      let headerPos = 0, bodyPos = 0, tagPos = 0, chunks = 0;
      let body;
      while (true) {
        const next = await pull();
        if (next.done) {
          closed = true;
          break;
        }
        const value = next.value;
        if (++chunks > maxChunks || !(value instanceof Uint8Array) ||
            value.byteLength < 1 || value.byteLength > maxChunkBytes) throw fail('chunk_limit');
        let offset = 0;
        if (!body) {
          const n = Math.min(headerBytes - headerPos, value.length);
          header.set(value.subarray(0, n), headerPos);
          headerPos += n;
          offset = n;
          if (headerPos !== headerBytes) continue;
          const declared = header.readUInt32BE(1);
          if (header[0] !== 1 || !integer(declared, 5, maxBodyBytes)) throw fail('bad_header');
          body = allocateBody(declared); // Only after all fixed-header bounds pass.
          if (!Buffer.isBuffer(body) || body.length !== declared) throw fail('bad_allocator');
        }
        const remainingFrame = body.length - bodyPos + tagBytes - tagPos;
        if (value.length - offset > remainingFrame) throw fail('trailing_bytes');
        if (bodyPos < body.length) {
          const n = Math.min(body.length - bodyPos, value.length - offset);
          body.set(value.subarray(offset, offset + n), bodyPos);
          bodyPos += n;
          offset += n;
        }
        if (offset < value.length) {
          const tail = value.subarray(offset);
          tag.set(tail, tagPos);
          tagPos += tail.length;
        }
      }
      if (!body || bodyPos !== body.length || tagPos !== tagBytes) throw fail('truncated_frame');
      if (!timingSafeEqual(tag, frameTag(key, issuer, header, body))) throw fail('invalid_tag');

      const nonce = issuer + ':' + header.subarray(5).toString('hex');
      if (seen.has(nonce)) throw fail('replay');
      if (seen.size >= replayLimit) throw fail('replay_fence_full');
      seen.add(nonce); // Synchronous reserve, before any intake or decode.
      return await intake.record(issuer, body);
    } finally {
      if (!closed) {
        controller.abort();
        if (iterator) track(() => typeof iterator.return === 'function' ? iterator.return() : undefined);
      }
      // Do not admit unlimited new reads if a source ignores cancellation.
      // At most one unresolved read and one close are retained per slot.
      if (pending.size) {
        void Promise.allSettled([...pending]).then(() => { active--; });
      } else active--;
    }
  }
  return Object.freeze({ receive });
}
