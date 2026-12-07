import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import tls from "node:tls";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { DatabaseSync } from "node:sqlite";
import { connectNats, resolveProxyForUrl } from "../nats-ws.js";
import { generateKeyPair } from "../nkeys.js";
import { CONTRACT_VERSION, MSG_TYPE, canonicalize, signObject } from "../../ade-sign/index.js";

const execFileAsync = promisify(execFile);
async function runClient(args) {
  const { stdout } = await execFileAsync(process.execPath, [CLIENT_BIN, ...args], { encoding: "utf8" });
  return JSON.parse(stdout);
}

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CLIENT_BIN = path.resolve(HERE, "../../../bin/ade-cloud-client");

function wsFrameUnmasked(payloadBuf, opcode = 0x2) {
  const payload = Buffer.isBuffer(payloadBuf) ? payloadBuf : Buffer.from(payloadBuf);
  let hdr;
  if (payload.length < 126) {
    hdr = Buffer.from([0x80 | opcode, payload.length]);
  } else {
    hdr = Buffer.alloc(4);
    hdr[0] = 0x80 | opcode;
    hdr[1] = 126;
    hdr.writeUInt16BE(payload.length, 2);
  }
  return Buffer.concat([hdr, payload]);
}

function derLen(n) {
  if (n < 0x80) return Buffer.from([n]);
  const bytes = [];
  let v = n;
  while (v > 0) {
    bytes.unshift(v & 0xff);
    v >>= 8;
  }
  return Buffer.from([0x80 | bytes.length, ...bytes]);
}
function derTag(tag, content) {
  const buf = Buffer.isBuffer(content) ? content : Buffer.concat(content);
  return Buffer.concat([Buffer.from([tag]), derLen(buf.length), buf]);
}
function derOid(oidBytes) {
  return derTag(0x06, Buffer.from(oidBytes));
}
function derSeq(items) {
  return derTag(0x30, items);
}
function derBitString(buf) {
  return derTag(0x03, [Buffer.from([0x00]), buf]);
}

function makeSelfSignedCert(tmpDir) {
  // Pure zero-dep Node.js Ed25519 X.509 v3 self-signed cert (SAN: IP:127.0.0.1, DNS:localhost).
  // Works on NixOS/Linux/macOS without requiring an external `openssl` binary on PATH.
  const { publicKey, privateKey } = crypto.generateKeyPairSync("ed25519");
  const spkiDer = publicKey.export({ type: "spki", format: "der" });
  const keyPem = privateKey.export({ type: "pkcs8", format: "pem" }).toString();
  const algIdEd25519 = derSeq([derOid([0x2b, 0x65, 0x70])]); // 1.3.101.112
  const cnAttr = derSeq([derOid([0x55, 0x04, 0x03]), derTag(0x0c, Buffer.from("127.0.0.1", "utf8"))]);
  const name = derSeq([derTag(0x31, [cnAttr])]);
  const fmtGenTime = (d) =>
    d.toISOString().replace(/[-:T]/g, "").slice(0, 14) + "Z";
  const now = Date.now();
  const validity = derSeq([
    derTag(0x18, Buffer.from(fmtGenTime(new Date(now - 3600_000)), "ascii")),
    derTag(0x18, Buffer.from(fmtGenTime(new Date(now + 86400_000)), "ascii")),
  ]);
  const sanVal = derSeq([
    derTag(0x87, Buffer.from([127, 0, 0, 1])),
    derTag(0x82, Buffer.from("localhost", "ascii")),
  ]);
  const sanExt = derSeq([derOid([0x55, 0x1d, 0x11]), derTag(0x04, sanVal)]);
  const exts = derTag(0xa3, [derSeq([sanExt])]);
  const tbs = derSeq([
    derTag(0xa0, [derTag(0x02, Buffer.from([0x02]))]), // version v3
    derTag(0x02, Buffer.from([0x01])),                 // serialNumber = 1
    algIdEd25519,
    name,
    validity,
    name,
    spkiDer,
    exts,
  ]);
  const sig = crypto.sign(null, tbs, privateKey);
  const certDer = derSeq([tbs, algIdEd25519, derBitString(sig)]);
  const b64 = certDer.toString("base64").match(/.{1,64}/g).join("\n");
  const certPem = `-----BEGIN CERTIFICATE-----\n${b64}\n-----END CERTIFICATE-----\n`;
  const keyPath = path.join(tmpDir, "srv.key");
  const certPath = path.join(tmpDir, "srv.crt");
  fs.writeFileSync(keyPath, keyPem, { mode: 0o600 });
  fs.writeFileSync(certPath, certPem, { mode: 0o644 });
  return { key: Buffer.from(keyPem), cert: Buffer.from(certPem), certPath };
}

function makeFakeCreds(tmpDir) {
  const credsPath = path.join(tmpDir, "test.creds");
  const kp = generateKeyPair("user");
  const jwt = "eyJhbGciOiJlZDI1NTE5LW5rZXkifQ.eyJzdWIiOiJVQUFBIn0.AAAA";
  fs.writeFileSync(
    credsPath,
    `-----BEGIN NATS USER JWT-----\n${jwt}\n------END NATS USER JWT------\n\n` +
    `-----BEGIN USER NKEY SEED-----\n${kp.seed}\n------END USER NKEY SEED------\n`,
    { mode: 0o600 }
  );
  return credsPath;
}

test("resolveProxyForUrl honors HTTPS_PROXY and NO_PROXY", () => {
  const p = resolveProxyForUrl("wss://cloud-nats.dclark.us:443", {
    HTTPS_PROXY: "http://proxy.internal:8080",
    NO_PROXY: "localhost,127.0.0.1,.local",
  });
  assert.equal(p?.hostname, "proxy.internal");
  assert.equal(p?.port, "8080");

  const bypassed = resolveProxyForUrl("wss://cloud-nats.dclark.us:443", {
    HTTPS_PROXY: "http://proxy.internal:8080",
    NO_PROXY: ".dclark.us",
  });
  assert.equal(bypassed, null);

  const plain = resolveProxyForUrl("nats://100.82.208.87:4223", {
    HTTPS_PROXY: "http://proxy.internal:8080",
  });
  assert.equal(plain, null);
});

test("connectNats over wss:// TLS 1.3 retains piggybacked INFO frame and verifies JetStream PubAck", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ade-wss-test-"));
  try {
    const { key, cert, certPath } = makeSelfSignedCert(tmpDir);
    const server = tls.createServer({ key, cert, minVersion: "TLSv1.3" }, (sock) => {
      let upgraded = false;
      let wsBuf = Buffer.alloc(0);
      let natsBuf = "";
      const sidBySubj = new Map();
      sock.on("data", (chunk) => {
        if (!upgraded) {
          const text = chunk.toString("latin1");
          const m = text.match(/Sec-WebSocket-Key:\s*([^\r\n]+)/i);
          if (!m) return;
          const accept = crypto
            .createHash("sha1")
            .update(`${m[1].trim()}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
            .digest("base64");
          upgraded = true;
          const infoLine = `INFO ${JSON.stringify({ server_id: "WSS1", server_name: "mock-wss", version: "2.15.3", proto: 1, headers: true, max_payload: 1048576 })}\r\n`;
          // Piggyback the initial NATS INFO WebSocket frame in the EXACT SAME TCP write as HTTP 101!
          const http101 = Buffer.from(
            `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`,
            "latin1"
          );
          sock.write(Buffer.concat([http101, wsFrameUnmasked(infoLine)]));
          return;
        }
        wsBuf = Buffer.concat([wsBuf, chunk]);
        while (wsBuf.length >= 2) {
          const opcode = wsBuf[0] & 0x0f;
          const masked = (wsBuf[1] & 0x80) !== 0;
          let len = wsBuf[1] & 0x7f;
          let off = 2;
          if (len === 126) {
            if (wsBuf.length < 4) return;
            len = wsBuf.readUInt16BE(2);
            off = 4;
          }
          const mLen = masked ? 4 : 0;
          if (wsBuf.length < off + mLen + len) return;
          const payload = Buffer.from(wsBuf.subarray(off + mLen, off + mLen + len));
          if (masked) {
            const mk = wsBuf.subarray(off, off + 4);
            for (let i = 0; i < payload.length; i++) payload[i] ^= mk[i & 3];
          }
          wsBuf = wsBuf.subarray(off + mLen + len);
          if (opcode === 0x8) {
            sock.end();
            return;
          }
          natsBuf += payload.toString("utf8");
          while (natsBuf.includes("\r\n")) {
            const idx = natsBuf.indexOf("\r\n");
            const line = natsBuf.slice(0, idx);
            natsBuf = natsBuf.slice(idx + 2);
            if (line === "PING") {
              sock.write(wsFrameUnmasked("PONG\r\n"));
            } else if (line.startsWith("SUB ")) {
              const parts = line.split(" ");
              sidBySubj.set(parts[1], parts[2]);
            } else if (line.startsWith("HPUB ")) {
              const parts = line.split(" ");
              const reply = parts.length === 5 ? parts[2] : null;
              const total = Number(parts[parts.length - 1]);
              if (natsBuf.length < total + 2) {
                natsBuf = `${line}\r\n${natsBuf}`;
                return;
              }
              natsBuf = natsBuf.slice(total + 2);
              if (reply) {
                const sid = sidBySubj.get(reply) || "1";
                const ack = JSON.stringify({ stream: "ADE_CLOUD_IN_V1", seq: 7 });
                sock.write(wsFrameUnmasked(`MSG ${reply} ${sid} ${Buffer.byteLength(ack)}\r\n${ack}\r\n`));
              }
            }
          }
        }
      });
    });

    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const { port } = server.address();
    try {
      const nc = await connectNats({ serverUrl: `wss://127.0.0.1:${port}`, caFile: certPath });
      assert.equal(nc.serverInfo.server_name, "mock-wss");
      const ack = await nc.jetstreamPublish("ade.cloud.in.sess_wss01.msg", '{"x":1}', {
        inboxPrefix: "_INBOX.sess_wss01",
        headers: { "Nats-Msg-Id": "m-1" },
        expectedStream: "ADE_CLOUD_IN_V1",
      });
      assert.deepEqual(ack, { stream: "ADE_CLOUD_IN_V1", seq: 7, duplicate: false });
      await assert.rejects(
        () => nc.jetstreamPublish("ade.cloud.in.sess_wss01.msg", '{"x":1}', {
          inboxPrefix: "_INBOX.sess_wss01",
          headers: { "Nats-Msg-Id": "m-2" },
          expectedStream: "WRONG_STREAM",
        }),
        /does not match expected WRONG_STREAM/
      );
      nc.close();
    } finally {
      server.closeAllConnections?.();
      server.close();
    }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("NATS parser rejects malformed length/missing CRLF deterministically and retains terminal error", async () => {
  let pingCount = 0;
  const server = net.createServer((sock) => {
    sock.write(`INFO ${JSON.stringify({ server_id: "BAD", server_name: "bad", version: "2.15.3", proto: 1, headers: true, max_payload: 1024 })}\r\n`);
    sock.on("data", (chunk) => {
      const text = chunk.toString("utf8");
      if (text.includes("PING")) {
        pingCount += 1;
        if (pingCount === 1) {
          sock.write("PONG\r\n");
        } else {
          // Deliver malformed frame on the second flush after client has connected and attached listeners.
          sock.write("MSG foo 1 notanumber\r\n");
        }
      }
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  try {
    const nc = await connectNats({ serverUrl: `nats://127.0.0.1:${port}` });
    const errPromise = new Promise((resolve) => nc.once("error", resolve));
    await assert.rejects(() => nc.flush(), /NATS protocol error/);
    const err = await errPromise;
    assert.match(err.message, /NATS protocol error/);
    // Subsequent calls retain the terminal error instead of writing to a closed socket.
    await assert.rejects(() => nc.flush(), /NATS protocol error/);
  } finally {
    server.closeAllConnections?.();
    server.close();
  }
});

test("ade-cloud-client CLI exercises ping, hello, send (item-24 compatible), and pull (verify-before-ACK)", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "ade-client-cli-"));
  const stateDir = path.join(tmpDir, "state");
  fs.mkdirSync(stateDir, { mode: 0o700 });
  const credsPath = makeFakeCreds(tmpDir);
  const chalPath = path.join(tmpDir, "chal.txt");
  const challenge = "C".repeat(40);
  fs.writeFileSync(chalPath, `${challenge}\n`, { mode: 0o600 });
  const msgPath = path.join(tmpDir, "msg.txt");
  fs.writeFileSync(msgPath, "hello from sandbox\n", "utf8");

  // Outbound signing keypair (Mac -> Cloud)
  const { publicKey: macPub, privateKey: macPriv } = crypto.generateKeyPairSync("ed25519");
  const macPubPem = macPub.export({ type: "spki", format: "pem" }).toString();
  const macPrivPem = macPriv.export({ type: "pkcs8", format: "pem" }).toString();
  const macPubPath = path.join(tmpDir, "mac.pub.pem");
  fs.writeFileSync(macPubPath, macPubPem, "utf8");

  function makeSignedOut({ toId, iatOffsetSec = -10, expOffsetSec = 3600, nonce, tamper = false }) {
    const now = Math.floor(Date.now() / 1000);
    const fmt = (s) => new Date(s * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
    const payload = { text: "task update" };
    const hash = `sha256:${crypto.createHash("sha256").update(canonicalize(payload), "utf8").digest("hex")}`;
    const env = signObject(
      {
        type: MSG_TYPE,
        v: CONTRACT_VERSION,
        alg: "ed25519",
        from: { type: "agent", id: "mac-lead-1", key_id: "mac-k1" },
        provenance: "mac-local",
        kind: "live",
        to: { id: toId },
        iat: fmt(now + iatOffsetSec),
        exp: fmt(now + expOffsetSec),
        nonce,
        payload_hash: hash,
        payload,
      },
      macPrivPem
    );
    if (tamper) env.payload = { text: "tampered" };
    return JSON.stringify(env);
  }

  const published = [];
  const acks = [];
  const msgGood1 = makeSignedOut({ toId: "cloud:sess_cli_01", nonce: "out-nonce-00000001" });
  const msgGoodBatch1 = makeSignedOut({ toId: "cloud:sess_cli_01", nonce: "out-nonce-batch001" });
  const pullQueue = [
    msgGood1,
    makeSignedOut({ toId: "cloud:other_sess", nonce: "out-nonce-00000002" }),
    makeSignedOut({ toId: "cloud:sess_cli_01", iatOffsetSec: -1200, expOffsetSec: -600, nonce: "out-nonce-00000003" }),
    makeSignedOut({ toId: "cloud:sess_cli_01", nonce: "out-nonce-00000004", tamper: true }),
    // Partial batch pair: valid item 1 followed by invalid item 2 -> item 1 must be preserved & returned!
    msgGoodBatch1,
    makeSignedOut({ toId: "cloud:other_sess", nonce: "out-nonce-batch002" }),
  ];

  const server = net.createServer((sock) => {
    sock.write(`INFO ${JSON.stringify({ server_id: "CLI", server_name: "mock-cli-nats", version: "2.15.3", proto: 1, headers: true, max_payload: 1048576 })}\r\n`);
    let buf = "";
    const sidBySubj = new Map();
    sock.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      while (buf.includes("\r\n")) {
        const idx = buf.indexOf("\r\n");
        const line = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        if (line === "PING") {
          sock.write("PONG\r\n");
        } else if (line.startsWith("SUB ")) {
          const parts = line.split(" ");
          sidBySubj.set(parts[1], parts[2]);
        } else if (line.startsWith("HPUB ")) {
          const parts = line.split(" ");
          const subj = parts[1];
          const reply = parts.length === 5 ? parts[2] : null;
          const hdrLen = Number(parts[parts.length - 2]);
          const total = Number(parts[parts.length - 1]);
          if (buf.length < total + 2) {
            buf = `${line}\r\n${buf}`;
            return;
          }
          const raw = buf.slice(0, total);
          buf = buf.slice(total + 2);
          published.push({ subj, body: raw.slice(hdrLen) });
          if (reply) {
            const sid = sidBySubj.get(reply) || "1";
            const ack = JSON.stringify({ stream: "ADE_CLOUD_IN_V1", seq: published.length });
            sock.write(`MSG ${reply} ${sid} ${Buffer.byteLength(ack)}\r\n${ack}\r\n`);
          }
        } else if (line.startsWith("PUB ")) {
          const parts = line.split(" ");
          const subj = parts[1];
          const reply = parts.length === 4 ? parts[2] : null;
          const len = Number(parts[parts.length - 1]);
          if (buf.length < len + 2) {
            buf = `${line}\r\n${buf}`;
            return;
          }
          const body = buf.slice(0, len);
          buf = buf.slice(len + 2);
          if (subj.startsWith("$JS.ACK.")) {
            acks.push(body);
          } else if (subj.startsWith("$JS.API.CONSUMER.MSG.NEXT.") && reply) {
            const sid = sidBySubj.get(reply) || "1";
            const nextMsg = pullQueue.shift();
            if (!nextMsg) {
              const hdr = "NATS/1.0 404 No Messages\r\n\r\n";
              sock.write(`HMSG ${reply} ${sid} ${hdr.length} ${hdr.length}\r\n${hdr}\r\n`);
            } else {
              sock.write(`MSG ${reply} ${sid} $JS.ACK.1 ${Buffer.byteLength(nextMsg)}\r\n${nextMsg}\r\n`);
            }
          } else {
            published.push({ subj, body });
            if (reply) {
              const sid = sidBySubj.get(reply) || "1";
              const ack = JSON.stringify({ stream: "ADE_CLOUD_IN_V1", seq: published.length });
              sock.write(`MSG ${reply} ${sid} ${Buffer.byteLength(ack)}\r\n${ack}\r\n`);
            }
          }
        }
      }
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const srvUrl = `nats://127.0.0.1:${port}`;
  try {
    // 1. ping
    const pingOut = await runClient(["ping", "--server", srvUrl, "--creds", credsPath]);
    assert.equal(pingOut.ok, true);
    assert.equal(pingOut.server_name, "mock-cli-nats");

    // 2. hello via private --challenge-file
    const helloOut = await runClient([
      "hello", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--challenge-file", chalPath, "--state-dir", stateDir,
    ]);
    assert.equal(helloOut.ok, true);
    assert.equal(helloOut.stream, "ADE_CLOUD_IN_V1");
    assert.equal(helloOut.seq, 1);

    // 3. send produces an exact item-24 `ade-agent-message` envelope with verified JetStream PubAck
    const sendOut = await runClient([
      "send", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--to", "lead-uuid-1", "--file", msgPath, "--state-dir", stateDir,
    ]);
    assert.equal(sendOut.ok, true);
    assert.equal(sendOut.seq, 2);
    const sentEnv = JSON.parse(published[1].body);
    assert.equal(sentEnv.type, MSG_TYPE);
    assert.equal(sentEnv.v, CONTRACT_VERSION);

    // 4. pull: valid message verified + ACKed; wrong-recipient, expired, and tampered messages rejected with -NAK (never +ACK)!
    const pullOk = await runClient([
      "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir,
    ]);
    assert.equal(pullOk.ok, true);
    assert.equal(pullOk.count, 1);
    assert.equal(acks[0], "+ACK");

    for (const expectedErr of [/does not match --expected-to/, /expired/, /payload_hash mismatch/]) {
      let failed = false;
      try {
        await execFileAsync(
          process.execPath,
          [CLIENT_BIN, "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir],
          { encoding: "utf8" }
        );
      } catch (err) {
        failed = true;
        assert.match(String(err.stdout || ""), expectedErr);
      }
      assert.equal(failed, true);
    }

    // 5. Partial 2-item batch failure preserves verified item 1 in output while NAKing item 2.
    let partialOut = null;
    try {
      await execFileAsync(
        process.execPath,
        [CLIENT_BIN, "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--batch", "2", "--state-dir", stateDir],
        { encoding: "utf8" }
      );
    } catch (err) {
      partialOut = JSON.parse(String(err.stdout || "{}"));
    }
    assert.equal(partialOut?.ok, false);
    assert.equal(partialOut?.partial, true);
    assert.equal(partialOut?.count, 1);
    assert.equal(partialOut?.messages?.[0]?.nonce, "out-nonce-batch001");
    assert.deepEqual(acks, ["+ACK", "-NAK", "-NAK", "-NAK", "+ACK", "-NAK"]);

    // 6. Crash-recovery redelivery of a locally persisted but un-broker-acked SQLite row recovers idempotently with +ACK!
    const recoverNonce = "out-nonce-recov001";
    const recoverMsg = makeSignedOut({ toId: "cloud:sess_cli_01", nonce: recoverNonce });
    const recoverObj = JSON.parse(recoverMsg);
    const dbPath = path.join(stateDir, "sess_cli_01", "pull-store.sqlite");
    const db = new DatabaseSync(dbPath);
    const replayKey = `cloud:sess_cli_01:mac-k1:${recoverNonce}`;
    db.prepare(
      "INSERT INTO pull_deliveries (replay_key, to_id, to_inbox, exp_sec, digest, broker_acked, local_acked, envelope_json) " +
      "VALUES (?, ?, ?, ?, ?, 0, 0, ?)"
    ).run(
      replayKey,
      "cloud:sess_cli_01",
      "",
      Math.floor(Date.now() / 1000) + 3600,
      `sha256:${crypto.createHash("sha256").update(canonicalize(recoverObj), "utf8").digest("hex")}`,
      JSON.stringify(recoverObj)
    );
    db.close();
    pullQueue.push(recoverMsg);
    const recovOut = await runClient([
      "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir,
    ]);
    assert.equal(recovOut.ok, true);
    assert.equal(recovOut.count, 1);
    assert.equal(recovOut.messages[0].nonce, recoverNonce);
    assert.equal(acks[acks.length - 1], "+ACK");

    // 6b. Repeatable endpoint-bound --drain-local keeps ACKed deliveries recoverable until explicit ack-local!
    const drain1 = await runClient([
      "pull", "--drain-local", "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--state-dir", stateDir,
    ]);
    assert.equal(drain1.ok, true);
    assert.ok(drain1.messages.some((m) => m.nonce === recoverNonce));
    // Endpoint isolation: draining a different --expected-to returns 0 entries!
    const drainOther = await runClient([
      "pull", "--drain-local", "--session-id", "sess_cli_01", "--expected-to", "cloud:other_endpoint", "--state-dir", stateDir,
    ]);
    assert.equal(drainOther.count, 0);
    // Explicit ack-local clears the delivery body while preserving replay protection.
    const ackLocal = await runClient([
      "ack-local", "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--delivery-id", replayKey, "--state-dir", stateDir,
    ]);
    assert.equal(ackLocal.ok, true);
    assert.equal(ackLocal.local_acked, true);
    const drain2 = await runClient([
      "pull", "--drain-local", "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--state-dir", stateDir,
    ]);
    assert.ok(!drain2.messages.some((m) => m.nonce === recoverNonce));

    // 6c. Stable replay identity across --expected-inbox selector (inbox message pulled without --expected-inbox
    //     cannot be replayed by pulling again WITH --expected-inbox!).
    const inboxNonce = "out-nonce-inbox001";
    const nowInbox = Math.floor(Date.now() / 1000);
    const fmt = (s) => new Date(s * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
    const inboxPayload = { text: "inbox-scoped" };
    const inboxEnv = signObject(
      {
        type: MSG_TYPE,
        v: CONTRACT_VERSION,
        alg: "ed25519",
        from: { type: "agent", id: "mac-lead-1", key_id: "mac-k1" },
        provenance: "mac-local",
        kind: "live",
        to: { id: "cloud:sess_cli_01", inbox: "alpha" },
        iat: fmt(nowInbox - 10),
        exp: fmt(nowInbox + 3600),
        nonce: inboxNonce,
        payload_hash: `sha256:${crypto.createHash("sha256").update(canonicalize(inboxPayload), "utf8").digest("hex")}`,
        payload: inboxPayload,
      },
      macPrivPem
    );
    pullQueue.push(JSON.stringify(inboxEnv), JSON.stringify(inboxEnv));
    const pInbox1 = await runClient([
      "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir,
    ]);
    assert.equal(pInbox1.count, 1);
    let replayBlocked = false;
    try {
      await execFileAsync(
        process.execPath,
        [CLIENT_BIN, "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--expected-inbox", "alpha", "--public-key-file", macPubPath, "--state-dir", stateDir],
        { encoding: "utf8" }
      );
    } catch (err) {
      replayBlocked = true;
      assert.match(String(err.stdout || ""), /already replayed/);
    }
    assert.equal(replayBlocked, true);

    // 6d. Cross-runtime policy rejections: array payload, non-string to.inbox, and operator from.type under mac-local.
    for (const [label, mutator, expectedRe] of [
      ["array-payload", (u) => { u.payload = ["not", "an", "object"]; }, /invalid payload type/],
      ["non-string-inbox", (u) => { u.to = { id: "cloud:sess_cli_01", inbox: 123 }; }, /malformed envelope to\.inbox/],
      ["operator-mac-local", (u) => { u.from = { type: "operator", id: "op-1", key_id: "mac-k1" }; }, /malformed envelope from/],
    ]) {
      const badUnsigned = {
        type: MSG_TYPE,
        v: CONTRACT_VERSION,
        alg: "ed25519",
        from: { type: "agent", id: "mac-lead-1", key_id: "mac-k1" },
        provenance: "mac-local",
        kind: "live",
        to: { id: "cloud:sess_cli_01" },
        iat: fmt(nowInbox - 10),
        exp: fmt(nowInbox + 3600),
        nonce: `out-nonce-${label}-01`,
        payload_hash: "",
        payload: { ok: true },
      };
      mutator(badUnsigned);
      badUnsigned.payload_hash = `sha256:${crypto.createHash("sha256").update(canonicalize(badUnsigned.payload), "utf8").digest("hex")}`;
      pullQueue.push(JSON.stringify(signObject(badUnsigned, macPrivPem)));
      let badRej = false;
      try {
        await execFileAsync(
          process.execPath,
          [CLIENT_BIN, "pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir],
          { encoding: "utf8" }
        );
      } catch (err) {
        badRej = true;
        assert.match(String(err.stdout || ""), expectedRe);
      }
      assert.equal(badRej, true, `expected rejection for ${label}`);
    }

    // 7. Concurrent pulls serialize cleanly via SQLite WAL without losing updates.
    const c1 = makeSignedOut({ toId: "cloud:sess_cli_01", nonce: "out-nonce-conc0001" });
    const c2 = makeSignedOut({ toId: "cloud:sess_cli_01", nonce: "out-nonce-conc0002" });
    pullQueue.push(c1, c2);
    const [r1, r2] = await Promise.all([
      runClient(["pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir]),
      runClient(["pull", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_cli_01", "--expected-to", "cloud:sess_cli_01", "--public-key-file", macPubPath, "--state-dir", stateDir]),
    ]);
    const gotNonces = new Set([...r1.messages.map((m) => m.nonce), ...r2.messages.map((m) => m.nonce)]);
    assert.deepEqual(gotNonces, new Set(["out-nonce-conc0001", "out-nonce-conc0002"]));
    const dbCheck = new DatabaseSync(dbPath);
    const rowsCheck = dbCheck.prepare("SELECT replay_key, broker_acked FROM pull_deliveries WHERE replay_key LIKE '%conc000%'").all();
    dbCheck.close();
    assert.equal(rowsCheck.length, 2);
    assert.ok(rowsCheck.every((r) => r.broker_acked === 1));

    // 8. Concurrent initial keypair creation via atomic linkSync produces one winning keypair without replacing it.
    const freshState = path.join(tmpDir, "race-state");
    fs.mkdirSync(freshState, { mode: 0o700 });
    const [h1, h2] = await Promise.all([
      runClient(["hello", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_race_01", "--challenge-file", chalPath, "--state-dir", freshState]),
      runClient(["hello", "--server", srvUrl, "--creds", credsPath, "--session-id", "sess_race_01", "--challenge-file", chalPath, "--state-dir", freshState]),
    ]);
    assert.equal(h1.public_key_pem, h2.public_key_pem);
  } finally {
    server.closeAllConnections?.();
    server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
