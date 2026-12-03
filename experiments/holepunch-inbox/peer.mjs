import { mkdir } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { parseArgs } from 'node:util';
import Corestore from 'corestore';
import HypercoreStorage from 'hypercore-storage';
import Hyperswarm from 'hyperswarm';
import { Inbox, isKey } from './inbox.mjs';
import { noisePeer } from './noise-transport.mjs';
import { bootstrapAddress, diagnostic, emit, privateDht } from './transport.mjs';

async function main() {
  const { values } = parseArgs({
    options: {
      store: { type: 'string' },
      bootstrap: { type: 'string' },
      topic: { type: 'string' },
      transport: { type: 'string' },
    },
  });
  const bootstrap = bootstrapAddress(values.bootstrap);
  const topic = values.topic?.toLowerCase();
  if (!isKey(topic) || !values.store) throw new TypeError('require --store DIR and --topic 64hex');

  process.umask(0o077);
  await mkdir(values.store, { recursive: true, mode: 0o700 });
  // Wait for RocksDB's write-ahead log to sync before treating an append as
  // local or emitting a signed receipt. Use a pilot-specific child directory.
  const store = new Corestore(new HypercoreStorage(`${values.store}/ade-inbox-v1`, { sync: true }));
  let closeTransport;
  let remote;
  let timer;
  let fatalError;
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
  const stopReading = () => lines.close();
  process.once('SIGINT', stopReading);
  process.once('SIGTERM', stopReading);
  try {
    await store.ready();
    const keyPair = await store.createKeyPair('ade-inbox-swarm-identity-v1');
    const peerKey = keyPair.publicKey.toString('hex');
    const local = store.get({ name: 'ade-inbox-writer-v1', valueEncoding: 'json' });
    await local.ready();
    const inbox = new Inbox(local, peerKey, topic);
    await inbox.restore();

    let swarm;
    let connected = null;
    function accept(connection) {
      if (!remote || !inbox.pair || connection.remotePublicKey.toString('hex') !== inbox.pair.peerKey ||
          connected !== null) {
        connection.destroy();
        return;
      }
      connected = connection;
      connection.once('close', () => {
        if (connected === connection) connected = null;
      });
      // Share exactly the two enrolled feeds, not all cores in the store.
      local.replicate(connection);
      remote.replicate(connection);
    }

    async function openPair() {
      if (!inbox.pair || remote) return;
      remote = store.get({ key: Buffer.from(inbox.pair.feedKey, 'hex'), writable: false, allowFork: false });
      await remote.ready();
      remote.download({ start: 0, end: -1 });
      if (swarm) {
        swarm.join(Buffer.from(topic, 'hex'), {
          server: true,
          client: peerKey < inbox.pair.peerKey,
        });
        await swarm.listen();
        if (peerKey < inbox.pair.peerKey) swarm.joinPeer(Buffer.from(inbox.pair.peerKey, 'hex'));
      }
    }

    if (values.transport === 'loopback-noise') {
      await openPair();
      const fixture = await noisePeer({
        bootstrap, keyPair, peerKey,
        expectedPeer: () => remote && inbox.pair?.peerKey,
        onConnection: accept,
      });
      closeTransport = fixture.close;
    } else {
      const dht = privateDht(bootstrap, values.transport);
      swarm = new Hyperswarm({
        dht,
        keyPair,
        maxPeers: 1,
        maxClientConnections: 1,
        maxServerConnections: 1,
        firewall: key => key.toString('hex') !== inbox.pair?.peerKey,
      });
      closeTransport = () => swarm.destroy();
      swarm.on('connection', accept);
      await dht.fullyBootstrapped();
      if (dht.address().host !== '127.0.0.1') throw new Error('peer did not bind to loopback');
      await openPair();
    }
    await inbox.readRemote(remote);
    emit({ event: 'ready', peerKey, feedKey: inbox.feedKey });

    // A single queue owns all log writes. Readline commands and background
    // ingestion cannot race a recorded receipt or duplicate a message.
    let queue = Promise.resolve();
    function enqueue(work) {
      const next = queue.then(work);
      queue = next.catch(() => {});
      return next;
    }
    let tickQueued = false;
    timer = setInterval(() => {
      if (!remote || tickQueued || fatalError) return;
      tickQueued = true;
      enqueue(() => inbox.readRemote(remote)).catch(error => {
        fatalError = error;
        stopReading();
      }).finally(() => { tickQueued = false; });
    }, 75);

    for await (const line of lines) {
      const stopping = await enqueue(async () => {
        let requestId = null;
        try {
          const request = JSON.parse(line);
          if (request === null || typeof request !== 'object' || Array.isArray(request)) {
            throw new TypeError('expected a JSON request object');
          }
          if (Object.hasOwn(request, 'requestId')) requestId = request.requestId;
          await inbox.readRemote(remote);
          let result;
          switch (request.op) {
            case 'pair':
              await inbox.pin(
                typeof request.peerKey === 'string' ? request.peerKey.toLowerCase() : undefined,
                typeof request.feedKey === 'string' ? request.feedKey.toLowerCase() : undefined,
              );
              await openPair();
              break;
            case 'send':
              result = { status: await inbox.send(request.id, request.body) };
              break;
            case 'inbox':
              result = { messages: [...inbox.incoming.values()] };
              break;
            case 'outbox':
              result = { messages: [...inbox.outgoing.values()] };
              break;
            case 'processed':
              result = { status: await inbox.processed(request.id) };
              break;
            case 'stop':
              emit({ requestId, ok: true });
              return true;
            default:
              throw new TypeError('unknown operation');
          }
          emit({ requestId, ok: true, ...result });
        } catch (error) {
          emit({ requestId, ok: false, error: String(error?.message ?? error) });
        }
        return false;
      });
      if (stopping) break;
    }
    clearInterval(timer);
    await queue;
    if (fatalError) throw fatalError;
  } finally {
    clearInterval(timer);
    lines.close();
    try {
      if (closeTransport) await closeTransport();
    } finally {
      await store.close();
    }
  }
}

try {
  await main();
} catch (error) {
  diagnostic(error);
  process.exitCode = 1;
}
