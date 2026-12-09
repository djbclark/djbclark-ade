"""Local synthetic checks for the canary's offline components."""
import asyncio
import datetime as dt
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import xhost_capture as capture
import xhost_credentials as credentials
import xhost_controller as controller
import xhost_links as links
import xhost_offline_roles as offline_roles
import xhost_scenarios as scenarios
import xhost_sink as sink
import xhost_witness as witness
from test_xhost import FID, NOW, envelope, example, good
from test_xhost import rig as rig
from xhost_ledger import SinkReplyLost, SqliteSink, State, Witness
import xhost_preflight as preflight


def test_scenario_plan_and_fail_closed_cleanup():
    config = good("run")
    assert [step["name"] for step in scenarios.plan(example())["steps"]] == [
        "0", "1", "2a", "2b", "3", "4a", "4b", "5a", "5b", "6",
    ]
    calls = []

    def run(case, deadline):
        calls.append(case.name)
        if case.name == "0":
            return {"stock_discovery": False}
        return dict(case.expected)

    report = scenarios.run_synthetic(config, run, timeout_seconds=60)
    assert calls == ["0", "6"]
    assert report["status"] == "failed"
    assert report["steps"][0]["reason"] == "required observation missing or different: stock_discovery"
    assert report["steps"][1]["status"] == "verified-synthetic"


def test_scenario_validates_native_peer_pins_and_original_id():
    config = good("run")

    def run(case, deadline):
        return {**dict(case.expected), "readies": {
            role: {"peerKey": pins["peer_key"], "feedKey": pins["feed_key"]}
            for role, pins in config["peers"]["pins"].items()
        }, "isolated_result": State.COMMIT_UNKNOWN.value}

    assert scenarios.run_synthetic(config, run, timeout_seconds=60)["status"] == "verified-synthetic"

    def changed_id(case, deadline):
        evidence = run(case, deadline)
        if case.name == "4b":
            evidence["same_decision_id"] = False
        return evidence

    result = scenarios.run_synthetic(config, changed_id, timeout_seconds=60)
    assert result["status"] == "failed"
    assert [item["step"] for item in result["steps"]][-2:] == ["4b", "6"]


def test_action_driver_stops_before_delivery_without_private_bootstrap():
    config = good("run")
    calls = []

    def invoke(case, action, deadline):
        calls.append((case, action.role, action.operation))
        if action.operation == "inspect-stock-peer":
            keys = config["peers"]["pins"][action.role]
            return {"stock_discovery": True, "ready": {"peerKey": keys["peer_key"], "feedKey": keys["feed_key"]}}
        return {key: True for key in action.observes} if case == "6" else {}

    result = scenarios.run_actions(config, invoke, timeout_seconds=60)
    assert result["status"] == "failed"
    assert calls == [("0", "A", "inspect-stock-peer"), ("0", "B", "inspect-stock-peer"),
                     ("0", "C", "verify-private-bootstrap"), ("6", "controller", "stop-owned-processes"),
                     ("6", "controller", "check-ports-and-baseline")]
    assert result["steps"][1]["status"] == "verified-synthetic"


def test_action_driver_passes_exact_observations_and_shares_case_ids():
    config = good("run")
    exercised = []
    steps = {case.name: case for case in (*scenarios.SCENARIOS, scenarios.CLEANUP)}
    actions = [(step, act) for step, records in scenarios.ACTIONS.items() for act in records]

    def invoke(case, action, deadline):
        step, expected_action = actions[len(exercised)]
        assert action == expected_action
        exercised.append((step, case))
        if action.operation == "inspect-stock-peer":
            keys = config["peers"]["pins"][action.role]
            return {"stock_discovery": True, "ready": {"peerKey": keys["peer_key"], "feedKey": keys["feed_key"]}}
        expected = {**scenarios.ACTION_EXPECTED, **dict(steps[step].expected),
                    "isolated_result": State.NO_QUORUM.value}
        return {key: expected[key] for key in action.observes}

    result = scenarios.run_actions(config, invoke, timeout_seconds=60)
    assert result["status"] == "verified-synthetic"
    assert {case for step, case in exercised if step in ("2a", "2b")} == {"2"}
    assert {case for step, case in exercised if step in ("5a", "5b")} == {"5"}


def test_offline_role_adapters_execute_all_scenarios_and_cleanup(tmp_path):
    config = good("run")
    roles = offline_roles.OfflineScenarioRoles(config, tmp_path / "offline-witness")
    observations = []

    def invoke(case_id, action, deadline):
        result = roles(case_id, action, deadline)
        observations.append((case_id, action.operation, result))
        return result

    result = scenarios.run_actions(config, invoke, timeout_seconds=60)

    assert result["status"] == "verified-synthetic", result["steps"]
    assert [item["step"] for item in result["steps"]] == [
        "0", "1", "2a", "2b", "3", "4a", "4b", "5a", "5b", "6",
    ]
    assert all(item["status"] == "verified-synthetic" for item in result["steps"])
    records = {(case, operation): value for case, operation, value in observations}
    assert records[("2", "count-receipts-and-effects")] == {"receipts": 1, "effects": 1}
    assert records[("3", "probe-isolated-voter")]["isolated_result"] == State.NO_QUORUM.value
    assert records[("5", "probe-stale-worker")]["stale_worker"] == State.STALE.value
    assert records[("5", "probe-quarantine")]["restored_ledger"] == State.QUARANTINED.value
    assert records[("6", "check-ports-and-baseline")]["fixture_ports_closed"] is True


def test_local_controller_starts_owned_role_and_cleans_only_fixture(monkeypatch):
    # The current host test exercises the process lifecycle API; Linux-specific
    # procps output remains covered only by the separately authorized Linux run.
    monkeypatch.setattr(controller, "IS_LINUX", True)
    fixture_id = "approval-failover-" + uuid.uuid4().hex[:12]
    root = "/var/tmp/" + fixture_id
    ctl = controller.LocalFixtureController(fixture_id, root)
    bystander = None
    decoy = None
    prepared = False
    try:
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        bystander_start = preflight._ps(bystander.pid, "lstart")
        bystander_command = preflight._ps(bystander.pid, "command")
        decoy = socket.socket()
        decoy.bind(("127.0.0.1", 0))
        decoy.listen()
        fixture_listener = socket.socket()
        for fixture_port in range(25000, 32001):
            try:
                fixture_listener.bind(("127.0.0.1", fixture_port))
                break
            except OSError:
                continue
        else:
            raise RuntimeError("no free test fixture port")
        fixture_listener.close()
        executable_hash = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
        argv = [sys.executable, "-c",
                "import socket,sys,time; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',int(sys.argv[2]))); s.listen(); time.sleep(60)",
                fixture_id, str(fixture_port)]
        ctl.prepare()
        prepared = True
        started = ctl.start_roles({"A": [{"name": "voter", "argv": argv,
                                           "executable_sha256": executable_hash,
                                           "ports": [fixture_port]}]})
        assert started["A"][0]["fixture_id"] == fixture_id
        assert preflight.owns(started["A"][0], fixture_id)
        deadline = time.monotonic() + 3
        while not controller._port_open(fixture_port) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert controller._port_open(fixture_port), (root + "/logs/voter.log", Path(root, "logs", "voter.log").read_text())

        result = ctl.cleanup()
        assert result["root_removed"] is True
        assert result["ports_closed"] == [fixture_port]
        assert result["host_baseline"] == "not_observed"
        assert preflight._ps(bystander.pid, "lstart") == bystander_start
        assert preflight._ps(bystander.pid, "command") == bystander_command
        assert controller._port_open(decoy.getsockname()[1])
    finally:
        if "fixture_listener" in locals():
            fixture_listener.close()
        if prepared and Path(root).exists():
            try:
                ctl.cleanup()
            except (OSError, RuntimeError, ValueError):
                pass
        if bystander is not None:
            bystander.terminate()
            bystander.wait(timeout=3)
        if decoy is not None:
            decoy.close()


def test_local_controller_rolls_back_earlier_roles_after_pin_failure(monkeypatch):
    monkeypatch.setattr(controller, "IS_LINUX", True)
    fixture_id = "approval-failover-" + uuid.uuid4().hex[:12]
    root = "/var/tmp/" + fixture_id
    ctl = controller.LocalFixtureController(fixture_id, root)
    executable_hash = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    argv = [sys.executable, "-c", "import time; time.sleep(60)", fixture_id]
    try:
        ctl.prepare()
        with pytest.raises(ValueError, match="does not match pin"):
            ctl.start_roles({
                "A": [{"name": "voter", "argv": argv, "executable_sha256": executable_hash}],
                "B": [{"name": "ledger", "argv": argv, "executable_sha256": "0" * 64}],
            })
        record = json.loads(Path(root, "pids", "voter.json").read_text())
        assert not preflight._ps(record["pid"], "lstart")
        assert Path(root).is_dir()
        assert ctl.cleanup()["root_removed"] is True
    finally:
        if Path(root).exists():
            try:
                ctl.cleanup()
            except (OSError, RuntimeError, ValueError):
                pass


def test_witness_observes_each_commit_and_receipt_and_refuses_restore(rig):
    store, ledger, local_sink, root = rig
    checkpoint_dir = root / "outside"
    checkpoint_dir.mkdir(mode=0o700)
    writer = witness.WitnessWriter(checkpoint_dir, FID, clock=lambda: NOW)
    snapshot = store.snapshot()
    assert writer.advance(ledger)["commit_count"] == 0
    env = envelope()
    assert ledger.commit(env, "peer").state is State.COMMITTED
    assert writer.advance(ledger)["commit_count"] == 1
    assert ledger.execute(env, local_sink).state is State.RECEIPT_RECORDED
    assert writer.advance(ledger)["receipt_count"] == 1
    stored = writer.path.read_bytes()
    store.restore(snapshot)
    store.rev += 1000
    with pytest.raises(ValueError, match="rollback"):
        writer.advance(ledger)
    assert writer.path.read_bytes() == stored
    current = Witness.from_json(stored, 60)
    assert current.gate(FID, 1, 0, store.rev, 0, NOW).state is State.QUARANTINED
    assert stat.S_IMODE(writer.path.stat().st_mode) == 0o600


@pytest.mark.parametrize("value", [-1, True, "1"])
def test_witness_rejects_coerced_count(value, rig):
    _, ledger, _, _ = rig
    payload = {"fixture_id": FID, **witness.observe(ledger), "issued_at": NOW.isoformat()}
    payload["receipt_count"] = value
    with pytest.raises(ValueError, match="receipt_count"):
        Witness.from_json(json.dumps(payload), 60)


@pytest.fixture(scope="module")
def issued(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL required")
    directory = tmp_path_factory.mktemp("credentials") / "fixture"
    return directory, credentials.generate(example(), directory)


def test_fixture_material_and_nats_config(issued):
    root, pins = issued
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    auth = json.loads((root / "A" / "nats.conf").read_text())
    assert auth["tls"]["handshake_first"] is True
    assert auth["host"] == example()["hosts"]["A"]["address"]
    usernames = {"A": "publisher", "B": "consumer", "C": "observer"}
    for role, user in usernames.items():
        client = json.loads((root / role / "nats-auth.json").read_text())
        assert client == {k: row[k] for row in auth["authorization"]["users"]
                          if row["user"] == user for k in ("user", "password")}
        assert pins[role]["tunnel_cert_sha256"]
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (root / role).iterdir())
        assert not (root / role / "ca.key").exists()
    with pytest.raises(FileExistsError):
        credentials.generate(example(), root)


def test_remote_sink_lost_reply_is_idempotent(issued, tmp_path):
    root, _ = issued
    ca = root / "authority"
    server_pin = credentials._leaf(shutil.which("openssl"), tmp_path, "local-sink", "test-sink",
                                   "serverAuth", ca, "127.0.0.1")
    model = SqliteSink(tmp_path / "effects.db", drop_next_reply=True)
    with sink.SinkServer(("127.0.0.1", 0), FID, model, ca=ca / "ca.pem",
                         cert=tmp_path / "local-sink.pem", key=tmp_path / "local-sink.key",
                         client_pin=(root / "C" / "sink-client.sha256").read_text().strip(),
                         server_pin=server_pin, authorized=lambda: True) as server:
        wait = threading.Thread(target=server.serve_forever, daemon=True)
        wait.start()
        try:
            authorized = sink.RemoteSink(server.server_address, FID, ca=ca / "ca.pem",
                                         cert=root / "B" / "sink-client.pem",
                                         key=root / "B" / "sink-client.key", server_pin=server_pin)
            with pytest.raises(SinkReplyLost):
                authorized.apply("synthetic-effect", "allow")
            receipt = authorized.apply("synthetic-effect", "allow")
            assert authorized.apply("synthetic-effect", "allow") == receipt
            assert model.count("synthetic-effect") == 1
            with pytest.raises(ValueError, match="conflict"):
                authorized.apply("synthetic-effect", "deny")
            unpinned = sink.RemoteSink(server.server_address, FID, ca=ca / "ca.pem",
                                      cert=root / "A" / "a.pem", key=root / "A" / "a.key", server_pin=server_pin)
            with pytest.raises(SinkReplyLost):
                unpinned.apply("refused", "allow")
            assert model.count("refused") == 0
        finally:
            server.shutdown()
            wait.join(timeout=2)


def link_config():
    m = good("run")
    m["link_cut"]["links"] = {
        "bus": {"protocol": "tcp", "owners": {"A": "owner-a", "B": "owner-b"},
                "source_role": "B", "target_role": "A", "listener": "nats",
                "ingress_port": 25010, "egress_port": 25011},
        "peer": {"protocol": "udp", "owners": {role: f"owner-{role.lower()}" for role in "ABC"},
                 "peer_a": 25012, "peer_b": 25012, "relay_a": 25013, "relay_b": 25014},
    }
    return m


def test_links_require_exact_approved_map_and_unused_ports():
    with pytest.raises(ValueError, match="approved"):
        links.approved_links(example(), FID)
    with pytest.raises(ValueError, match="link map"):
        links.approved_links(good("run"), FID)
    m = link_config()
    link = links.approved_links(m, FID)["bus"]
    assert link.target.port == m["hosts"]["A"]["ports"]["nats"]
    expired = replace(link, expires_at=NOW - dt.timedelta(seconds=1))
    with pytest.raises(ValueError, match="no current approval"):
        asyncio.run(links.TcpProxy(expired, "ingress", None).start())
    record = m["link_cut"]["links"]["bus"]
    record["owners"] = {"A": "owner-a"}
    with pytest.raises(ValueError, match="host owner"):
        links.approved_links(m, FID)
    record["owners"]["B"] = "owner-b"
    record["ingress_port"] = 23791
    with pytest.raises(ValueError, match="service listener"):
        links.approved_links(m, FID)
    record["ingress_port"] = 25012
    with pytest.raises(ValueError, match="reused"):
        links.approved_links(m, FID)
    record["ingress_port"] = 25010
    m["link_cut"]["links"]["peer"]["relay_b"] = 25013
    with pytest.raises(ValueError, match="distinct"):
        links.approved_links(m, FID)


def test_tcp_tunnel_checks_both_leaf_pins_and_forwards(issued, tmp_path):
    root, _ = issued
    ca = root / "authority"
    pins = {
        name: credentials._leaf(shutil.which("openssl"), tmp_path, name, name, "serverAuth,clientAuth",
                                ca, "127.0.0.1")
        for name in ("ingress", "egress")
    }

    def tls(side, peer_pin):
        return links.TunnelTls.create(server=side == "egress", ca=ca / "ca.pem",
                                      cert=tmp_path / f"{side}.pem", key=tmp_path / f"{side}.key",
                                      peer_pin=peer_pin)

    async def check():
        delivered = []

        async def echo(reader, writer):
            try:
                data = await reader.readexactly(7)
                delivered.append(data)
                writer.write(data)
                await writer.drain()
                await reader.read(1)
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(echo, "127.0.0.1", 0) as target:
            entry = links.Endpoint("A", "127.0.0.1", 0)
            service = links.Endpoint("B", *target.sockets[0].getsockname())
            link = links.TcpLink(entry, links.Endpoint("B", "127.0.0.1", 0), service)
            egress = await links.TcpProxy(link, "egress", tls("egress", pins["ingress"])).start()
            try:
                link = replace(link, egress=links.Endpoint("B", *egress._server.sockets[0].getsockname()))
                for pin, expected in ((pins["egress"], b"fixture"), ("0" * 64, b"")):
                    ingress = await links.TcpProxy(link, "ingress", tls("ingress", pin)).start()
                    try:
                        reader, writer = await asyncio.open_connection(*ingress._server.sockets[0].getsockname())
                        writer.write(b"fixture")
                        await writer.drain()
                        assert await asyncio.wait_for(reader.read(7), 3) == expected
                        if expected:
                            await asyncio.wait_for(ingress.close(), 1)
                            assert await asyncio.wait_for(reader.read(1), 1) == b""
                        writer.close()
                        await writer.wait_closed()
                    finally:
                        await ingress.close()
                assert delivered == [b"fixture"]
            finally:
                await egress.close()
    asyncio.run(check())


def test_tcp_close_aborts_streams_during_handler_cleanup(monkeypatch):
    async def check():
        draining = asyncio.Event()
        aborted = []
        peer = ("127.0.0.1", 1234)
        client = SimpleNamespace(get_extra_info=lambda key: peer,
                                 transport=SimpleNamespace(abort=lambda: aborted.append("client")))
        upstream = SimpleNamespace(transport=SimpleNamespace(abort=lambda: aborted.append("upstream")))

        async def connect(*args, **kwargs):
            return None, upstream

        async def pump(reader, writer):
            if writer is client:
                try:
                    await asyncio.Future()
                finally:
                    draining.set()
                    await asyncio.Future()

        endpoint = links.Endpoint("A", "127.0.0.1", 1234)
        proxy = links.TcpProxy(links.TcpLink(endpoint, endpoint, endpoint), "ingress",
                               SimpleNamespace(context=None, peer_matches=lambda writer: True))
        monkeypatch.setattr(proxy, "_copy", pump)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        handler = asyncio.create_task(proxy._connect(None, client))
        await asyncio.wait_for(draining.wait(), 1)
        await asyncio.wait_for(proxy.close(), 1)
        assert handler.done()
        assert aborted == ["client", "upstream"]
        assert not proxy._active
    asyncio.run(check())


def test_udp_passes_only_enrolled_sockets_and_closes():
    async def check():
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as a, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as b, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
            for sock in (a, b, stranger):
                sock.bind(("127.0.0.1", 0))
                sock.setblocking(False)
            link = links.UdpLink(links.Endpoint("A", *a.getsockname()),
                                 links.Endpoint("B", *b.getsockname()),
                                 links.Endpoint("C", "127.0.0.1", 0),
                                 links.Endpoint("C", "127.0.0.1", 0))
            relay = await links.UdpRelay(link).start()
            try:
                port_a = relay._transports["A"].get_extra_info("sockname")
                port_b = relay._transports["B"].get_extra_info("sockname")
                await loop.sock_sendto(stranger, b"refused", port_a)
                await loop.sock_sendto(a, b"fixture", port_a)
                assert await asyncio.wait_for(loop.sock_recvfrom(b, 64), 2) == (b"fixture", port_b)
                await loop.sock_sendto(b, b"return", port_b)
                assert await asyncio.wait_for(loop.sock_recvfrom(a, 64), 2) == (b"return", port_a)
                assert relay.stats["refused"] == relay.stats["a_to_b"] == relay.stats["b_to_a"] == 1
            finally:
                relay.close()
            assert not relay._transports
    asyncio.run(check())


def test_capture_scopes_both_directions_and_exports_only_counts():
    config = link_config()
    grant = capture.CaptureGrant(FID, "A", "owner-a", "eth0", NOW + dt.timedelta(seconds=61), "peer", "peer-a")
    plan = capture.capture_plan(config, FID, grant, seconds=60, now=NOW)
    a, b = plan.source, plan.destination
    assert f"src host {a.address} and src port {a.port}" in plan.argv[-1]
    data = [f"100.000001 IP {a.address}.{a.port} > {b.address}.{b.port}: UDP, length 5",
            f"101.000002 IP {b.address}.{b.port} > {a.address}.{a.port}: UDP, length 3",
            f"102.000003 IP {b.address}.{b.port} > {a.address}.25999: UDP, length 2"]
    assert capture.summarize(plan, data) == {"forward_packets": 1, "reverse_packets": 1,
                                             "elapsed_seconds": 1.000001}
    with pytest.raises(ValueError, match="grant"):
        capture.capture_plan(config, FID, grant, seconds=62, now=NOW)
    with pytest.raises(ValueError, match="approved link segment"):
        capture.capture_plan(config, FID, replace(grant, segment="tunnel"), seconds=60, now=NOW)
    with pytest.raises(ValueError, match="host-owner grant"):
        capture.capture_plan(config, FID, replace(grant, host_role="B", owner="owner-b"), seconds=60, now=NOW)
