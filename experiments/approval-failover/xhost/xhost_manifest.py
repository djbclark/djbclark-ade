"""Manifest rules for the cross-host approval-failover canary.

Pure validation: no network, no host contact, no secrets. The loopback runner
(`../real_routes.py`, `../proof.py`) is untouched and still refuses non-loopback
use; this module is the separate, explicit allowlist for a future three-host run.

`validate(manifest, stage, now)` returns a list of `Finding`; a manifest is
usable for a stage only when no finding has severity "error".

Stages:
  plan       paper review: example/placeholder manifests allowed, approval may be "proposed".
  provision  real hosts named, approval "approved" and unexpired, peer pins may still be null.
  run        everything pinned: peer identities, artifact digests, a witness checkpoint.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import pathlib
import posixpath
import re
from dataclasses import dataclass

SCHEMA_VERSION = 1
STAGES = ("plan", "provision", "run")
ROLES = ("A", "B", "C")
MAX_RUNTIME_MINUTES = 240
PORT_RANGE = (20000, 32000)  # below the Linux ephemeral range, above every default service
# Production or shared-service defaults that must never be a fixture listener.
DENIED_PORTS = frozenset({2379, 2380, 4222, 6222, 7422, 7263, 8222, 18796})
# Any key containing one of these is refused: credentials are file paths, never inline values.
FORBIDDEN_KEY_PARTS = ("secret", "token", "passw", "privatekey", "private_key", "seed", "nkey",
                       "apikey", "api_key", "credential_value")
LINK_CUT_METHODS = ("standalone-nodes", "authenticated-proxy")
LINK_OBSERVATIONS = ("proxy-counters", "packet-capture-fixture-ports")
FIXTURE_RE = re.compile(r"^approval-failover-([0-9a-f]{12})$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
ROOT_RE = re.compile(r"^/(?:var/lib|var/tmp|srv|opt)/(approval-failover-[0-9a-f]{12})$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}$")
CGNAT = ipaddress.ip_network("100.64.0.0/10")

PORT_KEYS = ("ledger_client", "ledger_peer")  # every voter
EXTRA_PORTS = {"A": ("nats",), "B": (), "C": ("sink", "bootstrap_udp")}
STORE_KEYS = ("ledger", "nats", "peer", "sink", "pids", "creds")


@dataclass(frozen=True)
class Finding:
    severity: str  # "error" | "info"
    code: str
    where: str
    detail: str

    def line(self) -> str:
        return f"{self.severity.upper()} {self.code} {self.where}: {self.detail}"


def load(path: str | pathlib.Path) -> dict:
    return json.loads(pathlib.Path(path).read_text())


def _walk_keys(node, where=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield f"{where}/{k}", k, v
            yield from _walk_keys(v, f"{where}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk_keys(v, f"{where}[{i}]")


def private_address(text: str, allow_cgnat: bool) -> str | None:
    """None when `text` is an acceptable private IP literal, else the reason."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return "not an IP literal (no DNS names, no discovery)"
    if ip.is_unspecified:
        return "unspecified address (bind to the host's own private address)"
    if ip.is_loopback:
        return "loopback belongs to the loopback fixture, not a cross-host run"
    if ip.is_link_local or ip.is_multicast:
        return "link-local or multicast"
    if ip.version == 4 and ip in CGNAT:
        return None if allow_cgnat else "CGNAT range (set network.allow_cgnat only when approved)"
    if ip.version == 4 and ip.is_private:
        return None
    if ip.version == 6 and ip in ipaddress.ip_network("fc00::/7"):
        return None
    return "not RFC 1918 / ULA private"


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t}


def mac_like(name: str) -> bool:
    """Conservative: any name token that starts or ends with mac/bigmac (macbook, bigmac2, mymac).
    A name check cannot prove a host is not an operator Mac; the online stage must confirm identity."""
    return any(t.startswith(("mac", "bigmac")) or t.endswith(("mac", "bigmac")) for t in _tokens(name))


def _d(x) -> dict:
    return x if isinstance(x, dict) else {}


def _norm_addr(x) -> str:
    try:
        return str(ipaddress.ip_address(x))
    except ValueError:
        return str(x)


def _parse_time(text, errors, where):
    try:
        t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        errors.append(Finding("error", "BAD_TIME", where, "not an ISO-8601 timestamp"))
        return None
    if t.tzinfo is None:
        errors.append(Finding("error", "BAD_TIME", where, "timestamp needs a UTC offset"))
        return None
    return t


def validate(m: dict, stage: str = "plan", now: dt.datetime | None = None) -> list[Finding]:
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {STAGES}")
    now = now or dt.datetime.now(dt.timezone.utc)
    out: list[Finding] = []

    def err(code, where, detail):
        out.append(Finding("error", code, where, detail))

    def info(code, where, detail):
        out.append(Finding("info", code, where, detail))

    if m.get("schema_version") != SCHEMA_VERSION:
        err("SCHEMA", "schema_version", f"expected {SCHEMA_VERSION}")
    for path, key, _ in _walk_keys(m):
        if any(part in key.lower() for part in FORBIDDEN_KEY_PARTS):
            err("INLINE_SECRET_KEY", path, "credentials are file paths under the fixture root, never inline values")

    fid = m.get("fixture_id", "")
    fm = FIXTURE_RE.match(fid) if isinstance(fid, str) else None
    if not fm:
        err("FIXTURE_ID", "fixture_id", "must look like approval-failover-<12 hex>")
    suffix = fm.group(1) if fm else None

    if m.get("example"):
        if stage == "plan":
            info("EXAMPLE", "example", "placeholder manifest: valid for paper review only")
        else:
            err("EXAMPLE", "example", f"an example manifest cannot be used at stage {stage}")

    _approval(_d(m.get("approval")), stage, now, out)

    net = _d(m.get("network"))
    if net.get("public_bootstrap") is not False:
        err("PUBLIC_BOOTSTRAP", "network.public_bootstrap", "must be explicitly false (private bootstrap only)")
    if net.get("discovery") != "explicit-allowlist":
        err("DISCOVERY", "network.discovery", "must be 'explicit-allowlist'")
    allow_cgnat = bool(net.get("allow_cgnat"))

    hosts = _d(m.get("hosts"))
    for key in ("tls.server_cert_sha256", "tls.client_identity"):
        a_, b_ = key.split(".")
        vals = [str(_d(_d(h).get(a_)).get(b_)) for h in hosts.values()]
        if len(vals) != len(set(vals)):
            err("SHARED_" + b_.upper(), f"hosts.*.{key}", "each voter needs its own certificate pin and identity")
    if sorted(hosts) != list(ROLES):
        err("HOST_ROLES", "hosts", "need exactly roles A, B and C")
    _hosts(hosts, suffix, allow_cgnat, stage, out)
    _bus(_d(m.get("nats")), suffix, out)
    _peers(_d(m.get("peers")), stage, out)
    _witness(_d(m.get("witness")), hosts, stage, out)
    _link_cut(_d(m.get("link_cut")), out)
    _artifacts(_d(m.get("artifacts")), stage, out)
    return out


def _approval(a, stage, now, out):
    status = a.get("status")
    if status not in ("proposed", "approved"):
        out.append(Finding("error", "APPROVAL", "approval.status", "must be 'proposed' or 'approved'"))
        return
    if stage == "plan":
        return
    if status != "approved":
        out.append(Finding("error", "APPROVAL", "approval.status", f"stage {stage} needs an approved block"))
        return
    for key in ("approved_by", "scope_ref"):
        if not a.get(key):
            out.append(Finding("error", "APPROVAL", f"approval.{key}", "required"))
    errs: list[Finding] = []
    approved_at = _parse_time(a.get("approved_at"), errs, "approval.approved_at")
    expires = _parse_time(a.get("expires_at"), errs, "approval.expires_at")
    out.extend(errs)
    if approved_at and approved_at > now:
        out.append(Finding("error", "APPROVAL_FUTURE", "approval.approved_at", "approval is dated in the future"))
    if approved_at and expires and expires <= approved_at:
        out.append(Finding("error", "APPROVAL_ORDER", "approval", "expires_at is not after approved_at"))
    if expires and expires <= now:
        out.append(Finding("error", "APPROVAL_EXPIRED", "approval.expires_at", "approval window has ended"))
    if approved_at and expires and (expires - approved_at).total_seconds() > MAX_RUNTIME_MINUTES * 60:
        out.append(Finding("error", "APPROVAL_TOO_LONG", "approval",
                           f"window exceeds {MAX_RUNTIME_MINUTES} minutes"))


def _hosts(hosts, suffix, allow_cgnat, stage, out):
    seen: dict[str, dict[str, str]] = {"host_id": {}, "failure_domain": {}, "address": {}}
    ports_seen: set[tuple[object, int]] = set()
    for role in ROLES:
        h = hosts.get(role)
        if not isinstance(h, dict):
            if role in hosts:
                out.append(Finding("error", "HOST_TYPE", f"hosts.{role}", "must be an object"))
            continue
        w = f"hosts.{role}"
        for key in ("host_id", "failure_domain", "owner"):
            if not h.get(key):
                out.append(Finding("error", "HOST_FIELD", f"{w}.{key}", "required"))
        hid = str(h.get("host_id", ""))
        if not ID_RE.match(hid):
            out.append(Finding("error", "HOST_ID", f"{w}.host_id", "lowercase letters, digits, '-'"))
        if mac_like(hid):
            out.append(Finding("error", "MAC_HOST_BARRED", f"{w}.host_id",
                               "mac/bigmac are barred as canary hosts while the rollout hold is in place"))
        for key in ("host_id", "failure_domain", "address"):
            v = h.get(key)
            if v is not None:
                v = _norm_addr(v) if key == "address" else str(v).strip().lower()
                if v in seen[key]:
                    out.append(Finding("error", "SHARED_" + key.upper(), f"{w}.{key}",
                                       f"same as host {seen[key][v]}: voters need separate failure domains"))
                seen[key][v] = role
        reason = private_address(str(h.get("address", "")), allow_cgnat)
        if reason:
            out.append(Finding("error", "ADDRESS", f"{w}.address", reason))
        root = h.get("fixture_root", "")
        rm = ROOT_RE.match(root) if isinstance(root, str) else None
        if not rm or rm.group(1) != f"approval-failover-{suffix}":
            out.append(Finding("error", "FIXTURE_ROOT", f"{w}.fixture_root",
                               "must be /var/lib|/var/tmp|/srv|/opt/<fixture_id>, exclusive to this run"))
        stores = _d(h.get("stores"))
        want = {k for k in STORE_KEYS}
        if set(stores) != want:
            out.append(Finding("error", "STORES", f"{w}.stores", f"need exactly {sorted(want)}"))
        paths: list[str] = []
        for k, p in stores.items():
            if (not isinstance(p, str) or posixpath.normpath(p) != p or not p.startswith(str(root) + "/")
                    or p == str(root)):
                out.append(Finding("error", "STORE_PATH", f"{w}.stores.{k}",
                                   "must be a normalized path strictly inside this host's fixture_root"))
                continue
            if any(p == q or p.startswith(q + "/") or q.startswith(p + "/") for q in paths):
                out.append(Finding("error", "STORE_SHARED", f"{w}.stores.{k}", "stores must be separate, not nested"))
            paths.append(p)
        ports = _d(h.get("ports"))
        need = set(PORT_KEYS) | set(EXTRA_PORTS[role])
        if set(ports) != need:
            out.append(Finding("error", "PORTS", f"{w}.ports", f"need exactly {sorted(need)}"))
        for k, p in ports.items():
            if isinstance(p, int) and p in DENIED_PORTS:
                out.append(Finding("error", "PRODUCTION_PORT", f"{w}.ports.{k}", f"{p} is a production/default port"))
            if not isinstance(p, int) or isinstance(p, bool) or not PORT_RANGE[0] <= p <= PORT_RANGE[1]:
                out.append(Finding("error", "PORT_RANGE", f"{w}.ports.{k}",
                                   f"integer in {PORT_RANGE[0]}-{PORT_RANGE[1]}"))
                continue
            if (h.get("address"), p) in ports_seen:
                out.append(Finding("error", "SHARED_LISTENER", f"{w}.ports.{k}", "port reused on one address"))
            ports_seen.add((h.get("address"), p))
        tls = _d(h.get("tls"))
        if not HEX64.match(str(tls.get("server_cert_sha256", ""))):
            out.append(Finding("error", "TLS_PIN", f"{w}.tls.server_cert_sha256", "64 hex: pinned leaf certificate"))
        if not ID_RE.match(str(tls.get("client_identity", ""))):
            out.append(Finding("error", "CLIENT_IDENTITY", f"{w}.tls.client_identity", "required identity name"))
        if stage != "plan" and ("TO-BE" in str(h.get("owner", "")).upper() or re.match(r"^0{60}", str(tls.get("server_cert_sha256", "")))):
            out.append(Finding("error", "PLACEHOLDER", w, "placeholder owner or all-zero certificate pin"))
        lp = _d(h.get("listener_pins"))
        extra = {"A": "nats", "C": "sink"}.get(role)
        if set(lp) != ({extra} if extra else set()) or any(not HEX64.match(str(v)) for v in lp.values()):
            out.append(Finding("error", "LISTENER_PINS", f"{w}.listener_pins",
                               f"pinned TLS certificate sha256 for {extra or 'no extra'} listener"
                               if extra else "no extra listener on this host"))
        creds = _d(h.get("credential_files"))
        if set(creds) != {"ca", "client_cert", "client_key"}:
            out.append(Finding("error", "CREDENTIAL_FILES", f"{w}.credential_files",
                               "need ca, client_cert, client_key paths"))
        for k, p in creds.items():
            if not isinstance(p, str) or ".." in p.split("/") or not p.startswith(str(stores.get("creds", "")) + "/"):
                out.append(Finding("error", "CREDENTIAL_PATH", f"{w}.credential_files.{k}",
                                   "path inside this host's stores.creds directory"))


def _bus(n, suffix, out):
    if suffix is None:
        return
    if n.get("subject") != f"fixture.approval.{suffix}":
        out.append(Finding("error", "SUBJECT", "nats.subject", f"must be fixture.approval.{suffix} (no production subjects)"))
    if n.get("stream") != f"FIXTURE_APPROVALS_{suffix}":
        out.append(Finding("error", "STREAM", "nats.stream", f"must be FIXTURE_APPROVALS_{suffix}"))
    if n.get("tls_handshake_first") is not True:
        out.append(Finding("error", "NATS_TLS", "nats.tls_handshake_first",
                           "NATS must be TLS-first so its listener certificate can be pinned"))
    if n.get("auth") != "per-fixture-credentials":
        out.append(Finding("error", "NATS_AUTH", "nats.auth", "must be 'per-fixture-credentials'"))
    if n.get("production_cluster") is not None:
        out.append(Finding("error", "NATS_PRODUCTION", "nats.production_cluster", "no production NATS reference is allowed"))


def _peers(p, stage, out):
    pins = _d(p.get("pins"))
    if set(pins) != {"A", "B"}:
        out.append(Finding("error", "PEER_PINS", "peers.pins", "enroll exactly A (sender) and B (receiver)"))
    for role, pin in pins.items():
        if pin is None:
            if stage == "run":
                out.append(Finding("error", "PEER_UNPINNED", f"peers.pins.{role}", "enroll and pin keys before the run stage"))
            continue
        for k in ("peer_key", "feed_key"):
            if not HEX64.match(str((pin or {}).get(k, ""))):
                out.append(Finding("error", "PEER_PIN", f"peers.pins.{role}.{k}", "64 hex"))
    a, b = pins.get("A"), pins.get("B")
    if isinstance(a, dict) and isinstance(b, dict) and (
            a == b or a.get("peer_key") == b.get("peer_key") or a.get("feed_key") == b.get("feed_key")):
        out.append(Finding("error", "PEER_PIN_SHARED", "peers.pins", "A and B must be distinct identities"))
    if p.get("transport_mode") != "stock-discovery":
        out.append(Finding("error", "PEER_MODE", "peers.transport_mode",
                           "stock-discovery only: a loopback shim cannot qualify this gate"))


def _witness(w, hosts, stage, out):
    if not w:
        out.append(Finding("error", "WITNESS", "witness", "an independent rollback witness is required"))
        return
    if w.get("in_vm_snapshots") is not False:
        out.append(Finding("error", "WITNESS_IN_SNAPSHOT", "witness.in_vm_snapshots", "must be false"))
    voters = {k: [str(_d(hosts.get(r)).get(k, "")).strip().lower() for r in ROLES] for k in ("host_id", "failure_domain")}
    for k in ("host_id", "failure_domain"):
        if not ID_RE.match(str(w.get(k, ""))):
            out.append(Finding("error", "WITNESS_FIELD", f"witness.{k}", "required: the witness must be a named, separate place"))
        if str(w.get(k, "")).strip().lower() in voters[k]:
            out.append(Finding("error", "WITNESS_NOT_INDEPENDENT", f"witness.{k}", "must differ from every voter"))
    if mac_like(str(w.get("host_id", ""))):
        out.append(Finding("error", "MAC_HOST_BARRED", "witness.host_id", "mac/bigmac are barred"))
    age = w.get("max_age_seconds")
    if not isinstance(age, int) or isinstance(age, bool) or not 1 <= age <= 3600:
        out.append(Finding("error", "WITNESS_AGE", "witness.max_age_seconds", "1-3600"))
    cf = w.get("checkpoint_file")
    if cf and (not isinstance(cf, str) or not cf.startswith("/") or posixpath.normpath(cf) != cf):
        out.append(Finding("error", "WITNESS_CHECKPOINT", "witness.checkpoint_file", "absolute normalized path"))
    if stage == "run" and not cf:
        out.append(Finding("error", "WITNESS_CHECKPOINT", "witness.checkpoint_file", "required at run stage"))


def _link_cut(lc, out):
    if lc.get("method") not in LINK_CUT_METHODS:
        out.append(Finding("error", "LINK_CUT_METHOD", "link_cut.method", f"one of {LINK_CUT_METHODS}; never host firewall or Tailscale"))
    if lc.get("scope") != "fixture-processes-only":
        out.append(Finding("error", "LINK_CUT_SCOPE", "link_cut.scope", "must be 'fixture-processes-only'"))
    obs = lc.get("observation") or []
    if not obs or not set(obs) <= set(LINK_OBSERVATIONS):
        out.append(Finding("error", "LINK_OBSERVATION", "link_cut.observation",
                           f"non-empty subset of {LINK_OBSERVATIONS}: record which links really dropped"))


def _artifacts(a, stage, out):
    for name in ("etcd", "nats_server"):
        d = _d(a.get(name))
        if not d.get("version") or not HEX64.match(str(d.get("sha256", ""))):
            out.append(Finding("error", "ARTIFACT", f"artifacts.{name}", "version and 64-hex sha256 required"))
    pf = _d(a.get("peer_fixture"))
    if not HEX40.match(str(pf.get("commit", ""))) or not HEX64.match(str(pf.get("package_lock_sha256", ""))):
        out.append(Finding("error", "ARTIFACT", "artifacts.peer_fixture", "40-hex commit and 64-hex package_lock_sha256"))
    for name in ("python", "node", "nats_py"):
        if not _d(a.get(name)).get("version"):
            out.append(Finding("error", "ARTIFACT", f"artifacts.{name}", "version required"))
    if stage == "run" and not _d(a.get("canary_build")).get("git_sha"):
        out.append(Finding("error", "ARTIFACT", "artifacts.canary_build.git_sha", "record the exact adapter build"))
