#!/usr/bin/env node
/**
 * Trusted Node 22+ bridge for bin/ade-cloud-creds.
 *
 * Reads a single JSON request on stdin (never secret seeds in argv), writes
 * public JSON metadata to stdout, and writes generated secret payloads ONLY to
 * the private file descriptor named by ADE_CLOUD_SECRET_FD (never stdout).
 *
 * Enforces S9 Phase-2 ade-nats-cloud policy:
 * - CLOUD account JWT: flat JetStream limits in nats.limits (mem_storage,
 *   disk_storage, streams, consumer, max_ack_pending) and cross-account
 *   exports/imports with BRIDGE.
 * - CLOUD session users: allowed_connection_types = ["WEBSOCKET"] only,
 *   single-session pub/sub allowlist, no dynamic resp permissions,
 *   payload <= 256 KiB, subs <= 8, advisory data <= 10 MiB (cumulative byte
 *   budgets enforced in JetStream max_bytes and Mac ade-cloud-intake diode),
 *   ttl 60s..43200s (default 14400s), bearer_token = false.
 * - SYS and BRIDGE (mac-intake) users: allowed_connection_types = ["STANDARD"]
 *   with explicit non-zero limits so nats-server never decodes 0 limits.
 */
import fs from "node:fs";
import {
  decodePublicKey,
  encodeJwt,
  extractJwtFromCreds,
  formatCredsFile,
  fromSeed,
  generateKeyPair,
  verifyJwt,
} from "./nkeys.js";

const SESSION_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
const MIN_TTL_SEC = 60;
const DEFAULT_TTL_SEC = 14400; // 4h
const MAX_TTL_SEC = 43200;     // 12h hard cap
const MAX_SUBS = 8;
const MAX_DATA = 10 * 1024 * 1024; // 10 MiB (advisory in nats-server; enforced in intake/JetStream)
const MAX_PAYLOAD = 256 * 1024;    // 256 KiB (broker-enforced)
const MAX_SKEW_SEC = 60;

function readStdin(maxBytes = 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    process.stdin.on("data", (chunk) => {
      total += chunk.length;
      if (total > maxBytes) {
        reject(new Error("stdin exceeds 1 MiB limit"));
        process.stdin.destroy();
        return;
      }
      chunks.push(chunk);
    });
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", reject);
  });
}

function writeSecretChannel(secretObj) {
  const fdRaw = process.env.ADE_CLOUD_SECRET_FD || "";
  if (!/^[1-9][0-9]*$/.test(fdRaw)) {
    throw new Error("secret-bearing operations require private ADE_CLOUD_SECRET_FD (>= 3)");
  }
  const fd = Number(fdRaw);
  if (!Number.isSafeInteger(fd) || fd < 3) {
    throw new Error("ADE_CLOUD_SECRET_FD must be >= 3 (never stdout/stderr)");
  }
  fs.writeFileSync(fd, `${JSON.stringify(secretObj)}\n`, { encoding: "utf8" });
}

function sessionPubAllow(sessionId) {
  return [
    `ade.cloud.in.${sessionId}.hello`,
    `ade.cloud.in.${sessionId}.msg`,
    `$JS.API.CONSUMER.INFO.ADE_CLOUD_OUT_V1.out_${sessionId}`,
    `$JS.API.CONSUMER.MSG.NEXT.ADE_CLOUD_OUT_V1.out_${sessionId}`,
    `$JS.ACK.ADE_CLOUD_OUT_V1.out_${sessionId}.>`,
  ];
}

function sessionSubAllow(sessionId) {
  return [`_INBOX.${sessionId}.*`];
}

function validateSessionId(sessionId) {
  if (typeof sessionId !== "string" || !SESSION_ID_RE.test(sessionId)) {
    throw new Error("session_id must match ^[A-Za-z0-9_-]{8,64}$");
  }
}

function handleMintUser(req) {
  validateSessionId(req.session_id);
  const signingSeed = process.env.ADE_CLOUD_SIGNING_SEED || "";
  if (!signingSeed) {
    throw new Error("missing ADE_CLOUD_SIGNING_SEED");
  }
  const signer = fromSeed(signingSeed, "account");
  const accountPub = req.account_pub || signer.publicKey;
  decodePublicKey(accountPub, "account");

  const ttl = req.ttl_sec === undefined || req.ttl_sec === null ? DEFAULT_TTL_SEC : req.ttl_sec;
  if (!Number.isSafeInteger(ttl) || ttl < MIN_TTL_SEC || ttl > MAX_TTL_SEC) {
    throw new Error(`ttl_sec must be an integer between ${MIN_TTL_SEC} and ${MAX_TTL_SEC}`);
  }
  // Always issue from trusted local wall clock (never caller-supplied arbitrary clock).
  const now = Math.floor(Date.now() / 1000);
  const exp = now + ttl;

  const userKp = generateKeyPair("user");
  const pubAllow = sessionPubAllow(req.session_id);
  const subAllow = sessionSubAllow(req.session_id);

  const natsClaims = {
    pub: { allow: pubAllow },
    sub: { allow: subAllow },
    subs: MAX_SUBS,
    data: MAX_DATA,
    payload: MAX_PAYLOAD,
    bearer_token: false,
    allowed_connection_types: ["WEBSOCKET"],
    type: "user",
    version: 2,
  };
  if (accountPub !== signer.publicKey) {
    natsClaims.issuer_account = accountPub;
  }

  const { jwt, claims } = encodeJwt(
    {
      iat: now,
      nbf: now,
      exp,
      sub: userKp.publicKey,
      name: `cloud-${req.session_id}`,
      nats: natsClaims,
    },
    signingSeed,
    "account"
  );

  // Generated .creds (containing user NKey seed) goes ONLY to private ADE_CLOUD_SECRET_FD.
  writeSecretChannel({ creds: formatCredsFile(jwt, userKp.seed) });

  return {
    ok: true,
    session_id: req.session_id,
    user_pub: userKp.publicKey,
    account_pub: accountPub,
    issuer_pub: signer.publicKey,
    jti: claims.jti,
    iat: claims.iat,
    nbf: claims.nbf,
    exp: claims.exp,
    pub_allow: pubAllow,
    sub_allow: subAllow,
    limits: { subs: MAX_SUBS, data: MAX_DATA, payload: MAX_PAYLOAD },
    advisory_limits: ["data"],
    allowed_connection_types: ["WEBSOCKET"],
  };
}

function arraysEqual(a, b) {
  return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => v === b[i]);
}

function handleVerifyUser(req) {
  validateSessionId(req.session_id);
  if (typeof req.account_pub !== "string") {
    throw new Error("account_pub is required");
  }
  decodePublicKey(req.account_pub, "account");
  const expectedIssuer = req.signing_pub || req.account_pub;
  decodePublicKey(expectedIssuer, "account");

  const jwtStr = extractJwtFromCreds(String(req.jwt_or_creds || ""));
  const { claims } = verifyJwt(jwtStr, {
    expectedIssuer,
    expectedIssuerRole: "account",
    expectedType: "user",
  });
  decodePublicKey(claims.sub, "user");

  const nats = claims.nats;
  if (expectedIssuer !== req.account_pub) {
    if (nats.issuer_account !== req.account_pub) {
      throw new Error("issuer_account mismatch for scoped signing key");
    }
  } else if (nats.issuer_account !== undefined && nats.issuer_account !== req.account_pub) {
    throw new Error("unexpected issuer_account mismatch");
  }

  const now = Number.isSafeInteger(req.now) ? req.now : Math.floor(Date.now() / 1000);
  if (!Number.isSafeInteger(claims.iat) || !Number.isSafeInteger(claims.exp)) {
    throw new Error("iat and exp must be integer epoch seconds");
  }
  const ttl = claims.exp - claims.iat;
  if (ttl < MIN_TTL_SEC || ttl > MAX_TTL_SEC) {
    throw new Error(`token TTL must be between ${MIN_TTL_SEC} and ${MAX_TTL_SEC} seconds`);
  }
  if (claims.iat > now + MAX_SKEW_SEC) {
    throw new Error("token issued in the future");
  }
  if (claims.nbf !== undefined) {
    if (!Number.isSafeInteger(claims.nbf) || claims.nbf > claims.exp) {
      throw new Error("invalid nbf claim");
    }
    if (claims.nbf > now + MAX_SKEW_SEC) {
      throw new Error("token not yet valid (nbf)");
    }
  }
  if (claims.exp <= now) {
    throw new Error("token expired");
  }
  if (nats.bearer_token !== false) {
    throw new Error("bearer_token must be false");
  }
  if (!arraysEqual(nats.allowed_connection_types, ["WEBSOCKET"])) {
    throw new Error("allowed_connection_types must be strictly ['WEBSOCKET']");
  }
  if (nats.resp !== undefined) {
    throw new Error("dynamic response permissions (nats.resp) are forbidden");
  }
  if (nats.pub?.deny !== undefined && nats.pub.deny.length > 0) {
    throw new Error("unexpected pub.deny field");
  }
  if (nats.sub?.deny !== undefined && nats.sub.deny.length > 0) {
    throw new Error("unexpected sub.deny field");
  }
  if (nats.src !== undefined || nats.times !== undefined || nats.proxy_required !== undefined) {
    throw new Error("unexpected extra user restriction fields");
  }
  if (!arraysEqual(nats.pub?.allow, sessionPubAllow(req.session_id))) {
    throw new Error("pub.allow does not match exact single-session allowlist");
  }
  if (!arraysEqual(nats.sub?.allow, sessionSubAllow(req.session_id))) {
    throw new Error("sub.allow does not match exact single-session allowlist");
  }
  if (
    !Number.isSafeInteger(nats.subs) || nats.subs < 1 || nats.subs > MAX_SUBS ||
    !Number.isSafeInteger(nats.data) || nats.data < 1 || nats.data > MAX_DATA ||
    !Number.isSafeInteger(nats.payload) || nats.payload < 1 || nats.payload > MAX_PAYLOAD
  ) {
    throw new Error("user limits exceed ade-nats-cloud policy");
  }

  return {
    ok: true,
    session_id: req.session_id,
    user_pub: claims.sub,
    account_pub: req.account_pub,
    issuer_pub: claims.iss,
    jti: claims.jti,
    iat: claims.iat,
    nbf: claims.nbf ?? null,
    exp: claims.exp,
    allowed_connection_types: nats.allowed_connection_types,
  };
}

function handleInitHierarchy() {
  const now = Math.floor(Date.now() / 1000);
  const op = generateKeyPair("operator");
  const sysAcc = generateKeyPair("account");
  const bridgeAcc = generateKeyPair("account");
  const cloudAcc = generateKeyPair("account");
  const cloudSigning = generateKeyPair("account");
  const sysUser = generateKeyPair("user");
  const bridgeUser = generateKeyPair("user");

  const opJwt = encodeJwt(
    {
      iat: now,
      sub: op.publicKey,
      name: "ade-nats-cloud",
      nats: {
        system_account: sysAcc.publicKey,
        strict_signing_key_usage: false,
        type: "operator",
        version: 2,
      },
    },
    op.seed,
    "operator"
  );

  const sysJwt = encodeJwt(
    {
      iat: now,
      sub: sysAcc.publicKey,
      name: "SYS",
      nats: {
        limits: { subs: -1, data: -1, payload: -1, imports: -1, exports: -1, wildcards: true, conn: -1, leaf: 0 },
        exports: [
          { name: "account-monitoring-services", subject: "$SYS.REQ.ACCOUNT.*.*", type: "service", response_type: "Stream" },
          { name: "account-monitoring-streams", subject: "$SYS.ACCOUNT.*.>", type: "stream" },
        ],
        type: "account",
        version: 2,
      },
    },
    op.seed,
    "operator"
  );

  // BRIDGE holds mac-intake (STANDARD-only TCP over Tailscale :4223) and exchanges
  // only explicit cross-account exports/imports with CLOUD.
  const bridgeJwt = encodeJwt(
    {
      iat: now,
      sub: bridgeAcc.publicKey,
      name: "BRIDGE",
      nats: {
        limits: { subs: 128, data: -1, payload: 1048576, imports: 16, exports: 16, wildcards: true, conn: 16, leaf: 0 },
        exports: [
          { name: "ade-cloud-out", subject: "ade.cloud.out.>", type: "stream" },
        ],
        imports: [
          { name: "ade-cloud-in", subject: "ade.cloud.in.>", account: cloudAcc.publicKey, type: "stream" },
          { name: "ade-cloud-js-api", subject: "$JS.API.>", account: cloudAcc.publicKey, type: "service" },
          { name: "ade-cloud-js-ack", subject: "$JS.ACK.>", account: cloudAcc.publicKey, type: "service" },
        ],
        type: "account",
        version: 2,
      },
    },
    op.seed,
    "operator"
  );

  // CLOUD owns JetStream streams ADE_CLOUD_IN_V1 / ADE_CLOUD_OUT_V1.
  // NATS v2 embeds JetStreamLimits flat directly inside nats.limits (never nested).
  const cloudJwt = encodeJwt(
    {
      iat: now,
      sub: cloudAcc.publicKey,
      name: "CLOUD",
      nats: {
        signing_keys: [cloudSigning.publicKey],
        limits: {
          subs: 512,
          data: -1,
          payload: MAX_PAYLOAD,
          imports: 16,
          exports: 16,
          wildcards: true,
          conn: 64,
          leaf: 0,
          mem_storage: 64 * 1024 * 1024,
          disk_storage: 512 * 1024 * 1024,
          streams: 4,
          consumer: 128,
          max_ack_pending: 1024,
        },
        exports: [
          { name: "ade-cloud-in", subject: "ade.cloud.in.>", type: "stream" },
          { name: "ade-cloud-js-api", subject: "$JS.API.>", type: "service", response_type: "Stream" },
          { name: "ade-cloud-js-ack", subject: "$JS.ACK.>", type: "service" },
        ],
        imports: [
          { name: "ade-cloud-out", subject: "ade.cloud.out.>", account: bridgeAcc.publicKey, type: "stream" },
        ],
        revocations: {},
        type: "account",
        version: 2,
      },
    },
    op.seed,
    "operator"
  );

  // SYS and BRIDGE users set explicit non-zero limits (nats-server treats omitted as 0)
  // and lock allowed_connection_types to ["STANDARD"] (Tailscale :4223 only, never public :443 WSS).
  const sysUserJwt = encodeJwt(
    {
      iat: now,
      sub: sysUser.publicKey,
      name: "sys-admin",
      nats: {
        pub: { allow: ["$SYS.>"] },
        sub: { allow: ["$SYS.>", "_INBOX.>"] },
        subs: -1,
        data: -1,
        payload: -1,
        bearer_token: false,
        allowed_connection_types: ["STANDARD"],
        type: "user",
        version: 2,
      },
    },
    sysAcc.seed,
    "account"
  );

  const bridgeUserJwt = encodeJwt(
    {
      iat: now,
      sub: bridgeUser.publicKey,
      name: "mac-intake",
      nats: {
        pub: { allow: ["ade.cloud.out.>", "$JS.API.>", "$JS.ACK.>"] },
        sub: { allow: ["ade.cloud.in.>", "_INBOX.>"] },
        subs: 128,
        data: -1,
        payload: 1048576,
        bearer_token: false,
        allowed_connection_types: ["STANDARD"],
        type: "user",
        version: 2,
      },
    },
    bridgeAcc.seed,
    "account"
  );

  // Private seeds and .creds travel ONLY over ADE_CLOUD_SECRET_FD (never stdout).
  writeSecretChannel({
    private: {
      operator_seed: op.seed,
      sys_account_seed: sysAcc.seed,
      bridge_account_seed: bridgeAcc.seed,
      cloud_account_seed: cloudAcc.seed,
      cloud_signing_seed: cloudSigning.seed,
      sys_user_creds: formatCredsFile(sysUserJwt.jwt, sysUser.seed),
      bridge_user_creds: formatCredsFile(bridgeUserJwt.jwt, bridgeUser.seed),
    },
  });

  return {
    ok: true,
    public: {
      operator_pub: op.publicKey,
      sys_account_pub: sysAcc.publicKey,
      bridge_account_pub: bridgeAcc.publicKey,
      cloud_account_pub: cloudAcc.publicKey,
      cloud_signing_pub: cloudSigning.publicKey,
      sys_user_pub: sysUser.publicKey,
      bridge_user_pub: bridgeUser.publicKey,
      operator_jwt: opJwt.jwt,
      sys_jwt: sysJwt.jwt,
      bridge_jwt: bridgeJwt.jwt,
      cloud_jwt: cloudJwt.jwt,
      resolver_preload: {
        [sysAcc.publicKey]: sysJwt.jwt,
        [bridgeAcc.publicKey]: bridgeJwt.jwt,
        [cloudAcc.publicKey]: cloudJwt.jwt,
      },
    },
  };
}

function handleRevokeUser(req) {
  const operatorSeed = process.env.ADE_CLOUD_SIGNING_SEED || "";
  if (!operatorSeed) {
    throw new Error("missing ADE_CLOUD_SIGNING_SEED (operator seed required to re-sign account JWT)");
  }
  const opSigner = fromSeed(operatorSeed, "operator");
  const expectedOp = req.operator_pub || opSigner.publicKey;
  decodePublicKey(expectedOp, "operator");
  if (opSigner.publicKey !== expectedOp) {
    throw new Error("operator seed does not match expected operator_pub");
  }
  decodePublicKey(req.user_pub, "user");

  const { claims } = verifyJwt(String(req.account_jwt || ""), {
    expectedIssuer: expectedOp,
    expectedIssuerRole: "operator",
    expectedType: "account",
  });

  // If an authoritative existing output JWT was supplied, fail closed if input is stale or missing revocations.
  let existingIat = 0;
  if (req.existing_out_jwt) {
    const { claims: existClaims } = verifyJwt(String(req.existing_out_jwt), {
      expectedIssuer: expectedOp,
      expectedIssuerRole: "operator",
      expectedType: "account",
    });
    if (existClaims.sub !== claims.sub) {
      throw new Error("existing --out-jwt belongs to a different account");
    }
    existingIat = existClaims.iat || 0;
    if ((claims.iat || 0) < existingIat) {
      throw new Error("stale --account-jwt-file (older than authoritative --out-jwt)");
    }
    const existRev = existClaims.nats?.revocations || {};
    const inRev = claims.nats?.revocations || {};
    for (const [pub, ts] of Object.entries(existRev)) {
      if (!Number.isSafeInteger(inRev[pub]) || inRev[pub] < ts) {
        throw new Error("stale --account-jwt-file (missing revocations present in authoritative --out-jwt)");
      }
    }
  }

  const wallNow = Math.floor(Date.now() / 1000);
  const minCutoff = Number.isSafeInteger(req.min_revocation_epoch) ? req.min_revocation_epoch : 0;
  const existingRev = claims.nats.revocations && typeof claims.nats.revocations === "object"
    ? { ...claims.nats.revocations }
    : {};
  const prevTs = existingRev[req.user_pub];
  const revTs = Math.max(wallNow, minCutoff, Number.isSafeInteger(prevTs) ? prevTs : 0);
  existingRev[req.user_pub] = revTs;

  const nextClaims = {
    ...claims,
    iat: Math.max(wallNow, (claims.iat || 0) + 1, existingIat + 1),
    nats: {
      ...claims.nats,
      revocations: existingRev,
    },
  };
  const updated = encodeJwt(nextClaims, operatorSeed, "operator");
  return {
    ok: true,
    account_pub: claims.sub,
    operator_pub: opSigner.publicKey,
    revoked_user_pub: req.user_pub,
    revoked_at: revTs,
    revocation_count: Object.keys(existingRev).length,
    claims_update_subject: "$SYS.REQ.CLAIMS.UPDATE",
    account_jwt: updated.jwt,
  };
}

async function main() {
  const op = process.argv[2];
  if (!op) {
    throw new Error("missing operation");
  }
  const raw = await readStdin();
  const req = raw.trim() ? JSON.parse(raw) : {};
  let res;
  if (op === "mint-user") {
    res = handleMintUser(req);
  } else if (op === "verify-user") {
    res = handleVerifyUser(req);
  } else if (op === "init-hierarchy") {
    res = handleInitHierarchy();
  } else if (op === "revoke-user") {
    res = handleRevokeUser(req);
  } else {
    throw new Error(`unsupported operation: ${op}`);
  }
  process.stdout.write(`${JSON.stringify(res)}\n`);
}

main().catch((err) => {
  process.stdout.write(`${JSON.stringify({ ok: false, error: err?.message || "operation failed" })}\n`);
  process.exit(1);
});
