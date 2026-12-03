import { once } from 'node:events';
import { createConnection, createServer } from 'node:net';
import SecretStream from '@hyperswarm/secret-stream';
import { isKey } from './inbox.mjs';

const HOST = '127.0.0.1';
const isPort = value => Number.isInteger(value) && value > 0 && value <= 65_535;

async function listen(server) {
  const ready = once(server, 'listening');
  server.listen(0, HOST);
  await ready;
  return server.address().port;
}

function trackedServer(accept) {
  const sockets = new Set();
  const server = createServer({ allowHalfOpen: true }, socket => {
    sockets.add(socket);
    socket.on('error', () => {});
    socket.once('close', () => sockets.delete(socket));
    accept(socket);
  });
  server.maxConnections = 16;
  return {
    server,
    close() {
      for (const socket of sockets) socket.destroy();
      return new Promise((resolve, reject) => {
        server.close(error => error && error.code !== 'ERR_SERVER_NOT_RUNNING' ? reject(error) : resolve());
      });
    },
  };
}

// This fixture rendezvous stores only public identity-to-loopback-port hints.
// It does not relay feed bytes, approve peers, or attest to a registration.
export async function noiseBootstrap() {
  const ports = new Map();
  const listener = trackedServer(socket => {
    socket.setTimeout(1_000, () => socket.destroy());
    let input = '';
    socket.setEncoding('utf8');
    socket.on('data', chunk => {
      input += chunk;
      if (input.length > 256) return socket.destroy();
      if (!input.endsWith('\n')) return;
      try {
        const row = JSON.parse(input);
        if (!isKey(row.key)) return socket.destroy();
        if (row.op === 'register' && isPort(row.port)) {
          if (!ports.has(row.key) && ports.size >= 32) return socket.destroy();
          ports.set(row.key, row.port);
          socket.end('{}\n');
        } else if (row.op === 'lookup') {
          socket.end(JSON.stringify({ port: ports.get(row.key) ?? null }) + '\n');
        } else {
          socket.destroy();
        }
      } catch {
        socket.destroy();
      }
    });
  });
  const port = await listen(listener.server);
  return { address: `${HOST}:${port}`, close: listener.close };
}

function rpc(address, row) {
  return new Promise((resolve, reject) => {
    const socket = createConnection({ host: HOST, port: address.port });
    let input = '';
    socket.setEncoding('utf8');
    socket.setTimeout(1_000, () => socket.destroy(new Error('fixture rendezvous timed out')));
    socket.once('error', reject);
    socket.once('connect', () => socket.end(JSON.stringify(row) + '\n'));
    socket.on('data', chunk => {
      input += chunk;
      if (input.length > 256) socket.destroy(new Error('invalid rendezvous response'));
    });
    socket.once('end', () => {
      try { resolve(JSON.parse(input)); } catch (error) { reject(error); }
    });
  });
}

export async function noisePeer({ bootstrap, keyPair, peerKey, expectedPeer, onConnection }) {
  let active = null;
  let outbound = null;
  let closed = false;
  const streams = new Set();

  function negotiate(socket, initiator) {
    const expected = expectedPeer();
    if (!expected || closed || active) {
      socket.destroy();
      return;
    }
    const pin = Buffer.from(expected, 'hex');
    const stream = new SecretStream(initiator, socket, {
      keyPair,
      ...(initiator ? { remotePublicKey: pin } : {}),
      enableSend: false,
    });
    streams.add(stream);
    stream.on('error', () => {});
    stream.setTimeout(2_000);
    stream.once('close', () => {
      streams.delete(stream);
      if (stream === active) active = null;
      if (stream === outbound) outbound = null;
    });
    stream.once('connect', () => {
      if (closed || active || stream.remotePublicKey?.toString('hex') !== expectedPeer()) {
        stream.destroy();
        return;
      }
      stream.setTimeout(0);
      active = stream;
      onConnection(stream);
    });
    return stream;
  }

  const listener = trackedServer(socket => negotiate(socket, false));
  const port = await listen(listener.server);
  try {
    await rpc(bootstrap, { op: 'register', key: peerKey, port });
  } catch (error) {
    await listener.close();
    throw error;
  }

  let looking = false;
  async function discover() {
    const expected = expectedPeer();
    if (!expected || peerKey >= expected || active || outbound || looking || closed) return;
    looking = true;
    try {
      const { port: remotePort } = await rpc(bootstrap, { op: 'lookup', key: expected });
      if (!closed && isPort(remotePort) && remotePort !== port && !active) {
        const socket = createConnection({ host: HOST, port: remotePort });
        outbound = negotiate(socket, true);
      }
    } catch {
      // A peer or the fixture rendezvous may be offline; keep the local spool.
    } finally {
      looking = false;
    }
  }
  const discoverTimer = setInterval(discover, 150);
  return {
    async close() {
      closed = true;
      clearInterval(discoverTimer);
      for (const stream of streams) stream.destroy();
      await listener.close();
    },
  };
}
