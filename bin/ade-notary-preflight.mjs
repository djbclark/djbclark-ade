#!/usr/bin/env node
import { createPrivateKey, sign } from "node:crypto";
import { realpathSync } from "node:fs";
import { request as httpsRequest } from "node:https";
import { pathToFileURL } from "node:url";

const historyURL = "https://appstoreconnect.apple.com/notary/v2/submissions";
const timeoutMs = 10_000;
const credentialNames = [
  "MACOS_FORK_ASC_KEY_ID",
  "MACOS_FORK_ASC_ISSUER_ID",
  "MACOS_FORK_ASC_PRIVATE_KEY_P8",
];

function encode(value) {
  return Buffer.from(JSON.stringify(value)).toString("base64url");
}

// Values and the JWT stay inside this process. Errors are reduced to fixed codes.
function historyToken(env, iat) {
  const [kid, iss, pem] = credentialNames.map((name) => env[name]);
  if (![kid, iss, pem].every((value) => typeof value === "string" && value.trim())) {
    return { outcome: "missing-input" };
  }
  const issuerPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const pemPattern = /^-----BEGIN PRIVATE KEY-----\r?\n(?:[A-Za-z0-9+/=]+\r?\n)+-----END PRIVATE KEY-----(?:\r?\n)?$/;
  if (!/^[A-Z0-9]{10}$/.test(kid) || !issuerPattern.test(iss) ||
      pem.length > 4_096 || !pemPattern.test(pem) || !Number.isSafeInteger(iat) || iat < 0) {
    return { outcome: "invalid-input" };
  }
  try {
    const key = createPrivateKey(pem);
    if (key.asymmetricKeyType !== "ec" || key.asymmetricKeyDetails.namedCurve !== "prime256v1") {
      return { outcome: "invalid-input" };
    }
    const claims = { iss, iat, exp: iat + 120, aud: "appstoreconnect-v1",
      scope: ["GET /notary/v2/submissions"] };
    const message = `${encode({ alg: "ES256", typ: "JWT", kid })}.${encode(claims)}`;
    const signature = sign("sha256", Buffer.from(message), { key, dsaEncoding: "ieee-p1363" });
    return { token: `${message}.${signature.toString("base64url")}` };
  } catch {
    return { outcome: "invalid-input" };
  }
}

function historyStatus(token, request) {
  return new Promise((resolve) => {
    let req;
    const timer = setTimeout(() => {
      resolve({ outcome: "network-failure" });
      req.destroy();
    }, timeoutMs);
    const finish = (result) => {
      clearTimeout(timer);
      resolve(result);
    };
    try {
      req = request(historyURL, {
        method: "GET",
        agent: false,
        rejectUnauthorized: true,
        headers: { Accept: "application/json", Authorization: `Bearer ${token}` },
      }, (response) => {
        const status = response.statusCode;
        const outcomes = {
          200: "history-accessible",
          401: "authorization-failed",
          403: "authorization-failed",
          404: "history-unavailable",
        };
        finish({ outcome: outcomes[status] ?? "unexpected-status", http_status: status });
        response.destroy();
      });
      req.on("error", () => finish({ outcome: "network-failure" }));
      req.end();
    } catch {
      finish({ outcome: "network-failure" });
      req?.destroy();
    }
  });
}

// An HTTP 200 proves read access. Qualification also requires separate team enrollment evidence.
export async function checkHistory(env, {
  request = httpsRequest,
  iat = Math.floor(Date.now() / 1_000),
} = {}) {
  const result = historyToken(env, iat);
  return result.token ? historyStatus(result.token, request) : result;
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  const result = process.argv.length === 2 ? await checkHistory(process.env) : { outcome: "usage" };
  process.stdout.write(`${JSON.stringify(result)}\n`);
  process.exitCode = result.outcome === "history-accessible" ? 0 : 1;
}
