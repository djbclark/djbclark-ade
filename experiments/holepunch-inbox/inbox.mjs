import { createHash } from 'node:crypto';

export const isKey = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
export const isId = value => typeof value === 'string' && value.length > 0 && Buffer.byteLength(value) <= 128;
export const isBody = value => typeof value === 'string' && Buffer.byteLength(value) <= 16_384;
const version = 1;
const decoder = new TextDecoder('utf-8', { fatal: true });

// Hash the canonical JSON string, so distinct JS strings (including lone
// surrogates) do not collapse to the same UTF-8 replacement character.
function digest(body) {
  return createHash('sha256').update(JSON.stringify(body)).digest('hex');
}

function exactFields(value, fields) {
  return Object.keys(value).length === fields.length && fields.every(key => Object.hasOwn(value, key));
}

function validRow(row) {
  if (row === null || typeof row !== 'object' || Array.isArray(row) || row.v !== version) return false;
  switch (row.type) {
    case 'pair':
      return exactFields(row, ['v', 'type', 'peerKey', 'feedKey', 'topic']) &&
        isKey(row.peerKey) && isKey(row.feedKey) && isKey(row.topic);
    case 'message':
      return exactFields(row, ['v', 'type', 'to', 'id', 'body']) &&
        isKey(row.to) && isId(row.id) && isBody(row.body);
    case 'recorded':
    case 'processed':
      return exactFields(row, ['v', 'type', 'to', 'id', 'digest']) &&
        isKey(row.to) && isId(row.id) && isKey(row.digest);
    default:
      return false;
  }
}

export class Inbox {
  constructor(local, peerKey, topic) {
    this.local = local;
    this.peerKey = peerKey;
    this.feedKey = local.key.toString('hex');
    this.topic = topic;
    this.pair = null;
    this.outgoing = new Map();
    this.incoming = new Map();
    this.localReceipts = new Map();
    this.remoteOffset = 0;
    this.remotePairProven = false;
  }

  async restore() {
    for (let index = 0; index < this.local.length; index++) {
      this.applyLocal(await this.local.get(index, { wait: false }));
    }
  }

  async append(fields) {
    const row = { v: version, ...fields };
    if (!validRow(row)) throw new Error('invalid local fixture row');
    await this.local.append(row);
    this.applyLocal(row);
  }

  applyLocal(row) {
    if (!validRow(row)) throw new Error('invalid local log row');
    if (row.type === 'pair') {
      if (this.pair || row.topic !== this.topic || row.peerKey === this.peerKey || row.feedKey === this.feedKey) {
        throw new Error('store already paired or bound to a different topic');
      }
      this.pair = { peerKey: row.peerKey, feedKey: row.feedKey };
      return;
    }
    if (!this.pair || row.to !== this.pair.feedKey) throw new Error('local row targets a different feed');
    if (row.type === 'message') {
      if (this.outgoing.has(row.id)) throw new Error('duplicate local message row');
      this.outgoing.set(row.id, { id: row.id, body: row.body, status: 'local' });
      return;
    }
    const prior = this.localReceipts.get(row.id);
    if ((row.type === 'recorded' && prior) ||
        (row.type === 'processed' && (prior?.status !== 'recorded' || prior.digest !== row.digest))) {
      throw new Error('invalid local receipt sequence');
    }
    this.localReceipts.set(row.id, { digest: row.digest, status: row.type });
    const message = this.incoming.get(row.id);
    if (message) message.status = row.type;
  }

  async pin(peerKey, feedKey) {
    if (!isKey(peerKey) || !isKey(feedKey) || peerKey === this.peerKey || feedKey === this.feedKey) {
      throw new TypeError('invalid remote peer or feed key');
    }
    if (this.pair) {
      if (this.pair.peerKey !== peerKey || this.pair.feedKey !== feedKey) {
        throw new Error('this store is already paired to a different peer');
      }
      return;
    }
    await this.append({ type: 'pair', peerKey, feedKey, topic: this.topic });
  }

  async send(id, body) {
    if (!isId(id) || !isBody(body)) throw new TypeError('invalid message id or body');
    if (!this.pair) throw new Error('pair before sending');
    const previous = this.outgoing.get(id);
    if (previous) {
      if (previous.body !== body) throw new Error('message id already has a different body');
      return previous.status;
    }
    await this.append({ type: 'message', to: this.pair.feedKey, id, body });
    return 'local';
  }

  async processed(id) {
    if (!isId(id)) throw new TypeError('invalid message id');
    const message = this.incoming.get(id);
    if (!message) throw new Error('message not found in inbox');
    if (message.status !== 'processed') {
      await this.append({ type: 'processed', to: this.pair.feedKey, id, digest: digest(message.body) });
    }
    return 'processed';
  }

  async readRemote(remote) {
    if (!remote) return;
    while (this.remoteOffset < remote.length) {
      const index = this.remoteOffset;
      // Hypercore verifies this block against the expected pinned writer key.
      const block = await remote.get(index, { wait: false });
      if (block === null) return;
      let row;
      try { row = JSON.parse(decoder.decode(block)); } catch { /* Not a fixture row. */ }
      if (index === 0) {
        this.remotePairProven = validRow(row) && row.type === 'pair' &&
          row.peerKey === this.peerKey && row.feedKey === this.feedKey && row.topic === this.topic;
      } else if (this.remotePairProven && validRow(row) && row.to === this.feedKey) {
        if (row.type === 'message') {
          await this.ingestMessage(row);
        } else if (row.type === 'recorded' || row.type === 'processed') {
          const message = this.outgoing.get(row.id);
          if (message && digest(message.body) === row.digest) {
            if (row.type === 'recorded' && message.status === 'local') message.status = 'recorded';
            if (row.type === 'processed' && message.status === 'recorded') message.status = 'processed';
          }
        }
      }
      this.remoteOffset++;
    }
  }

  async ingestMessage(row) {
    if (this.incoming.has(row.id)) return;
    const hash = digest(row.body);
    const prior = this.localReceipts.get(row.id);
    if (prior && prior.digest !== hash) return;
    if (!prior) {
      // Record before making the message observable in the CLI inbox. The
      // signed append doubles as the acknowledgement replicated to the sender.
      await this.append({ type: 'recorded', to: this.pair.feedKey, id: row.id, digest: hash });
    }
    this.incoming.set(row.id, { id: row.id, body: row.body, status: prior?.status ?? 'recorded' });
  }
}
