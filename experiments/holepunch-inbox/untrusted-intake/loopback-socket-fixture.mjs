import net from 'node:net';
import { once } from 'node:events';
import { createFrameSeam } from './authenticated-frame.mjs';

const wireHeaderBytes = 21; // match the additive v1 frame seam
const abortError = () => Object.assign(new Error('socket_aborted'), { code: 'socket_aborted' });
const closeError = () => Object.assign(new Error('socket_closed'), { code: 'socket_closed' });

function waitReadable(socket, signal) {
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      signal.removeEventListener('abort', aborted);
      for (const event of ['readable', 'end', 'close']) socket.off(event, ready);
    };
    const ready = () => { cleanup(); resolve(); };
    const aborted = () => { cleanup(); reject(abortError()); };
    if (signal.aborted) { aborted(); return; }
    signal.addEventListener('abort', aborted, { once: true });
    for (const event of ['readable', 'end', 'close']) socket.once(event, ready);
    if (socket.readableLength || socket.readableEnded || socket.destroyed) ready();
    else socket.read(0);
  });
}

// Disposable fixture only. Binding is fixed, not configurable.
export async function startLoopbackFixture({
  registry, issuer, intake, beforePull, allocateBody,
  maxSockets = 2, highWaterMark = 1024, maxChunkBytes = 256,
  maxBodyBytes = 4096, maxChunks = 512, readMs = 75, totalMs = 300,
}) {
  if (!Number.isSafeInteger(maxSockets) || maxSockets < 1 || maxSockets > 16 ||
      !Number.isSafeInteger(highWaterMark) || highWaterMark < 1 || highWaterMark > 65536) {
    throw new Error('Invalid fixture limit');
  }
  const seam = createFrameSeam({ registry, intake, maxConcurrent: maxSockets,
    maxChunkBytes, maxBodyBytes, maxChunks, readMs, totalMs, allocateBody });
  const sockets = new Set(), tasks = new Set();
  const metrics = { accepted: 0, dropped: 0, peakSockets: 0, appReadBytes: 0, appMaxChunk: 0,
    bufferedPeak: 0, nodeBytesReadPeak: 0, replies: Object.create(null) };
  const safeStatus = /^(recorded|bad_header|invalid_tag|read_timeout|truncated_frame|trailing_bytes|chunk_limit|replay|replay_fence_full|socket_aborted|socket_closed|busy)$/;
  const server = net.createServer({ allowHalfOpen: true, pauseOnConnect: true, highWaterMark }, socket => {
    // Native maxConnections is the first limit; this second check counts
    // only sockets actually owned by this fixture.
    if (sockets.size >= maxSockets) { metrics.dropped++; socket.destroy(); return; }
    sockets.add(socket);
    metrics.accepted++;
    metrics.peakSockets = Math.max(metrics.peakSockets, sockets.size);
    socket.once('close', () => sockets.delete(socket));
    socket.on('error', () => socket.destroy()); // Never expose endpoint or error text.
    const sample = () => {
      metrics.bufferedPeak = Math.max(metrics.bufferedPeak, socket.readableLength);
      metrics.nodeBytesReadPeak = Math.max(metrics.nodeBytesReadPeak, socket.bytesRead);
    };
    // Readable mode pulls at the Node high-water strategy, but the adapter
    // deliberately never subscribes to flowing-mode 'data' callbacks.
    socket.on('readable', sample);
    const task = (async () => {
      let status;
      try {
        const rec = await seam.receive(issuer, async function* (signal) {
          if (beforePull) {
            socket.read(0);
            await beforePull(signal); // cooperative test gate, not a network hook
          }
          let headerRemaining = wireHeaderBytes;
          while (true) {
            if (signal.aborted) throw abortError();
            sample();
            const n = Math.min(socket.readableLength, maxChunkBytes, headerRemaining || maxChunkBytes);
            if (n > 0) {
              const chunk = socket.read(n);
              if (chunk) {
                headerRemaining = Math.max(0, headerRemaining - chunk.length);
                metrics.appReadBytes += chunk.length;
                metrics.appMaxChunk = Math.max(metrics.appMaxChunk, chunk.length);
                yield chunk;
                continue;
              }
            }
            if (socket.readableEnded) return;
            if (socket.destroyed) throw closeError();
            await waitReadable(socket, signal);
          }
        });
        status = rec?.state === 'recorded' ? 'recorded' : 'rejected';
      } catch (error) {
        status = safeStatus.test(error?.code ?? '') ? error.code : 'rejected';
      }
      metrics.replies[status] = (metrics.replies[status] ?? 0) + 1;
      if (!socket.destroyed) socket.end(status + '\n', () => socket.destroy());
    })();
    tasks.add(task);
    task.then(() => tasks.delete(task), () => tasks.delete(task));
  });
  server.maxConnections = maxSockets; // non-cluster loopback fixture
  server.on('drop', () => { metrics.dropped++; });
  server.listen({ host: '127.0.0.1', port: 0, backlog: maxSockets });
  await once(server, 'listening');
  let shutdown;
  return {
    port: server.address().port,
    metrics,
    counts: () => ({ sockets: sockets.size, tasks: tasks.size }),
    close() {
      if (shutdown) return shutdown;
      const closed = new Promise((resolve, reject) => {
        server.close(err => err ? reject(err) : resolve());
      });
      for (const socket of sockets) socket.destroy();
      shutdown = Promise.all([closed, Promise.allSettled([...tasks])]);
      return shutdown;
    },
  };
}
