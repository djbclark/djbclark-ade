import assert from "node:assert/strict";
import { generateKeyPairSync, verify } from "node:crypto";
import { EventEmitter } from "node:events";
import { spawnSync } from "node:child_process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { checkHistory } from "../../bin/ade-notary-preflight.mjs";

const fixture = generateKeyPairSync("ec", { namedCurve: "prime256v1" });
const env = {
  MACOS_FORK_ASC_KEY_ID: "FIXTURE001",
  MACOS_FORK_ASC_ISSUER_ID: "00000000-0000-4000-8000-000000000001",
  MACOS_FORK_ASC_PRIVATE_KEY_P8: fixture.privateKey.export({ type: "pkcs8", format: "pem" }),
};
const iat = 1_800_000_000;

function reply(status, onRequest = () => {}) {
  return (url, options, callback) => {
    onRequest(url, options);
    const req = new EventEmitter();
    req.end = () => queueMicrotask(() => callback({ statusCode: status, destroy() {} }));
    return req;
  };
}

test("signs a two-minute GET-only team JWT and verifies it with the synthetic public key", async () => {
  let attempts = 0;
  const request = reply(200, (url, opts) => {
    attempts++;
    assert.equal(url, "https://appstoreconnect.apple.com/notary/v2/submissions");
    assert.equal(opts.method, "GET");
    assert.equal(opts.agent, false);
    assert.equal(opts.rejectUnauthorized, true);
    const auth = opts.headers.Authorization;
    assert(auth.startsWith("Bearer "));
    const [header, claims, signature] = auth.slice(7).split(".");
    const decode = (part) => JSON.parse(Buffer.from(part, "base64url"));
    assert.deepEqual(decode(header), { alg: "ES256", typ: "JWT", kid: env.MACOS_FORK_ASC_KEY_ID });
    assert.deepEqual(decode(claims), {
      iss: env.MACOS_FORK_ASC_ISSUER_ID, iat, exp: iat + 120, aud: "appstoreconnect-v1",
      scope: ["GET /notary/v2/submissions"],
    });
    const options = { key: fixture.publicKey, dsaEncoding: "ieee-p1363" };
    const raw = Buffer.from(signature, "base64url");
    assert.equal(raw.length, 64);
    assert(verify("sha256", Buffer.from(`${header}.${claims}`), options, raw));
    assert(!verify("sha256", Buffer.from(`${header}.${claims}A`), options, raw));
  });
  assert.deepEqual(await checkHistory(env, { request, iat }), { outcome: "history-accessible", http_status: 200 });
  assert.equal(attempts, 1);
});

test("missing or unusable team-key fields cause no request", async () => {
  let attempts = 0;
  const request = reply(200, () => { attempts++; });
  for (const name of Object.keys(env)) {
    assert.deepEqual(await checkHistory({ ...env, [name]: "" }, { request }), { outcome: "missing-input" });
  }
  const wrongCurve = generateKeyPairSync("ec", { namedCurve: "secp384r1" }).privateKey;
  for (const overrides of [
    { MACOS_FORK_ASC_KEY_ID: "unusable" },
    { MACOS_FORK_ASC_ISSUER_ID: "unusable" },
    { MACOS_FORK_ASC_PRIVATE_KEY_P8: Buffer.from(env.MACOS_FORK_ASC_PRIVATE_KEY_P8).toString("base64") },
    { MACOS_FORK_ASC_PRIVATE_KEY_P8: "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----" },
    { MACOS_FORK_ASC_PRIVATE_KEY_P8: wrongCurve.export({ type: "pkcs8", format: "pem" }) },
  ]) {
    assert.deepEqual(await checkHistory({ ...env, ...overrides }, { request }), { outcome: "invalid-input" });
  }
  assert.equal(attempts, 0);
});

test("access errors, missing history, redirects and server errors remain distinct refusals", async () => {
  for (const [status, outcome] of [
    [401, "authorization-failed"], [403, "authorization-failed"], [404, "history-unavailable"],
    [302, "unexpected-status"], [500, "unexpected-status"],
  ]) {
    let attempts = 0;
    assert.deepEqual(await checkHistory(env, { request: reply(status, () => { attempts++; }) }),
      { outcome, http_status: status });
    assert.equal(attempts, 1);
  }
});

test("network error details stay out of the result", async () => {
  const request = () => {
    const req = new EventEmitter();
    req.end = () => queueMicrotask(() => req.emit("error", new Error("synthetic sensitive response")));
    return req;
  };
  assert.deepEqual(await checkHistory(env, { request }), { outcome: "network-failure" });
});

test("the overall deadline destroys a stalled request", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let destroyed = false;
  const request = () => {
    const req = new EventEmitter();
    req.end = () => {};
    req.destroy = () => { destroyed = true; };
    return req;
  };
  const pending = checkHistory(env, { request });
  t.mock.timers.tick(10_000);
  assert.deepEqual(await pending, { outcome: "network-failure" });
  assert.equal(destroyed, true);
});

test("CLI emits fixed structured outcomes for missing inputs and refuses arguments", () => {
  const script = fileURLToPath(new URL("../../bin/ade-notary-preflight.mjs", import.meta.url));
  for (const [args, outcome] of [[[], "missing-input"], [["synthetic-sensitive-argument"], "usage"]]) {
    const run = spawnSync(process.execPath, [script, ...args], { env: {}, encoding: "utf8" });
    assert.equal(run.status, 1);
    assert.equal(run.stderr, "");
    assert.deepEqual(JSON.parse(run.stdout), { outcome });
  }
});
