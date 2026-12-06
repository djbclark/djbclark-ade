#!/usr/bin/env node
import {
  SignCoreError,
  canonicalize,
  generateEd25519Keypair,
  parseStrictJson,
  sha256Digest,
  signObject,
  timingSafeDigestEqual,
  verifyObjectSignature,
} from "./index.js";

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

function emit(obj, exitCode = 0) {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
  process.exit(exitCode);
}

async function main() {
  const op = process.argv[2];
  try {
    if (op === "keygen") {
      emit({ ok: true, ...generateEd25519Keypair() }, 0);
      return;
    }
    const raw = await readStdin();
    if (op === "canonicalize") {
      const val = parseStrictJson(raw);
      const canonical = canonicalize(val);
      emit({ ok: true, canonical, digest: sha256Digest(canonical) }, 0);
      return;
    }
    if (op === "parse") {
      const val = parseStrictJson(raw);
      emit({ ok: true, value: val }, 0);
      return;
    }
    if (op === "sign") {
      const req = JSON.parse(raw);
      const obj = parseStrictJson(req.raw_object);
      const priv = process.env.ADE_SIGN_PRIVATE_KEY_PEM || "";
      if (!priv) {
        emit({ ok: false, error_code: "key", error: "ADE_SIGN_PRIVATE_KEY_PEM missing" }, 2);
        return;
      }
      const signed = signObject(obj, priv);
      emit({ ok: true, signed }, 0);
      return;
    }
    if (op === "verify") {
      const req = JSON.parse(raw);
      const obj = parseStrictJson(req.raw_object);
      const verified = verifyObjectSignature(obj, req.public_key);
      emit({ ok: true, verified }, 0);
      return;
    }
    if (op === "digest-check") {
      const req = JSON.parse(raw);
      const val = parseStrictJson(req.raw_object);
      const canonical = canonicalize(val);
      const digest = sha256Digest(canonical);
      const matches = timingSafeDigestEqual(digest, req.expected_digest);
      emit({ ok: true, digest, matches }, 0);
      return;
    }
    emit({ ok: false, error_code: "usage", error: `unknown op: ${op || ""}` }, 2);
  } catch (err) {
    const code = err instanceof SignCoreError ? err.code : "error";
    emit({ ok: false, error_code: code, error: err?.message || String(err) }, 1);
  }
}

await main();
