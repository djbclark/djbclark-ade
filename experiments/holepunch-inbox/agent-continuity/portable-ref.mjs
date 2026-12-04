import { createHash, createPublicKey, verify } from 'node:crypto';

const fields = ['v', 'alg', 'domain', 'ref', 'agent', 'epoch', 'pin', 'kind',
  'claimedTimeMs', 'artifactDigest'];
const kinds = ['handoff', 'final_result'];
const statuses = ['active', 'retired', 'revoked'];
const prefix = Buffer.from('ade.portable-ref.provenance.v1\0', 'ascii');
const fail = code => Object.assign(new Error(code), { code });
const digest = b => createHash('sha256').update(b).digest('hex');
const validRef = s => typeof s === 'string' && /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(s);
const hex = (s, n) => typeof s === 'string' && s.length === n && /^[0-9a-f]+$/.test(s);
const epoch = n => Number.isSafeInteger(n) && n >= 1 && n <= 0xffff_ffff;

function exact(o, keys) {
  return o !== null && typeof o === 'object' &&
    [null, Object.prototype].includes(Object.getPrototypeOf(o)) &&
    Reflect.ownKeys(o).length === keys.length && keys.every(k => {
      const d = Object.getOwnPropertyDescriptor(o, k);
      return d?.enumerable === true && 'value' in d;
    });
}

function decode(encoded, n) {
  if (typeof encoded !== 'string' || encoded.length !== Math.ceil(n * 4 / 3) ||
      !/^[A-Za-z0-9_-]+$/.test(encoded)) throw fail('invalid_encoding');
  const bytes = Buffer.from(encoded, 'base64url');
  if (bytes.length !== n || bytes.toString('base64url') !== encoded) throw fail('invalid_encoding');
  return bytes;
}

export function refRecordBytes(record) {
  if (!exact(record, fields)) throw fail('invalid_record');
  if (record.v !== 1 || record.alg !== 'ed25519') throw fail('unsupported_record');
  if (!hex(record.domain, 32) || !validRef(record.ref) || !hex(record.agent, 32) ||
      !epoch(record.epoch) || !hex(record.pin, 64) || !kinds.includes(record.kind) ||
      !Number.isSafeInteger(record.claimedTimeMs) || record.claimedTimeMs < 0 ||
      !hex(record.artifactDigest, 64)) throw fail('invalid_record');
  return Buffer.concat([prefix, Buffer.from(JSON.stringify(fields.map(k => record[k])), 'ascii')]);
}

function result(reason, { signatureValid = null, refBinding = 'unverified', artifactIntegrity = 'unverified',
  enrolledKeyStatus = 'unknown', claimedTimeMs = null } = {}) {
  return Object.freeze({ reason, signatureValid, refBinding, artifactIntegrity,
    enrolledKeyStatus, claimedTimeMs, currentAuthorization: 'unknown' });
}

// Input key history and Ref anchors come from a separate trusted immutable
// checkpoint. This fixture deliberately has no import/rebind or data-authority
// endpoint; the detached package alone is not its own trust anchor.
export function makePortableRefVerifier({ domain, anchors, keyHistory } = {}) {
  if (!hex(domain, 32) || !Array.isArray(anchors) || anchors.length < 1 || anchors.length > 64 ||
      !Array.isArray(keyHistory) || keyHistory.length < 1 || keyHistory.length > 128) throw fail('invalid_catalog');
  const refs = new Map();
  const keys = new Map();
  const pins = new Set();
  for (const item of anchors) {
    if (!exact(item, ['ref', 'recordDigest', 'artifactDigest']) || !validRef(item.ref) ||
        !hex(item.recordDigest, 64) || !hex(item.artifactDigest, 64) || refs.has(item.ref)) {
      throw fail('invalid_catalog');
    }
    refs.set(item.ref, { recordDigest: item.recordDigest, artifactDigest: item.artifactDigest });
  }
  for (const row of keyHistory) {
    if (!exact(row, ['agent', 'epoch', 'publicKey', 'status']) ||
        !hex(row.agent, 32) || !epoch(row.epoch) || !statuses.includes(row.status)) {
      throw fail('invalid_key_history');
    }
    const der = decode(row.publicKey, 44);
    const publicKey = createPublicKey({ key: der, type: 'spki', format: 'der' });
    const pin = digest(der);
    const slot = row.agent + ':' + row.epoch;
    if (publicKey.asymmetricKeyType !== 'ed25519' || !publicKey.export({ type: 'spki', format: 'der' }).equals(der) ||
        keys.has(slot) || pins.has(pin)) throw fail('invalid_key_history');
    keys.set(slot, { publicKey, pin, status: row.status });
    pins.add(pin);
  }

  return Object.freeze({
    verifyCopy(expectedRef, bundle) {
      if (!validRef(expectedRef) || !refs.has(expectedRef)) return result('unknown_ref');
      if (!exact(bundle, ['record', 'signature', 'artifact'])) return result('invalid_bundle');
      let bytes;
      try { bytes = refRecordBytes(bundle.record); }
      catch (error) { return result(error?.code === 'unsupported_record' ? 'unsupported_record' : 'invalid_record'); }
      const { record, artifact } = bundle;
      if (record.domain !== domain || record.ref !== expectedRef) return result('wrong_ref_or_domain');
      const anchor = refs.get(expectedRef);
      if (digest(bytes) !== anchor.recordDigest || record.artifactDigest !== anchor.artifactDigest) {
        return result('ref_anchor_mismatch');
      }
      const checked = { refBinding: 'matched' };
      if (!Buffer.isBuffer(artifact) || artifact.length > 65_536 || digest(artifact) !== anchor.artifactDigest) {
        return result('artifact_digest_mismatch', { ...checked, artifactIntegrity: 'failed' });
      }
      checked.artifactIntegrity = 'matched';
      const enrollment = keys.get(record.agent + ':' + record.epoch);
      if (!enrollment || enrollment.pin !== record.pin) return result('unknown_enrolled_key', checked);
      let signature;
      try { signature = decode(bundle.signature, 64); }
      catch { return result('invalid_signature_encoding', checked); }
      if (!verify(null, bytes, enrollment.publicKey, signature)) return result('invalid_signature', {
        ...checked, signatureValid: false,
      });
      return result(enrollment.status === 'revoked' ? 'signature_matches_revoked_key' : 'signature_verified', {
        ...checked, signatureValid: true, enrolledKeyStatus: enrollment.status, claimedTimeMs: record.claimedTimeMs,
      });
    },
  });
}
