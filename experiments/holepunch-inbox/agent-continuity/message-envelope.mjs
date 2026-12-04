import { createHash } from 'node:crypto';
import { decodeFrame } from '../untrusted-intake/intake.mjs';

export const maxMessageBody = 8192;
const schema = ['v', 'domain', 'receiver', 'recipient', 'session', 'channel', 'proof',
  'agent', 'epoch', 'pin', 'id', 'digest'];
const domainSeparator = Buffer.from('ade.agent-continuity.message.v1\0', 'ascii');

const fail = code => Object.assign(new Error(code), { code });
export const id32 = s => typeof s === 'string' && /^[0-9a-f]{32}$/.test(s);
const digest64 = s => typeof s === 'string' && /^[0-9a-f]{64}$/.test(s);
const messageId = s => typeof s === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(s);
const epoch = n => Number.isSafeInteger(n) && n >= 1 && n <= 0xffff_ffff;

function exactObject(o) {
  return o !== null && typeof o === 'object' &&
    [null, Object.prototype].includes(Object.getPrototypeOf(o)) &&
    Reflect.ownKeys(o).length === schema.length && schema.every(k => {
      const d = Object.getOwnPropertyDescriptor(o, k);
      return d?.enumerable === true && 'value' in d;
    });
}

// Narrow canonical encoding. Its signature cannot substitute for a
// challenge proof, a signed Ref, an authorization, or a tool request.
export function messageBytes(o) {
  if (!exactObject(o) || o.v !== 1 || !id32(o.domain) || !id32(o.receiver) ||
      !id32(o.recipient) || !id32(o.session) || !digest64(o.channel) ||
      !digest64(o.proof) || !id32(o.agent) || !epoch(o.epoch) ||
      !digest64(o.pin) || !messageId(o.id) || !digest64(o.digest)) {
    throw fail('invalid_message_header');
  }
  return Buffer.concat([domainSeparator, Buffer.from(JSON.stringify(schema.map(k => o[k])), 'ascii')]);
}

export function digestBody(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

export function checkedBody(bytes, header) {
  if (!Buffer.isBuffer(bytes) || bytes.length < 5 || bytes.length > maxMessageBody + 4) {
    throw fail('invalid_message_body');
  }
  // A copy fixes exactly what is hashed, parsed and delivered to the caller.
  const body = Buffer.from(bytes);
  if (digestBody(body) !== header.digest) throw fail('bad_body_digest');
  if (decodeFrame(body, maxMessageBody).id !== header.id) throw fail('message_id_mismatch');
  return body;
}

// Stable across sessions and key rotation. Domain/receiver/recipient scopes
// prevent unrelated pins using the same application ID from aliasing.
export function senderNamespace(domain, receiver, recipient, verifiedAgent) {
  return createHash('sha256').update('ade.inbox.sender.v1\0', 'ascii')
    .update(JSON.stringify([domain, receiver, recipient, verifiedAgent]), 'ascii').digest('hex');
}
