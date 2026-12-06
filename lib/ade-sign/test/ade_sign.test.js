import assert from "node:assert/strict";
import test from "node:test";
import {
  APPROVAL_TYPE,
  MSG_TYPE,
  SignCoreError,
  canonicalize,
  generateEd25519Keypair,
  parseStrictJson,
  sha256Digest,
  signObject,
  verifyObjectSignature,
} from "../index.js";

test("parseStrictJson rejects duplicate keys, floats, -0, exponents, lone surrogates", () => {
  assert.throws(() => parseStrictJson('{"a":1,"a":2}'), /duplicate object key/);
  assert.throws(() => parseStrictJson('{"a":1.0}'), /non-integer/);
  assert.throws(() => parseStrictJson('{"a":1.5}'), /non-integer/);
  assert.throws(() => parseStrictJson('{"a":1e3}'), /non-integer/);
  assert.throws(() => parseStrictJson('{"a":-0}'), /negative zero/);
  assert.throws(() => parseStrictJson('{"a":"\\ud800"}'), /lone UTF-16 surrogate/);
  assert.deepEqual(Object.assign({}, parseStrictJson('{"b":2,"a":1}')), { a: 1, b: 2 });
});

test("canonicalize sorts keys by RFC 8785 UTF-16 code units", () => {
  // U+E000 (0xE000) sorts BEFORE U+1F600 (surrogate pair 0xD83D 0xDE00 -> 0xD83D < 0xE000!)
  // Wait: in UTF-16, 0xD83D < 0xE000, whereas in Unicode codepoint order 0xE000 < 0x1F600!
  const raw = JSON.stringify({ "\ue000": 1, "\ud83d\ude00": 2, a: 3, Z: 4 });
  const parsed = parseStrictJson(raw);
  const canon = canonicalize(parsed);
  assert.equal(canon, '{"Z":4,"a":3,"\ud83d\ude00":2,"\ue000":1}');
});

test("domain separation prevents message/approval cross-type confusion", () => {
  const kp = generateEd25519Keypair();
  const payload = { text: "hello", count: 1 };
  const msg = {
    type: MSG_TYPE,
    v: 1,
    alg: "ed25519",
    from: { type: "agent", id: "cloud-1", key_id: "k1" },
    provenance: "cloud",
    to: { id: "lead-1" },
    iat: "2026-12-06T14:00:00Z",
    exp: "2026-12-06T14:10:00Z",
    nonce: "nonce-1",
    payload_hash: sha256Digest(canonicalize(payload)),
    payload,
  };
  const signed = signObject(msg, kp.private_key_pem);
  assert.equal(verifyObjectSignature(signed, kp.public_key_pem), true);
  assert.equal(verifyObjectSignature(signed, kp.public_key_b64), true);

  // Re-tagging the signed bytes as an approval must fail signature verification
  const forged = { ...signed, type: APPROVAL_TYPE };
  assert.equal(verifyObjectSignature(forged, kp.public_key_pem), false);
});

test("canonicalize rejects non-integer floats and unsafe integers passed in memory", () => {
  assert.throws(() => canonicalize({ x: 1.25 }), SignCoreError);
  assert.throws(() => canonicalize({ x: -0 }), SignCoreError);
  assert.throws(() => canonicalize({ x: Number.MAX_SAFE_INTEGER + 1 }), SignCoreError);
});
