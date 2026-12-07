"""Fixture-scoped transport helpers for observable link interruption."""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import ssl
from collections import Counter
from dataclasses import dataclass, replace

import xhost_manifest as manifest
from xhost_ledger import cert_pin_ok
from xhost_preflight import online_refusal


@dataclass(frozen=True)
class Endpoint:
    role: str
    address: str
    port: int

    @property
    def socket(self):
        return self.address, self.port


def fixture_endpoint(config, role, port):
    if role not in manifest.ROLES or type(port) is not int or port in manifest.DENIED_PORTS or not (
        manifest.PORT_RANGE[0] <= port <= manifest.PORT_RANGE[1]
    ):
        raise ValueError("endpoint outside the fixture")
    address = config["hosts"][role]["address"]
    if manifest.private_address(address, config["network"]["allow_cgnat"]):
        raise ValueError("endpoint outside the approved private network")
    return Endpoint(role, str(ipaddress.ip_address(address)), port)


def _unused(config, endpoint):
    if endpoint.port in config["hosts"][endpoint.role]["ports"].values():
        raise ValueError("link endpoint would reuse a service listener")


@dataclass(frozen=True)
class TcpLink:
    ingress: Endpoint
    egress: Endpoint
    target: Endpoint
    expires_at: dt.datetime | None = None

    @classmethod
    def _from_record(cls, config, source_role, ingress_port, target_role, egress_port, listener):
        if source_role == target_role or listener not in ("ledger_client", "ledger_peer", "nats"):
            raise ValueError("TCP link requires distinct roles and a fixture listener")
        target = fixture_endpoint(config, target_role, config["hosts"][target_role]["ports"][listener])
        ingress = fixture_endpoint(config, source_role, ingress_port)
        egress = fixture_endpoint(config, target_role, egress_port)
        _unused(config, ingress)
        _unused(config, egress)
        return cls(ingress, egress, target)


@dataclass(frozen=True)
class TunnelTls:
    context: ssl.SSLContext
    peer_pin: str

    @classmethod
    def create(cls, *, server, ca, cert, key, peer_pin):
        if not manifest.HEX64.fullmatch(peer_pin):
            raise ValueError("tunnel requires a pinned peer leaf")
        purpose = ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH
        context = ssl.create_default_context(purpose, cafile=ca)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_cert_chain(cert, key)
        return cls(context, peer_pin)

    def peer_matches(self, writer):
        ssl_object = writer.get_extra_info("ssl_object")
        return ssl_object is not None and cert_pin_ok(ssl_object.getpeercert(binary_form=True), self.peer_pin)


class TcpProxy:
    """One end of a pinned mTLS tunnel, preserving the underlying service TLS."""

    def __init__(self, link, side, tls, *, timeout=3.0, max_connections=32):
        if side not in ("ingress", "egress"):
            raise ValueError("unknown proxy side")
        self.link, self.side, self.tls = link, side, tls
        self.timeout, self.max_connections = timeout, max_connections
        self.stats = Counter(accepted=0, refused=0, failed=0, bytes_forwarded=0)
        self._active = set()
        self._server = None
        self._closing = False

    async def start(self):
        if self._server is not None or self._closing:
            raise RuntimeError("proxy already started or closed")
        if not _link_open(self.link.expires_at, (self.link.ingress, self.link.egress, self.link.target)):
            raise ValueError("TCP link has no current approval")
        endpoint = self.link.ingress if self.side == "ingress" else self.link.egress
        kwargs = {} if self.side == "ingress" else {
            "ssl": self.tls.context, "ssl_handshake_timeout": self.timeout, "ssl_shutdown_timeout": self.timeout,
        }
        self._server = await asyncio.start_server(self._connect, *endpoint.socket, **kwargs)
        return self

    async def close(self):
        self._closing = True
        if self._server is not None:
            self._server.close()
        tasks = tuple(self._active)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            await asyncio.wait_for(self._server.wait_closed(), self.timeout + 1)

    async def _copy(self, reader, writer):
        while data := await reader.read(65536):
            expires = self.link.expires_at
            if expires is not None and dt.datetime.now(dt.timezone.utc) >= expires:
                return
            writer.write(data)
            await writer.drain()
            self.stats["bytes_forwarded"] += len(data)

    async def _connect(self, incoming, client):
        task = asyncio.current_task()
        upstream = None
        pumps = ()
        accepted = False
        try:
            peer = client.get_extra_info("peername")
            if (self._closing or len(self._active) >= self.max_connections or not peer
                    or not _link_open(self.link.expires_at, (self.link.ingress, self.link.egress, self.link.target))
                    or ipaddress.ip_address(peer[0]) != ipaddress.ip_address(self.link.ingress.address)
                    or (self.side == "egress" and not self.tls.peer_matches(client))):
                self.stats["refused"] += 1
                return
            self._active.add(task)
            kwargs = {}
            endpoint = self.link.target
            if self.side == "ingress":
                endpoint = self.link.egress
                kwargs = {"ssl": self.tls.context, "ssl_handshake_timeout": self.timeout,
                          "ssl_shutdown_timeout": self.timeout,
                          "local_addr": (self.link.ingress.address, 0)}
            reader, upstream = await asyncio.wait_for(
                asyncio.open_connection(*endpoint.socket, **kwargs), self.timeout)
            if self.side == "ingress" and not self.tls.peer_matches(upstream):
                self.stats["refused"] += 1
                return
            accepted = True
            self.stats["accepted"] += 1
            pumps = (asyncio.create_task(self._copy(incoming, upstream)),
                     asyncio.create_task(self._copy(reader, client)))
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for pump in done:
                pump.result()
        except (OSError, TimeoutError):
            self.stats["failed"] += 1
        finally:
            for pump in pumps:
                pump.cancel()
            try:
                await asyncio.gather(*pumps, return_exceptions=True)
            finally:
                for stream in (client, upstream):
                    if stream:
                        if self._closing:
                            stream.transport.abort()
                        else:
                            stream.close()
                self._active.discard(task)
                if accepted:
                    self.stats["closed"] += 1


@dataclass(frozen=True)
class UdpLink:
    peer_a: Endpoint
    peer_b: Endpoint
    relay_a: Endpoint
    relay_b: Endpoint
    expires_at: dt.datetime | None = None

    @classmethod
    def _from_record(cls, config, *, peer_a, peer_b, relay_a, relay_b):
        a = fixture_endpoint(config, "A", peer_a)
        b = fixture_endpoint(config, "B", peer_b)
        ra = fixture_endpoint(config, "C", relay_a)
        rb = fixture_endpoint(config, "C", relay_b)
        for endpoint in (a, b, ra, rb):
            _unused(config, endpoint)
        if ra.port == rb.port:
            raise ValueError("relay needs two distinct listeners")
        if len({ipaddress.ip_address(ep.address).version for ep in (a, b, ra, rb)}) != 1:
            raise ValueError("relay endpoints must share one address family")
        return cls(a, b, ra, rb)


def approved_links(config, confirm):
    """Resolve only declared links whose participating fixture owners are recorded."""
    if online_refusal(config, confirm, "run"):
        raise ValueError("fixture links require an approved run")
    topology = config["link_cut"].get("links")
    if config["link_cut"]["method"] != "authenticated-proxy" or not isinstance(topology, dict) or not topology:
        raise ValueError("missing owner-approved fixture link map")
    expires = dt.datetime.fromisoformat(config["approval"]["expires_at"].replace("Z", "+00:00"))
    links = {}
    assigned = set()
    for name, record in topology.items():
        if not isinstance(name, str) or not manifest.ID_RE.fullmatch(name) or not isinstance(record, dict):
            raise ValueError("invalid fixture link record")
        protocol = record.get("protocol")
        fields = {k: v for k, v in record.items() if k not in ("protocol", "owners")}
        try:
            if protocol == "tcp":
                link = TcpLink._from_record(config, **fields)
                ports = (link.ingress, link.egress)
            elif protocol == "udp":
                link = UdpLink._from_record(config, **fields)
                ports = (link.peer_a, link.peer_b, link.relay_a, link.relay_b)
            else:
                raise ValueError("invalid fixture link protocol")
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid fixture link fields") from exc
        owners = {ep.role: config["hosts"][ep.role]["owner"] for ep in ports}
        if record.get("owners") != owners or any(not isinstance(name, str) or not name.strip()
                                                 for name in owners.values()):
            raise ValueError("missing participating host owner in link approval")
        for port in ports:
            if port in assigned:
                raise ValueError("fixture link port reused across links")
            assigned.add(port)
        links[name] = replace(link, expires_at=expires)
    return links


def _link_open(expires_at, endpoints):
    if expires_at is None:
        # Direct construction is used only by synthetic loopback tests.
        return all(ipaddress.ip_address(ep.address).is_loopback for ep in endpoints)
    return dt.datetime.now(dt.timezone.utc) < expires_at


class _Datagrams(asyncio.DatagramProtocol):
    def __init__(self, expected, send, stats, direction):
        self.expected, self.send, self.stats, self.direction = expected, send, stats, direction

    def datagram_received(self, data, address):
        if address[:2] != self.expected.socket or not self.send(data):
            self.stats["refused"] += 1
            return
        self.stats[self.direction] += 1

    def error_received(self, exc):
        self.stats["failed"] += 1


class UdpRelay:
    """One fixed pair of peer sockets. No broadcast, discovery or dynamic routing."""

    def __init__(self, link):
        self.link = link
        self.stats = Counter(a_to_b=0, b_to_a=0, refused=0, failed=0)
        self._transports = {}

    async def start(self):
        if self._transports:
            raise RuntimeError("relay already started")
        endpoints = (self.link.peer_a, self.link.peer_b, self.link.relay_a, self.link.relay_b)
        if not _link_open(self.link.expires_at, endpoints):
            raise ValueError("UDP link has no current approval")
        loop = asyncio.get_running_loop()

        def protocol(source, destination, output, direction):
            def send(data):
                transport = self._transports.get(output)
                if (transport is None or transport.is_closing() or len(self._transports) != 2
                        or not _link_open(self.link.expires_at, endpoints)):
                    return False
                transport.sendto(data, destination.socket)
                return True
            return _Datagrams(source, send, self.stats, direction)

        try:
            a, _ = await loop.create_datagram_endpoint(
                lambda: protocol(self.link.peer_a, self.link.peer_b, "B", "a_to_b"),
                local_addr=self.link.relay_a.socket)
            self._transports["A"] = a
            b, _ = await loop.create_datagram_endpoint(
                lambda: protocol(self.link.peer_b, self.link.peer_a, "A", "b_to_a"),
                local_addr=self.link.relay_b.socket)
            self._transports["B"] = b
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        for transport in self._transports.values():
            transport.close()
        self._transports.clear()
