"""Generate short-lived fixture credentials in a new private local directory."""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import re
import secrets
import shutil
import ssl
import subprocess
from pathlib import Path

import xhost_manifest as manifest


def _openssl(binary, directory, *args):
    command = subprocess.run([binary, *args], cwd=directory, umask=0o077,
                             capture_output=True, timeout=20, check=False)
    if command.returncode:
        raise RuntimeError(f"fixture OpenSSL {args[0]} failed (exit {command.returncode})")


def _write(path, value):
    with path.open("x") as file:
        file.write(value)


def _leaf(binary, directory, name, identity, usage, ca, address=None):
    if not isinstance(identity, str) or not manifest.ID_RE.fullmatch(identity):
        raise ValueError("invalid fixture identity")
    ext = ("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
           "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n"
           f"extendedKeyUsage={usage}\n")
    if address is not None:
        ext += f"subjectAltName=IP:{ipaddress.ip_address(address)}\n"
    _write(directory / f"{name}.ext", ext)
    _openssl(binary, directory, "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
             "-nodes", "-subj", f"/CN={identity}", "-keyout", f"{name}.key", "-out", f"{name}.csr")
    _openssl(binary, directory, "x509", "-req", "-in", f"{name}.csr", "-CA", ca / "ca.pem",
             "-CAkey", ca / "ca.key", "-set_serial", f"0x{secrets.token_hex(16)}", "-days", "1",
             "-extfile", f"{name}.ext", "-out", f"{name}.pem")
    (directory / f"{name}.csr").unlink()
    (directory / f"{name}.ext").unlink()
    der = ssl.PEM_cert_to_DER_cert((directory / f"{name}.pem").read_text())
    return hashlib.sha256(der).hexdigest()


def render_nats(config, passwords):
    nats, host = config["nats"], config["hosts"]["A"]
    if any(f.severity == "error" for f in manifest.validate(config)):
        raise ValueError("invalid fixture manifest")
    if set(passwords) != {"publisher", "consumer", "observer"} or any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in passwords.values()
    ) or len(set(passwords.values())) != 3:
        raise ValueError("three distinct fixture NATS passwords required")
    stream, subject = nats["stream"], nats["subject"]
    consumer = "executor"
    creds = host["stores"]["creds"]
    return {
        "host": host["address"], "port": host["ports"]["nats"],
        "server_name": config["fixture_id"], "max_payload": 65536,
        "jetstream": {"store_dir": host["stores"]["nats"], "max_mem_store": 8388608,
                      "max_file_store": 67108864},
        "tls": {"cert_file": f"{creds}/nats.pem", "key_file": f"{creds}/nats.key",
                "handshake_first": True},
        "authorization": {"users": [
            {"user": "publisher", "password": passwords["publisher"], "permissions": {
                "publish": [subject], "subscribe": ["_INBOX.>"]}},
            {"user": "consumer", "password": passwords["consumer"], "permissions": {
                "publish": [f"$JS.API.CONSUMER.INFO.{stream}.{consumer}",
                            f"$JS.API.CONSUMER.MSG.NEXT.{stream}.{consumer}",
                            f"$JS.ACK.{stream}.{consumer}.>"], "subscribe": ["_INBOX.>"]}},
            {"user": "observer", "password": passwords["observer"], "permissions": {
                "publish": [f"$JS.API.STREAM.CREATE.{stream}", f"$JS.API.STREAM.INFO.{stream}",
                            f"$JS.API.CONSUMER.DURABLE.CREATE.{stream}.{consumer}",
                            f"$JS.API.CONSUMER.INFO.{stream}.{consumer}"], "subscribe": ["_INBOX.>"]}},
        ]},
    }


def generate(config, output, *, openssl="openssl"):
    if any(f.severity == "error" for f in manifest.validate(config)):
        raise ValueError("invalid fixture manifest")
    binary = shutil.which(openssl)
    if not binary:
        raise ValueError("OpenSSL unavailable")
    output = Path(output).resolve()
    output.mkdir(mode=0o700)
    ca = output / "authority"
    ca.mkdir(mode=0o700)
    _openssl(binary, ca, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
             "-nodes", "-subj", f"/CN={config['fixture_id']}", "-days", "1",
             "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash",
             "-keyout", "ca.key", "-out", "ca.pem")
    pins = {}
    passwords = {user: secrets.token_hex(32) for user in ("publisher", "consumer", "observer")}
    for role in manifest.ROLES:
        directory = output / role
        directory.mkdir(mode=0o700)
        host = config["hosts"][role]
        identity, address = host["tls"]["client_identity"], host["address"]
        shutil.copyfile(ca / "ca.pem", directory / "ca.pem")
        name = role.lower()
        voter_pin = _leaf(binary, directory, name, identity, "serverAuth,clientAuth", ca, address)
        cert_pin = {
            "server_cert_sha256": voter_pin, "listener_pins": {},
            "tunnel_cert_sha256": _leaf(binary, directory, "tunnel", f"tunnel-{name}",
                                       "serverAuth,clientAuth", ca, address),
        }
        if role == "A":
            cert_pin["listener_pins"]["nats"] = _leaf(binary, directory, "nats", "nats", "serverAuth", ca, address)
            _write(directory / "nats.conf", json.dumps(render_nats(config, passwords), indent=2) + "\n")
        if role == "B":
            sink_client_pin = _leaf(binary, directory, "sink-client", "sink-client", "clientAuth", ca)
        if role == "C":
            cert_pin["listener_pins"]["sink"] = _leaf(binary, directory, "sink", "sink", "serverAuth", ca, address)
            _write(directory / "sink-client.sha256", sink_client_pin + "\n")
        user = {"A": "publisher", "B": "consumer", "C": "observer"}[role]
        _write(directory / "nats-auth.json", json.dumps({"user": user, "password": passwords[user]}) + "\n")
        for path in directory.iterdir():
            path.chmod(0o600)
        cert_pin["credential_files"] = {
            "ca": f"{host['stores']['creds']}/ca.pem",
            "client_cert": f"{host['stores']['creds']}/{name}.pem",
            "client_key": f"{host['stores']['creds']}/{name}.key",
        }
        pins[role] = cert_pin
    _write(output / "manifest-pins.json", json.dumps(pins, indent=2) + "\n")
    return pins


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        generate(manifest.load(args.manifest), args.output)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        parser.exit(2, f"fixture credential generation failed: {exc}\n")
    print("Generated local fixture credentials and manifest pins.")


if __name__ == "__main__":
    main()
