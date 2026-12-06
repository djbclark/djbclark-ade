#!/usr/bin/env node
/**
 * Trusted Node 22+ bridge for bin/ade-cloud-creds.
 *
 * Reads a single JSON request on stdin (never secret seeds in argv) and writes
 * a single JSON response on stdout. Enforces S9 Phase-2 ade-nats-cloud policy:
 * - CLOUD session users: allowed_connection_types = ["WEBSOCKET"] only,
 *   single-session pub/sub allowlist, max_payload <= 256 KiB, max_data <= 10 MiB,
 *   max_subs <= 8, ttl 60s..43200s (default 14400s), bearer_token = false.
 * - SYS and BRIDGE users: allowed_connection_types = ["STANDARD"] only.
 */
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
const MAX_DATA = 10 * 1024 * 1024; // 10 MiB
const MAX_PAYLOAD = 256 * 1024;    // 256 KiB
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
  const now = Number.isSafeInteger(req.now) ? req.now : Math.floor(Date.now() / 1000);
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
      exp,
      sub: userKp.publicKey,
      name: `cloud-${req.session_id}`,
      nats: natsClaims,
    },
    signingSeed,
    "account"
  );

  return {
    ok: true,
    session_id: req.session_id,
    user_pub: userKp.publicKey,
    account_pub: accountPub,
    issuer_pub: signer.publicKey,
    jti: claims.jti,
    iat: claims.iat,
    exp: claims.exp,
    pub_allow: pubAllow,
    sub_allow: subAllow,
    limits: { subs: MAX_SUBS, data: MAX_DATA, payload: MAX_PAYLOAD },
    allowed_connection_types: ["WEBSOCKET"],
    creds: formatCredsFile(jwt, userKp.seed),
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
  if (claims.exp <= claims.iat || claims.exp - claims.iat > MAX_TTL_SEC) {
    throw new Error("token TTL exceeds maximum allowed window");
  }
  if (claims.iat > now + MAX_SKEW_SEC) {
    throw new Error("token issued in the future");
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
  if (!arraysEqual(nats.pub?.allow, sessionPubAllow(req.session_id))) {
    throw new Error("pub.allow does not match exact single-session allowlist");
  }
  if (nats.pub?.deny && nats.pub.deny.length > 0) {
    throw new Error("unexpected pub.deny field");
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
    exp: claims.exp,
    allowed_connection_types: nats.allowed_connection_types,
  };
}

function handleInitHierarchy(req) {
  const now = Number.isSafeInteger(req.now) ? req.now : Math.floor(Date.now() / 1000);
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

  const bridgeJwt = encodeJwt(
    {
      iat: now,
      sub: bridgeAcc.publicKey,
      name: "BRIDGE",
      nats: {
        limits: { subs: 128, data: -1, payload: 1048576, imports: 16, exports: 16, wildcards: true, conn: 16, leaf: 0 },
        type: "account",
        version: 2,
      },
    },
    op.seed,
    "operator"
  );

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
          imports: 0,
          exports: 0,
          wildcards: true,
          conn: 64,
          leaf: 0,
          jetstream: {
            mem_storage: 64 * 1024 * 1024,
            disk_storage: 512 * 1024 * 1024,
            streams: 4,
            consumer: 128,
            max_ack_pending: 1024,
          },
        },
        revocations: {},
        type: "account",
        version: 2,
      },
    },
    op.seed,
    "operator"
  );

  // SYS and BRIDGE users are cryptographically locked to STANDARD TCP (Tailscale-only :4223),
  // barring admin/intake authentication over public :443 WEBSOCKET.
  const sysUserJwt = encodeJwt(
    {
      iat: now,
      sub: sysUser.publicKey,
      name: "sys-admin",
      nats: {
        pub: { allow: ["$SYS.>"] },
        sub: { allow: ["$SYS.>", "_INBOX.>"] },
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
        bearer_token: false,
        allowed_connection_types: ["STANDARD"],
        type: "user",
        version: 2,
      },
    },
    cloudAcc.seed,
    "account"
  );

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
    private: {
      operator_seed: op.seed,
      sys_account_seed: sysAcc.seed,
      bridge_account_seed: bridgeAcc.seed,
      cloud_account_seed: cloudAcc.seed,
      cloud_signing_seed: cloudSigning.seed,
      sys_user_creds: formatCredsFile(sysUserJwt.jwt, sysUser.seed),
      bridge_user_creds: formatCredsFile(bridgeUserJwt.jwt, bridgeUser.seed),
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

  const now = Number.isSafeInteger(req.now) ? req.now : Math.floor(Date.now() / 1000);
  const existingRev = claims.nats.revocations && typeof claims.nats.revocations === "object"
    ? { ...claims.nats.revocations }
    : {};
  const prevTs = existingRev[req.user_pub];
  const revTs = Number.isSafeInteger(prevTs) ? Math.max(prevTs, now) : now;
  existingRev[req.user_pub] = revTs;

  const nextClaims = {
    ...claims,
    iat: Math.max(now, (claims.iat || 0) + 1),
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
    res = handleInitHierarchy(req);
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
