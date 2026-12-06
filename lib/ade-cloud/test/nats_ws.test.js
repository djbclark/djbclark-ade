import assert from "node:assert/strict";
import crypto from "node:crypto";
import net from "node:net";
import test from "node:test";
import { connectNats, resolveProxyForUrl } from "../nats-ws.js";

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

test("connectNats over nats:// handles INFO, CONNECT, PING/PONG, HPUB, and request/reply", async () => {
  const received = [];
  const server = net.createServer((sock) => {
    sock.write(`INFO ${JSON.stringify({ server_id: "MOCK", server_name: "mock-nats", version: "2.15.3", proto: 1, headers: true, max_payload: 1048576 })}\r\n`);
    let buf = "";
    sock.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      while (buf.includes("\r\n")) {
        const idx = buf.indexOf("\r\n");
        const line = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        if (line.startsWith("PING")) {
          sock.write("PONG\r\n");
        } else if (line.startsWith("HPUB ")) {
          const parts = line.split(" ");
          const subj = parts[1];
          const total = Number(parts[parts.length - 1]);
          if (buf.length < total + 2) {
            buf = `${line}\r\n${buf}`;
            return;
          }
          const body = buf.slice(0, total);
          buf = buf.slice(total + 2);
          received.push({ subj, body });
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
          received.push({ subj, reply, body });
          if (reply) {
            const resp = JSON.stringify({ echoed: body });
            sock.write(`MSG ${reply} 1 ${Buffer.byteLength(resp)}\r\n${resp}\r\n`);
          }
        }
      }
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  try {
    const nc = await connectNats({ serverUrl: `nats://127.0.0.1:${port}` });
    assert.equal(nc.serverInfo.server_name, "mock-nats");
    nc.publish("ade.cloud.in.sess_test.msg", '{"ok":true}', { headers: { "Nats-Msg-Id": "n-123" } });
    await nc.flush();
    const rep = await nc.request("ade.echo", "hello", { inboxPrefix: "_INBOX.sess_test" });
    assert.deepEqual(JSON.parse(rep.payload.toString("utf8")), { echoed: "hello" });
    nc.close();
    assert.equal(received.length, 2);
    assert.equal(received[0].subj, "ade.cloud.in.sess_test.msg");
    assert.ok(received[0].body.includes("Nats-Msg-Id: n-123"));
  } finally {
    server.close();
  }
});
