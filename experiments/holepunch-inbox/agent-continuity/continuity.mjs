import { createHash, createPublicKey, randomBytes, verify as verifyEd25519 } from 'node:crypto';
import { checkedBody, id32, messageBytes, senderNamespace } from './message-envelope.mjs';

const schema = ['v', 'receiver', 'session', 'channel', 'agent', 'epoch', 'pin', 'nonce', 'issued', 'expires'];
const domain = Buffer.from('ade.agent-continuity.challenge.v1\0', 'ascii');
const challengeMs = 750;
const maxAgents = 16;
const maxSessions = 8;
const maxPending = 16;
const maxHistoricalKeys = 128;

const hex = (s, n) => typeof s === 'string' && s.length === n && /^[0-9a-f]+$/.test(s);
const integer = (n, min, max) => Number.isSafeInteger(n) && n >= min && n <= max;
const epoch = n => integer(n, 1, 0xffff_ffff);
const positiveClock = n => integer(n, 0, Number.MAX_SAFE_INTEGER - challengeMs);
const fail = code => Object.assign(new Error(code), { code });

function exactObject(o, keys) {
  return o !== null && typeof o === 'object' &&
    [null, Object.prototype].includes(Object.getPrototypeOf(o)) &&
    Reflect.ownKeys(o).length === keys.length && keys.every(k => {
      const d = Object.getOwnPropertyDescriptor(o, k);
      return d?.enumerable === true && 'value' in d;
    });
}

// Only small, typed ASCII values can reach this deterministic ordered encoding.
// Not general-purpose canonical JSON or a shared signing endpoint.
export function challengeBytes(o) {
  if (!exactObject(o, schema) || o.v !== 1 || !hex(o.receiver, 32) || !hex(o.session, 32) ||
      !hex(o.channel, 64) || !hex(o.agent, 32) || !epoch(o.epoch) ||
      !hex(o.pin, 64) || !hex(o.nonce, 64) || !positiveClock(o.issued) ||
      o.expires !== o.issued + challengeMs) throw fail('bad_challenge');
  return Buffer.concat([domain, Buffer.from(JSON.stringify(schema.map(k => o[k])), 'ascii')]);
}

function strictB64(s, bytes) {
  if (typeof s !== 'string' || s.length !== Math.ceil(bytes * 4 / 3) || !/^[A-Za-z0-9_-]+$/.test(s)) {
    throw fail('bad_encoding');
  }
  const decoded = Buffer.from(s, 'base64url');
  if (decoded.length !== bytes || decoded.toString('base64url') !== s) throw fail('bad_encoding');
  return decoded;
}

function publicPin(s) {
  const der = strictB64(s, 44);
  const key = createPublicKey({ key: der, format: 'der', type: 'spki' });
  if (key.asymmetricKeyType !== 'ed25519' || !key.export({ format: 'der', type: 'spki' }).equals(der)) {
    throw fail('bad_key');
  }
  return { key, pin: createHash('sha256').update(der).digest('hex') };
}

function pinView(p) {
  return Object.freeze({ agent: p.agent, label: p.label, epoch: p.epoch, pin: p.pin, status: p.status });
}

function claimView(p) {
  return Object.freeze({ agent: p.agent, epoch: p.epoch, pin: p.pin });
}

// Single-owner, in-memory fixture. The caller must keep both administrative
// capabilities private, connecting the broker only to an authenticated
// receiver-side transport adapter. These are not remote endpoints.
export function makeContinuityFixture({ receiver, domain: trustDomain, now = Date.now } = {}) {
  if (!hex(receiver, 32) || typeof now !== 'function' ||
      (trustDomain !== undefined && !id32(trustDomain))) throw fail('bad_receiver');
  const agents = new Map();
  const seenKeys = new Set();
  const sessions = new Map();
  const pending = new Map();
  const accepted = new Map();

  function current(agent) {
    if (!hex(agent, 32)) throw fail('unknown_agent');
    const p = agents.get(agent);
    if (!p || p.status !== 'active') throw fail('unknown_agent');
    return p;
  }

  function remember(k) {
    if (seenKeys.has(k.pin)) throw fail('key_already_enrolled');
    if (seenKeys.size >= maxHistoricalKeys) throw fail('key_history_full');
    seenKeys.add(k.pin); // retired/revoked keys cannot be enrolled as another agent
  }

  function dropAgentClaims(agent) {
    accepted.delete(agent);
    for (const [nonce, p] of pending) if (p.challenge.agent === agent) pending.delete(nonce);
  }

  function verifyOwnerPrecondition(p, expectedEpoch, expectedPin) {
    if (p.epoch !== expectedEpoch || p.pin !== expectedPin) throw fail('stale_owner_decision');
  }

  const owner = Object.freeze({
    enroll({ agent, label, publicKey }) {
      if (!hex(agent, 32) || typeof label !== 'string' || !/^[ -~]{1,64}$/.test(label)) {
        throw fail('bad_enrollment');
      }
      if (agents.has(agent)) throw fail('agent_already_known');
      if (agents.size >= maxAgents) throw fail('registry_full');
      const k = publicPin(publicKey);
      remember(k);
      const p = { ...k, agent, label, epoch: 1, status: 'active' };
      agents.set(agent, p);
      return pinView(p);
    },
    rotate({ agent, expectedEpoch, expectedPin, replacementPublicKey }) {
      const old = current(agent);
      verifyOwnerPrecondition(old, expectedEpoch, expectedPin);
      if (!epoch(old.epoch + 1)) throw fail('epoch_exhausted');
      const k = publicPin(replacementPublicKey);
      remember(k);
      dropAgentClaims(agent);
      const p = { ...old, ...k, epoch: old.epoch + 1 };
      agents.set(agent, p);
      return pinView(p);
    },
    revoke({ agent, expectedEpoch, expectedPin }) {
      const old = current(agent);
      verifyOwnerPrecondition(old, expectedEpoch, expectedPin);
      dropAgentClaims(agent);
      const p = { ...old, status: 'revoked' };
      agents.set(agent, p);
      return pinView(p);
    },
  });

  function liveSession(h) {
    const session = sessions.get(h);
    if (!session) throw fail('unknown_session');
    return session;
  }

  function timestamp() {
    const t = now();
    if (!positiveClock(t)) throw fail('clock_invalid');
    return t;
  }

  const broker = Object.freeze({
    openSession(channel) {
      // In a deployment this digest must come from the authenticated transport,
      // never from a peer or model JSON supplied to the proof endpoint.
      if (!hex(channel, 64)) throw fail('bad_channel_binding');
      if (sessions.size >= maxSessions) throw fail('sessions_full');
      if ([...sessions.values()].some(s => s.channel === channel)) throw fail('channel_already_open');
      const handle = Object.freeze(Object.create(null));
      sessions.set(handle, { channel, id: randomBytes(16).toString('hex') });
      return handle;
    },
    closeSession(handle) {
      if (!sessions.delete(handle)) return false;
      for (const [nonce, p] of pending) if (p.handle === handle) pending.delete(nonce);
      for (const [agent, a] of accepted) if (a.handle === handle) accepted.delete(agent);
      return true;
    },
    issue(handle, agent) {
      const s = liveSession(handle);
      const p = current(agent);
      const t = timestamp();
      for (const [nonce, old] of pending) {
        if (t >= old.challenge.expires) pending.delete(nonce);
      }
      if ([...pending.values()].some(x => x.handle === handle && x.challenge.agent === agent)) {
        throw fail('challenge_pending');
      }
      if (pending.size >= maxPending) throw fail('pending_full');
      let nonce;
      do { nonce = randomBytes(32).toString('hex'); } while (pending.has(nonce));
      const challenge = Object.freeze({ v: 1, receiver, session: s.id, channel: s.channel,
        agent, epoch: p.epoch, pin: p.pin, nonce, issued: t, expires: t + challengeMs });
      pending.set(nonce, { challenge, handle });
      return challenge;
    },
    verify(handle, proof) {
      liveSession(handle);
      if (!exactObject(proof, ['nonce', 'signature']) || !hex(proof.nonce, 64)) throw fail('bad_proof');
      const slot = pending.get(proof.nonce);
      if (!slot || slot.handle !== handle) throw fail('no_matching_challenge');
      // Consume an identified challenge before checking crypto. Another session
      // could not use or consume it. Invalid attempts require a new issue.
      pending.delete(proof.nonce);
      const ch = slot.challenge;
      const t = timestamp();
      if (t < ch.issued || t >= ch.expires) throw fail('expired_challenge');
      const p = current(ch.agent);
      if (p.pin !== ch.pin || p.epoch !== ch.epoch) throw fail('pin_changed');
      const signature = strictB64(proof.signature, 64);
      if (!verifyEd25519(null, challengeBytes(ch), p.key, signature)) throw fail('wrong_proof');
      // Admit only one current proven session per agent. A shared Noise host
      // or an unrelated verified agent cannot displace this proof.
      const prior = accepted.get(ch.agent);
      if (prior && prior.handle !== handle) throw fail('agent_session_active');
      accepted.set(ch.agent, { handle, claim: claimView(p), proof: ch.nonce });
      return claimView(p);
    },
    verified(handle, agent) {
      liveSession(handle);
      const known = accepted.get(agent);
      return known?.handle === handle ? known.claim : null;
    },
    createMessageIngress({ domain, recipient, quarantine }) {
      if (!id32(domain) || domain !== trustDomain ||
          !id32(recipient) || typeof quarantine?.record !== 'function') {
        throw fail('invalid_message_ingress');
      }
      // This closure is part of the trusted broker, not a remote method.
      return Object.freeze({
        async receive(handle, { header, signature, body }) {
          const session = liveSession(handle);
          const bytes = messageBytes(header);
          const proven = accepted.get(header.agent);
          if (!proven || proven.handle !== handle) throw fail('agent_not_proven');
          const { claim, proof } = proven;
          if (header.domain !== domain || header.receiver !== receiver ||
              header.recipient !== recipient || header.session !== session.id ||
              header.channel !== session.channel || header.proof !== proof) {
            throw fail('wrong_message_context');
          }
          const p = current(claim.agent);
          if (header.epoch !== claim.epoch || header.pin !== claim.pin ||
              p.epoch !== claim.epoch || p.pin !== claim.pin) throw fail('message_pin_changed');
          const signed = strictB64(signature, 64);
          if (!verifyEd25519(null, bytes, p.key, signed)) throw fail('wrong_message_signature');
          // Only a bounded payload under the verified signature can reach the
          // decoder and then the fsync/dedupe quarantine.
          const exact = checkedBody(body, header);
          const scope = senderNamespace(domain, receiver, recipient, claim.agent);
          return quarantine.record(scope, exact);
        },
      });
    },
  });
  return Object.freeze({ owner, broker });
}
