import { createHash, createPublicKey, randomBytes, verify as verifyEd25519 } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { makeContinuityFixture } from './continuity.mjs';

const maxEvents = 128;
const freshnessMs = 500;
const localLeaseMs = 1000;
export const genesisDigest = '0'.repeat(64);
const actFields = ['v', 'receiver', 'domain', 'seq', 'previous', 'action', 'agent',
  'label', 'expectedEpoch', 'expectedPin', 'replacementKey'];
const headFields = ['v', 'receiver', 'domain', 'nonce', 'seq', 'digest'];
const n = (v, min, max) => Number.isSafeInteger(v) && v >= min && v <= max;
const hex = (s, len) => typeof s === 'string' && s.length === len && /^[0-9a-f]+$/.test(s);
const fail = code => Object.assign(new Error(code), { code });

function exact(o, keys) {
  return o !== null && typeof o === 'object' &&
    [null, Object.prototype].includes(Object.getPrototypeOf(o)) &&
    Reflect.ownKeys(o).length === keys.length && keys.every(k => {
      const d = Object.getOwnPropertyDescriptor(o, k);
      return d?.enumerable === true && 'value' in d;
    });
}

function canonical(prefix, o, fields) {
  return Buffer.concat([Buffer.from(prefix + '\0', 'ascii'),
    Buffer.from(JSON.stringify(fields.map(k => o[k])), 'ascii')]);
}

function decode(s, bytes) {
  if (typeof s !== 'string' || s.length !== Math.ceil(bytes * 4 / 3) || !/^[A-Za-z0-9_-]+$/.test(s)) {
    throw fail('invalid_encoding');
  }
  const b = Buffer.from(s, 'base64url');
  if (b.length !== bytes || b.toString('base64url') !== s) throw fail('invalid_encoding');
  return b;
}

function ownerKey(encoded) {
  const raw = decode(encoded, 44);
  const key = createPublicKey({ key: raw, type: 'spki', format: 'der' });
  if (key.asymmetricKeyType !== 'ed25519' || !raw.equals(key.export({ type: 'spki', format: 'der' }))) {
    throw fail('invalid_owner_key');
  }
  return { key, pin: createHash('sha256').update(raw).digest('hex') };
}

export function ownerEventBytes(o) {
  if (!exact(o, actFields) || o.v !== 1 || !hex(o.receiver, 32) || !hex(o.domain, 32) ||
      !n(o.seq, 1, maxEvents) || !hex(o.previous, 64) || !hex(o.agent, 32)) {
    throw fail('invalid_owner_event');
  }
  if (o.action === 'enroll') {
    if (typeof o.label !== 'string' || !/^[ -~]{1,64}$/.test(o.label) ||
        o.expectedEpoch !== null || o.expectedPin !== null) {
      throw fail('invalid_owner_event');
    }
    decode(o.replacementKey, 44);
  } else if (o.action === 'rotate' || o.action === 'revoke') {
    if (o.label !== null || !n(o.expectedEpoch, 1, 0xffff_ffff) || !hex(o.expectedPin, 64)) {
      throw fail('invalid_owner_event');
    }
    if (o.action === 'rotate') decode(o.replacementKey, 44);
    else if (o.replacementKey !== null) throw fail('invalid_owner_event');
  } else throw fail('invalid_owner_event');
  return canonical('ade.owner-registry.change.v1', o, actFields);
}

export function signedEventDigest(event, signature) {
  return createHash('sha256').update(ownerEventBytes(event)).update(decode(signature, 64)).digest('hex');
}

export function currentHeadBytes(o) {
  if (!exact(o, headFields) || o.v !== 1 || !hex(o.receiver, 32) || !hex(o.domain, 32) ||
      !hex(o.nonce, 64) || !n(o.seq, 0, maxEvents) || !hex(o.digest, 64)) {
    throw fail('invalid_current_head');
  }
  return canonical('ade.owner-registry.current-head.v1', o, headFields);
}

function ownedDirectory(dir) {
  if (typeof dir !== 'string') throw fail('bad_registry_directory');
  const st = fs.lstatSync(dir);
  if (!st.isDirectory() || (st.mode & 0o077) || (process.getuid && st.uid !== process.getuid())) {
    throw fail('bad_registry_directory');
  }
}

function recordCopy(o) {
  return { event: { ...o.event }, signature: o.signature };
}

function project(rows, config, trusted) {
  const fixture = makeContinuityFixture(config);
  const pins = new Map();
  let seq = 0;
  let tip = genesisDigest;
  for (const { event: e, signature, digest } of rows) {
    if (e.receiver !== config.receiver || e.domain !== config.domain || e.seq !== seq + 1 || e.previous !== tip) {
      throw fail('owner_chain_discontinuous');
    }
    if (!verifyEd25519(null, ownerEventBytes(e), trusted, decode(signature, 64))) {
      throw fail('owner_signature_failed');
    }
    const actual = signedEventDigest(e, signature);
    if (digest !== undefined && digest !== actual) throw fail('owner_chain_discontinuous');
    let p;
    if (e.action === 'enroll') p = fixture.owner.enroll({
      agent: e.agent, label: e.label, publicKey: e.replacementKey,
    });
    else if (e.action === 'rotate') p = fixture.owner.rotate({
      agent: e.agent, expectedEpoch: e.expectedEpoch, expectedPin: e.expectedPin, replacementPublicKey: e.replacementKey,
    });
    else p = fixture.owner.revoke({ agent: e.agent, expectedEpoch: e.expectedEpoch, expectedPin: e.expectedPin });
    pins.set(e.agent, p);
    seq++;
    tip = actual;
  }
  return { seq, digest: tip, pins: [...pins.values()].sort((a, b) => a.agent.localeCompare(b.agent)), broker: fixture.broker };
}

function readFreshness(fetchCurrent, request) {
  let timer;
  const controller = new AbortController();
  const source = Promise.resolve().then(() => fetchCurrent(request, controller.signal));
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => { controller.abort(); reject(fail('freshness_unavailable')); }, freshnessMs);
  });
  return Promise.race([source, timeout]).finally(() => clearTimeout(timer));
}

const reasons = new Set(['freshness_unavailable', 'snapshot_rollback', 'snapshot_conflict', 'freshness_proof_failed',
  'owner_signature_failed', 'owner_chain_discontinuous', 'stale_owner_decision']);

export function openDurableOwnerRegistry({ directory, receiver, domain, authorityPublicKey, initialize = false,
  monotonicNow = () => performance.now(), challengeNow = Date.now } = {}) {
  if (!hex(receiver, 32) || !hex(domain, 32) || typeof monotonicNow !== 'function' ||
      typeof challengeNow !== 'function') throw fail('bad_registry_config');
  ownedDirectory(directory);
  const file = path.resolve(directory, 'owners.sqlite');
  const trusted = ownerKey(authorityPublicKey);
  if (initialize) {
    // Spread no write authority: initialization only creates a previously
    // absent private scratch file; it never resets an existing ledger.
    const fd = fs.openSync(file, 'wx', 0o600);
    fs.closeSync(fd);
  }
  const st = fs.lstatSync(file);
  if (!st.isFile() || (st.mode & 0o077) || (process.getuid && st.uid !== process.getuid())) {
    throw fail('bad_registry_database');
  }
  const db = new DatabaseSync(file);
  const config = { receiver, domain, now: challengeNow };
  let closed = false;
  let generation = 0;
  let active = null;

  try {
    db.exec('PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA busy_timeout=500;');
    if (initialize) {
      db.exec(`
        BEGIN IMMEDIATE;
        CREATE TABLE meta (
          singleton INTEGER PRIMARY KEY CHECK(singleton=1), v INTEGER NOT NULL CHECK(v=1),
          receiver TEXT NOT NULL, domain TEXT NOT NULL, owner_pin TEXT NOT NULL,
          seq INTEGER NOT NULL CHECK(seq BETWEEN 0 AND 128), digest TEXT NOT NULL
        ) STRICT;
        CREATE TABLE changes (
          seq INTEGER PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
          event TEXT NOT NULL, signature TEXT NOT NULL
        ) STRICT;
        CREATE TABLE pins (
          agent TEXT PRIMARY KEY, label TEXT NOT NULL, epoch INTEGER NOT NULL,
          pin TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('active','revoked'))
        ) STRICT;
      `);
      db.prepare('INSERT INTO meta VALUES(1,1,?,?,?,?,?)').run(receiver, domain, trusted.pin, 0, genesisDigest);
      db.exec('COMMIT');
      const fd = fs.openSync(directory, 'r');
      try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
    }
    assertBinding();
  } catch (error) {
    db.close();
    throw error;
  }

  function assertBinding() {
    const m = db.prepare('SELECT * FROM meta WHERE singleton=1').get();
    if (!m || m.v !== 1 || m.receiver !== receiver || m.domain !== domain || m.owner_pin !== trusted.pin ||
        !n(m.seq, 0, maxEvents) || !hex(m.digest, 64)) throw fail('registry_binding_failed');
    return m;
  }

  function applyCurrent(request, packet) {
    if (!exact(packet, ['head', 'signature', 'changes']) || !Array.isArray(packet.changes) ||
        packet.changes.length > maxEvents) throw fail('freshness_proof_failed');
    const { head, signature } = packet;
    if (head.receiver !== receiver || head.domain !== domain || head.nonce !== request.nonce ||
        !verifyEd25519(null, currentHeadBytes(head), trusted.key, decode(signature, 64))) {
      throw fail('freshness_proof_failed');
    }
    db.exec('BEGIN IMMEDIATE;');
    try {
      const local = assertBinding();
      if (head.seq < local.seq) throw fail('snapshot_rollback');
      if (local.seq !== request.seq || local.digest !== request.digest ||
          (head.seq === local.seq && head.digest !== local.digest)) throw fail('snapshot_conflict');
      if (packet.changes.length !== head.seq - local.seq) throw fail('owner_chain_discontinuous');
      const prior = db.prepare('SELECT seq, digest, event, signature FROM changes ORDER BY seq LIMIT 129').all()
        .map(row => {
          const event = JSON.parse(row.event);
          if (row.seq !== event.seq) throw fail('registry_binding_failed');
          return { ...row, event };
        });
      const old = project(prior, config, trusted.key);
      const expectedPins = db.prepare('SELECT agent,label,epoch,pin,status FROM pins ORDER BY agent').all();
      if (old.seq !== local.seq || old.digest !== local.digest ||
          JSON.stringify(old.pins) !== JSON.stringify(expectedPins)) throw fail('registry_binding_failed');
      const incoming = packet.changes.map(row => {
        if (!exact(row, ['event', 'signature']) || !exact(row.event, actFields)) throw fail('invalid_owner_event');
        return recordCopy(row);
      });
      const updated = project([...prior, ...incoming], config, trusted.key);
      if (updated.seq !== head.seq || updated.digest !== head.digest) throw fail('owner_chain_discontinuous');
      const insert = db.prepare('INSERT INTO changes VALUES(?,?,?,?)');
      for (const row of incoming) {
        insert.run(row.event.seq, signedEventDigest(row.event, row.signature), JSON.stringify(row.event), row.signature);
      }
      if (incoming.length) {
        db.exec('DELETE FROM pins;');
        const into = db.prepare('INSERT INTO pins VALUES(?,?,?,?,?)');
        for (const p of updated.pins) into.run(p.agent, p.label, p.epoch, p.pin, p.status);
        db.prepare('UPDATE meta SET seq=?,digest=? WHERE singleton=1').run(updated.seq, updated.digest);
      }
      db.exec('COMMIT;');
      return updated;
    } catch (error) {
      db.exec('ROLLBACK;');
      throw error;
    }
  }

  function tick() {
    const t = monotonicNow();
    if (!Number.isFinite(t) || t < 0) throw fail('freshness_unavailable');
    return t;
  }

  function brokerView(updated, generationId) {
    const issued = tick();
    active = { generationId, issued, deadline: issued + localLeaseMs };
    const control = updated.broker;
    function live() {
      const t = tick();
      if (closed || active?.generationId !== generationId || t < active.issued || t >= active.deadline) {
        throw fail('freshness_unavailable');
      }
      // Another cooperating process on this same intact registry may have
      // advanced the floor during this local lease.
      const actual = assertBinding();
      if (actual.seq !== updated.seq || actual.digest !== updated.digest) {
        throw fail('freshness_unavailable');
      }
    }
    return Object.freeze({
      openSession(channel) { live(); return control.openSession(channel); },
      closeSession(handle) { live(); return control.closeSession(handle); },
      issue(handle, agent) { live(); return control.issue(handle, agent); },
      verify(handle, proof) { live(); return control.verify(handle, proof); },
      verified(handle, agent) { live(); return control.verified(handle, agent); },
      createMessageIngress(opts) {
        live();
        const ingress = control.createMessageIngress(opts);
        return Object.freeze({
          async receive(handle, packet) { live(); return ingress.receive(handle, packet); },
        });
      },
    });
  }

  return Object.freeze({
    async refresh(fetchCurrent) {
      // Cached views cannot keep admitting new work after a failed refresh.
      active = null;
      const g = ++generation;
      try {
        if (closed || typeof fetchCurrent !== 'function') throw fail('freshness_unavailable');
        const head = assertBinding();
        const started = tick();
        const request = Object.freeze({ v: 1, receiver, domain, seq: head.seq, digest: head.digest,
          nonce: randomBytes(32).toString('hex') });
        const response = await readFreshness(fetchCurrent, request);
        if (closed || generation !== g || tick() < started || tick() - started >= freshnessMs) {
          throw fail('freshness_unavailable');
        }
        const result = applyCurrent(request, response);
        return Object.freeze({ state: 'available', seq: result.seq, digest: result.digest, broker: brokerView(result, g) });
      } catch (error) {
        return Object.freeze({ state: 'unknown', reason: reasons.has(error?.code) ? error.code : 'freshness_unavailable' });
      }
    },
    close() {
      active = null;
      if (closed) return;
      closed = true;
      db.close();
    },
  });
}
