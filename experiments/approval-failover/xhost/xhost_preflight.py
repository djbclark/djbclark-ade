"""Preflight for the cross-host approval-failover canary.

    python3 xhost_preflight.py --manifest M.json [--stage plan|provision|run] [--json]
    python3 xhost_preflight.py --manifest M.json --stage provision --render-etcd A
    python3 xhost_preflight.py --manifest M.json --stage run --online pre-start --confirm FIXTURE_ID

Default is offline: it reads the manifest and nothing else. `--online` makes read-only TCP
connects and TLS handshakes to the manifest's fixture endpoints only, and it refuses unless
the manifest is `approved`, unexpired, error-free for the stage, and `--confirm` repeats the
fixture id. It never starts, stops or configures anything; `--render-etcd` only prints argv for
review. Exit codes: 0 ok, 2 manifest errors, 3 online check failed, 4 online refused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import time

import xhost_manifest as xm
from xhost_ledger import cert_pin_ok


def render_etcd_argv(m: dict, role: str) -> list[str]:
    """The authenticated voter command line for one host, for review. Executes nothing."""
    h = m["hosts"][role]
    ip, p, st, cr = h["address"], h["ports"], h["stores"], h["credential_files"]
    host = f"[{ip}]" if ":" in ip else ip
    peers = ",".join(f"n{r}=https://{'[' + x['address'] + ']' if ':' in x['address'] else x['address']}:{x['ports']['ledger_peer']}"
                     for r, x in sorted(m["hosts"].items()))
    cl, pe = f"https://{host}:{p['ledger_client']}", f"https://{host}:{p['ledger_peer']}"
    return ["etcd", "--name", f"n{role}", "--data-dir", st["ledger"],
            "--listen-client-urls", cl, "--advertise-client-urls", cl,
            "--listen-peer-urls", pe, "--initial-advertise-peer-urls", pe,
            "--initial-cluster", peers, "--initial-cluster-token", m["fixture_id"],
            "--cert-file", cr["client_cert"], "--key-file", cr["client_key"],
            "--client-cert-auth", "--trusted-ca-file", cr["ca"],
            "--peer-cert-file", cr["client_cert"], "--peer-key-file", cr["client_key"],
            "--peer-client-cert-auth", "--peer-trusted-ca-file", cr["ca"],
            "--heartbeat-interval", "100", "--election-timeout", "1000", "--log-level", "warn"]


# ---- owned process handles: only a recorded pid whose start time and command still match is signalled

def _ps(pid: int, field: str) -> str:
    out = subprocess.run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    return out.stdout.strip()


def record_process(pid_dir: str, fixture_id: str, role: str, name: str, pid: int) -> dict:
    """Record a process this fixture started. Refuses a pid whose command does not name the fixture id
    (every fixture process carries it in its data dir or cluster token). `lstart` has one-second
    resolution and the check-then-signal window in stop_owned is small but real: the full command
    match and the fixture id make a wrong-process signal require a same-second pid reuse of a
    fixture-named command."""
    if not name.isidentifier():
        raise ValueError("process name must be a plain identifier")
    rec = {"fixture_id": fixture_id, "role": role, "name": name, "pid": pid,
           "started": _ps(pid, "lstart"), "command": _ps(pid, "command")}
    if not rec["started"] or not rec["command"]:
        raise ValueError("process not found")
    if fixture_id not in rec["command"]:
        raise ValueError("command does not name this fixture id: not a fixture process")
    os.makedirs(pid_dir, mode=0o700, exist_ok=True)
    os.chmod(pid_dir, 0o700)
    fd = os.open(os.path.join(pid_dir, f"{name}.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    return rec


def owns(rec: dict, fixture_id: str) -> bool:
    return (rec.get("fixture_id") == fixture_id and isinstance(rec.get("pid"), int) and rec["pid"] > 1
            and _ps(rec["pid"], "lstart") == rec["started"] and _ps(rec["pid"], "command") == rec["command"])


def stop_owned(rec: dict, fixture_id: str, grace: float = 4.0) -> str:
    """SIGTERM then SIGKILL, only for a process this fixture recorded. Anything else is refused."""
    if not owns(rec, fixture_id):
        return "refused: not an owned process (pid reused, other fixture, or gone)"
    os.kill(rec["pid"], signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end:
        if not _ps(rec["pid"], "lstart"):
            return "stopped"
        time.sleep(0.05)
    if owns(rec, fixture_id):
        os.kill(rec["pid"], signal.SIGKILL)
        return "killed"
    return "stopped"


# ---- read-only online probes

def port_open(address: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True
    except OSError:
        return False


def tls_pin_matches(address: str, port: int, pin: str, cert: str | None = None, key: str | None = None,
                    timeout: float = 3.0) -> bool:
    """Handshake only (no request). Pin is the leaf certificate's SHA-256. Pass the fixture client
    cert and key for a listener that requires client certificates; without them, such a listener
    can report a false mismatch (TLS 1.2 rejects the handshake)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # identity = pin, compared below
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if cert and key:
        ctx.load_cert_chain(cert, key)
    try:
        with socket.create_connection((address, port), timeout=timeout) as raw, ctx.wrap_socket(raw) as tls:
            der = tls.getpeercert(binary_form=True)
            return bool(der) and cert_pin_ok(der, pin)
    except (OSError, ssl.SSLError):
        return False


def online_refusal(m: dict, confirm: str | None, stage: str) -> str | None:
    if stage == "plan":
        return "online checks need stage provision or run"
    errors = [f for f in xm.validate(m, stage) if f.severity == "error"]
    if errors:
        return f"manifest has {len(errors)} error(s) at stage {stage}"
    if m["approval"].get("status") != "approved":
        return "approval is not 'approved'"
    if confirm != m["fixture_id"]:
        return "--confirm must repeat the fixture id"
    return None


def online_checks(m: dict, phase: str, probe_open=None, probe_pin=None) -> list[xm.Finding]:
    probe_open = probe_open or port_open  # looked up at call time so a test patch takes effect
    probe_pin = probe_pin or tls_pin_matches
    out: list[xm.Finding] = []
    for role, h in sorted(m["hosts"].items()):
        for name, port in sorted(h["ports"].items()):
            if name == "bootstrap_udp":
                continue  # UDP: not probed by a TCP connect
            is_open = probe_open(h["address"], port)
            if phase == "pre-start" and is_open:
                out.append(xm.Finding("error", "PREEXISTING_LISTENER", f"hosts.{role}.ports.{name}",
                                      "something already listens here; refuse a shared listener"))
            pin = {"ledger_client": h["tls"]["server_cert_sha256"],
                   **(h.get("listener_pins") or {})}.get(name)
            if phase == "post-start" and pin:
                if not probe_pin(h["address"], port, pin):
                    out.append(xm.Finding("error", "PIN_MISMATCH", f"hosts.{role}.ports.{name}",
                                          "no listener, or its certificate does not match the pin"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--stage", choices=xm.STAGES, default="plan")
    ap.add_argument("--online", choices=("pre-start", "post-start"))
    ap.add_argument("--confirm")
    ap.add_argument("--render-etcd", choices=xm.ROLES)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    m = xm.load(a.manifest)
    findings = xm.validate(m, a.stage)
    errors = [f for f in findings if f.severity == "error"]
    code = 2 if errors else 0
    if a.render_etcd and not errors:
        print(" ".join(render_etcd_argv(m, a.render_etcd)))
    if a.online and not errors:
        why = online_refusal(m, a.confirm, a.stage)
        if why:
            findings.append(xm.Finding("error", "ONLINE_REFUSED", "online", why))
            code = 4
        else:
            more = online_checks(m, a.online)
            findings += more
            code = 3 if more else 0
    if a.json:
        print(json.dumps([f.__dict__ for f in findings], indent=1))
    else:
        for f in findings:
            print(f.line())
        print("manifest sha256", hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest()[:16],
              "stage", a.stage, "OK" if code == 0 else f"exit {code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
