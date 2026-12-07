"""Render bounded packet-metadata capture plans for named fixture links."""
from __future__ import annotations

import datetime as dt
import ipaddress
import math
import re
from dataclasses import dataclass

import xhost_manifest as manifest
from xhost_links import Endpoint, fixture_endpoint
from xhost_preflight import online_refusal

INTERFACE = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,31}")
PACKET = re.compile(r"^([0-9]+\.[0-9]+) IP6? (\S+) > (\S+): ")


@dataclass(frozen=True)
class CaptureGrant:
    fixture_id: str
    host_role: str
    owner: str
    interface: str
    expires_at: dt.datetime


@dataclass(frozen=True)
class CapturePlan:
    argv: tuple[str, ...]
    seconds: int
    source: Endpoint
    destination: Endpoint
    fixed_source_port: bool


def capture_plan(config, confirm, grant, *, source, destination, protocol, fixed_source_port,
                 seconds, packet_limit=1000, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    if online_refusal(config, confirm, "run") or any(
        f.severity == "error" for f in manifest.validate(config, "run", now=now)
    ):
        raise ValueError("capture requires an approved fixture run")
    approval_end = dt.datetime.fromisoformat(config["approval"]["expires_at"].replace("Z", "+00:00"))
    if (grant.fixture_id != config["fixture_id"] or grant.host_role not in (source.role, destination.role)
            or grant.owner != config["hosts"][grant.host_role]["owner"]
            or not INTERFACE.fullmatch(grant.interface) or grant.interface == "any"
            or grant.expires_at.utcoffset() is None
            or type(seconds) is not int or not 1 <= seconds <= 120
            or now + dt.timedelta(seconds=seconds) > min(grant.expires_at, approval_end)):
        raise ValueError("capture requires a current host-owner grant and named interface")
    if (protocol not in ("tcp", "udp") or type(fixed_source_port) is not bool
            or (protocol == "udp" and not fixed_source_port)
            or type(packet_limit) is not int or not 1 <= packet_limit <= 10000
            or source.role == destination.role
            or source != fixture_endpoint(config, source.role, source.port)
            or destination != fixture_endpoint(config, destination.role, destination.port)):
        raise ValueError("capture requires a bounded fixture link")
    # A TCP source may use an ephemeral port. The destination service port and
    # both fixture addresses always constrain the filter in both directions.
    src_port = f" and src port {source.port}" if fixed_source_port else ""
    dst_port = f" and dst port {source.port}" if fixed_source_port else ""
    forward = f"src host {source.address}{src_port} and dst host {destination.address} and dst port {destination.port}"
    reverse = f"src host {destination.address} and src port {destination.port} and dst host {source.address}{dst_port}"
    bpf = f"{protocol} and (({forward}) or ({reverse}))"
    # Run with the owner's existing capture access and an external time limit.
    # This command emits timestamps and headers only and never writes a pcap.
    return CapturePlan(("tcpdump", "-p", "-nn", "-q", "-l", "-tt", "-s", "96", "-i", grant.interface,
                        "-c", str(packet_limit), "--", bpf), seconds, source, destination, fixed_source_port)


def _packet_endpoint(value):
    address, port = value.rsplit(".", 1)
    return str(ipaddress.ip_address(address)), int(port)


def summarize(plan, lines):
    """Count matching packets and report the elapsed interval without endpoints."""
    forward = reverse = 0
    first = last = None
    for line in lines:
        match = PACKET.match(line)
        if not match:
            continue
        try:
            time, sender, receiver = match.groups()
            timestamp = float(time)
            a, b = _packet_endpoint(sender), _packet_endpoint(receiver)
        except ValueError:
            continue
        if not math.isfinite(timestamp):
            continue
        if b == plan.destination.socket and a[0] == plan.source.address and (
            not plan.fixed_source_port or a[1] == plan.source.port
        ):
            forward += 1
        elif a == plan.destination.socket and b[0] == plan.source.address and (
            not plan.fixed_source_port or b[1] == plan.source.port
        ):
            reverse += 1
        else:
            continue
        first = timestamp if first is None else min(first, timestamp)
        last = timestamp if last is None else max(last, timestamp)
    return {"forward_packets": forward, "reverse_packets": reverse,
            "elapsed_seconds": None if first is None else round(last - first, 6)}
