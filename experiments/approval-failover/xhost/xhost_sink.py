"""Host C's synthetic SQLite effect sink, with mutual TLS and leaf pinning."""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import re
import socket
import ssl
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import xhost_manifest as manifest
from xhost_ledger import ID_RE, SinkReplyLost, SqliteSink, cert_pin_ok
from xhost_preflight import online_refusal

BODY_LIMIT = 1024
RECEIPT = re.compile(r"[0-9a-f]{32}")


def _effect_id(value):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError("invalid synthetic effect id")
    return value


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding") or not 0 < int(lengths[0]) <= BODY_LIMIT:
                raise ValueError("request size")
            raw = self.rfile.read(int(lengths[0]))
            if len(raw) != int(lengths[0]):
                raise ValueError("truncated request")
            data = json.loads(raw)
            if not isinstance(data, dict) or not self.server.authorized():
                raise ValueError("fixture approval unavailable")
            if (self.path == "/apply" and set(data) == {"fixture_id", "effect_id", "decision"}
                    and data["decision"] in ("allow", "deny") and data["fixture_id"] == self.server.fixture_id):
                effect = _effect_id(data["effect_id"])
            else:
                raise ValueError("invalid request")
        except (OSError, ValueError):
            self._reply(400, {"error": "request refused"})
            return
        try:
            receipt = self.server.sink.apply(effect, data["decision"])
        except SinkReplyLost:
            # SQLite committed. Closing without a response exercises same-ID retry.
            self.close_connection = True
            return
        except ValueError:
            self._reply(409, {"error": "effect conflict"})
            return
        self._reply(200, {"receipt": receipt})


class SinkServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self, endpoint, fixture_id, sink, *, ca, cert, key, client_pin, server_pin, authorized):
        if not manifest.HEX64.fullmatch(client_pin) or not manifest.HEX64.fullmatch(server_pin):
            raise ValueError("invalid sink leaf pin")
        if not cert_pin_ok(ssl.PEM_cert_to_DER_cert(Path(cert).read_text()), server_pin):
            raise ValueError("sink server certificate pin mismatch")
        self.address_family = socket.AF_INET6 if ipaddress.ip_address(endpoint[0]).version == 6 else socket.AF_INET
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.verify_mode = ssl.CERT_REQUIRED
        self.context.load_verify_locations(cafile=ca)
        self.context.load_cert_chain(cert, key)
        self.client_pin = client_pin
        self.fixture_id, self.sink, self.authorized = fixture_id, sink, authorized
        if not self.authorized():
            raise ValueError("fixture approval unavailable")
        super().__init__(endpoint, _Handler)

    def get_request(self):
        sock, address = super().get_request()
        tls = None
        try:
            sock.settimeout(2.0)
            tls = self.context.wrap_socket(sock, server_side=True)
            if not cert_pin_ok(tls.getpeercert(binary_form=True), self.client_pin):
                raise ssl.SSLError("sink client certificate pin mismatch")
        except OSError:
            (tls or sock).close()
            raise
        return tls, address

    def handle_error(self, request, client_address):
        # A lost reply or storage failure must not dump paths or endpoints.
        self.error_count += 1

    error_count = 0


class RemoteSink:
    def __init__(self, endpoint, fixture_id, *, ca, cert, key, server_pin, timeout=2.0):
        if not manifest.HEX64.fullmatch(server_pin):
            raise ValueError("invalid server leaf pin")
        self.context = ssl.create_default_context(cafile=ca)
        self.context.load_cert_chain(cert, key)
        self.endpoint, self.fixture_id, self.server_pin = endpoint, fixture_id, server_pin
        self.timeout = timeout

    def apply(self, effect_id, decision):
        _effect_id(effect_id)
        if decision not in ("allow", "deny"):
            raise ValueError("invalid decision")
        conn = http.client.HTTPSConnection(*self.endpoint, context=self.context, timeout=self.timeout)
        try:
            conn.connect()
            if not cert_pin_ok(conn.sock.getpeercert(binary_form=True), self.server_pin):
                raise ssl.SSLError("sink server certificate pin mismatch")
            conn.request("POST", "/apply", json.dumps({
                "fixture_id": self.fixture_id, "effect_id": effect_id, "decision": decision,
            }), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            if reply.status == 409:
                raise ValueError("effect conflict")
            if reply.status != 200:
                raise SinkReplyLost("no confirmed application reply")
            try:
                data = json.loads(reply.read(BODY_LIMIT + 1))
                receipt = data["receipt"]
                if not isinstance(receipt, str) or not RECEIPT.fullmatch(receipt):
                    raise ValueError("receipt shape")
            except (KeyError, TypeError, ValueError) as exc:
                raise SinkReplyLost("invalid receipt reply") from exc
            return receipt
        except (OSError, http.client.HTTPException) as exc:
            raise SinkReplyLost("no confirmed application reply") from exc
        finally:
            conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--confirm", required=True)
    parser.add_argument("--drop-next-reply", action="store_true",
                        help="simulate one lost reply after a durable synthetic apply")
    args = parser.parse_args()
    config = manifest.load(args.manifest)

    def authorized():
        return online_refusal(config, args.confirm, "run") is None

    if not authorized():
        parser.exit(2, "sink requires a valid approved run manifest and fixture confirmation\n")
    host = config["hosts"]["C"]
    creds = Path(host["stores"]["creds"])
    sink = SqliteSink(Path(host["stores"]["sink"]) / "effects.sqlite", drop_next_reply=args.drop_next_reply)
    with SinkServer((host["address"], host["ports"]["sink"]), config["fixture_id"], sink,
                    ca=host["credential_files"]["ca"], cert=creds / "sink.pem", key=creds / "sink.key",
                    client_pin=(creds / "sink-client.sha256").read_text().strip(),
                    server_pin=host["listener_pins"]["sink"],
                    authorized=authorized) as server:
        while authorized():
            server.timeout = 1.0
            server.handle_request()


if __name__ == "__main__":
    main()
