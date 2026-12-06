"""Focused synthetic tests for the cross-host adapter, manifest rules and preflight.

No real host, no production service, no external network. The TLS tests run a throwaway
fake etcd JSON gateway on 127.0.0.1 inside this process; they test the adapter, not etcd.
"""
import copy
import datetime as dt
import http.server
import json
import pathlib
import shutil
import ssl
import subprocess
import sys
import threading

import pytest

import xhost_ledger as xl
import xhost_manifest as xm
import xhost_preflight as xp

HERE = pathlib.Path(__file__).resolve().parent
NOW = dt.datetime.now(dt.timezone.utc)


def at(hours):
    return (NOW + dt.timedelta(hours=hours)).isoformat()
FID = "approval-failover-0123456789ab"


def example():
    return json.loads((HERE / "manifest.example.json").read_text())


def good(stage="provision"):
    m = example()
    m["example"] = False
    for i, (role, h) in enumerate(sorted(m["hosts"].items())):
        h["owner"] = f"owner-{role.lower()}"
        h["tls"]["server_cert_sha256"] = f"{i + 1:x}" * 64
        h["listener_pins"] = {k: f"{i + 5:x}" * 64 for k in h["listener_pins"]}
    m["approval"] = {"status": "approved", "approved_by": "operator", "scope_ref": "synthetic-ref",
                     "approved_at": at(-1), "expires_at": at(2)}
    if stage == "run":
        m["peers"]["pins"] = {"A": {"peer_key": "a" * 64, "feed_key": "b" * 64},
                              "B": {"peer_key": "c" * 64, "feed_key": "d" * 64}}
        m["witness"]["checkpoint_file"] = "/var/tmp/witness/checkpoint.json"
        m["artifacts"]["canary_build"] = {"git_sha": "c" * 40}
    return m


def codes(m, stage):
    return {f.code for f in xm.validate(m, stage, NOW) if f.severity == "error"}


# ------------------------------------------------------------------ manifest

def test_example_is_plan_only():
    assert codes(example(), "plan") == set()
    assert {"EXAMPLE", "APPROVAL"} <= codes(example(), "provision")


def test_good_manifest_passes_provision_and_run():
    assert codes(good(), "provision") == set()
    assert codes(good("run"), "run") == set()


def test_run_needs_pins_witness_checkpoint_and_build():
    c = codes(good(), "run")
    assert {"PEER_UNPINNED", "WITNESS_CHECKPOINT", "ARTIFACT"} <= c


def _set(path, value):
    def f(m):
        d = m
        for k in path[:-1]:
            d = d[k]
        d[path[-1]] = value
    return f


def _delete_port(m):
    m["hosts"]["B"]["ports"]["ledger_client"] = 4222


@pytest.mark.parametrize("mutate,code", [
    (_set(["hosts", "A", "address"], "127.0.0.1"), "ADDRESS"),
    (_set(["hosts", "A", "address"], "8.8.8.8"), "ADDRESS"),
    (_set(["hosts", "A", "address"], "canary-a.example.org"), "ADDRESS"),
    (_set(["hosts", "A", "address"], "0.0.0.0"), "ADDRESS"),
    (_set(["hosts", "A", "address"], "100.100.1.1"), "ADDRESS"),
    (_set(["hosts", "B", "address"], "10.255.255.11"), "SHARED_ADDRESS"),
    (_set(["hosts", "B", "failure_domain"], "domain-1"), "SHARED_FAILURE_DOMAIN"),
    (_set(["hosts", "C", "host_id"], "bigmac"), "MAC_HOST_BARRED"),
    (_set(["hosts", "C", "host_id"], "my-mac"), "MAC_HOST_BARRED"),
    (_delete_port, "PRODUCTION_PORT"),
    (_set(["hosts", "A", "ports", "nats"], 40000), "PORT_RANGE"),
    (_set(["hosts", "A", "ports", "nats"], 23791), "SHARED_LISTENER"),
    (_set(["network", "public_bootstrap"], True), "PUBLIC_BOOTSTRAP"),
    (_set(["network", "discovery"], "dht-public"), "DISCOVERY"),
    (_set(["nats", "subject"], "ade.approval"), "SUBJECT"),
    (_set(["nats", "stream"], "AGENTS"), "STREAM"),
    (_set(["nats", "production_cluster"], "nats://prod.internal:4222"), "NATS_PRODUCTION"),
    (_set(["hosts", "A", "stores", "ledger"], "/var/lib/etcd"), "STORE_PATH"),
    (_set(["hosts", "A", "stores", "nats"], "/var/tmp/approval-failover-0123456789ab/ledger"), "STORE_SHARED"),
    (_set(["hosts", "A", "fixture_root"], "/var/lib/etcd"), "FIXTURE_ROOT"),
    (_set(["hosts", "A", "tls", "token"], "abc"), "INLINE_SECRET_KEY"),
    (_set(["hosts", "A", "credential_files", "client_key"], "/etc/ssl/private/key"), "CREDENTIAL_PATH"),
    (_set(["hosts", "A", "tls", "server_cert_sha256"], "00"), "TLS_PIN"),
    (_set(["witness", "in_vm_snapshots"], True), "WITNESS_IN_SNAPSHOT"),
    (_set(["witness", "failure_domain"], "domain-2"), "WITNESS_NOT_INDEPENDENT"),
    (_set(["witness", "host_id"], "bigmac-witness"), "MAC_HOST_BARRED"),
    (_set(["link_cut", "method"], "host-firewall"), "LINK_CUT_METHOD"),
    (_set(["link_cut", "scope"], "service-host"), "LINK_CUT_SCOPE"),
    (_set(["link_cut", "observation"], []), "LINK_OBSERVATION"),
    (_set(["peers", "transport_mode"], "loopback-udx"), "PEER_MODE"),
    (_set(["approval", "expires_at"], at(-0.5)), "APPROVAL_EXPIRED"),
    (_set(["approval", "expires_at"], at(5)), "APPROVAL_TOO_LONG"),
    (_set(["artifacts", "etcd", "sha256"], "x"), "ARTIFACT"),
])
def test_manifest_refusals(mutate, code):
    m = good()
    mutate(m)
    assert code in codes(m, "provision")


def test_cgnat_needs_explicit_flag():
    m = good()
    m["hosts"]["A"]["address"] = "100.100.1.1"
    assert "ADDRESS" in codes(m, "provision")
    m["network"]["allow_cgnat"] = True
    assert "ADDRESS" not in codes(m, "provision")


def test_missing_role_is_refused():
    m = good()
    del m["hosts"]["C"]
    assert "HOST_ROLES" in codes(m, "provision")


# ------------------------------------------------------------------ preflight

def test_cli_offline(tmp_path, capsys):
    p = tmp_path / "m.json"
    p.write_text(json.dumps(example()))
    assert xp.main(["--manifest", str(p)]) == 0
    assert xp.main(["--manifest", str(p), "--stage", "provision"]) == 2
    out = capsys.readouterr().out
    assert "EXAMPLE" in out


def test_render_etcd_is_mutually_authenticated_https_only():
    argv = xp.render_etcd_argv(good(), "B")
    text = " ".join(argv)
    assert "http://" not in text and text.count("https://") >= 4
    for flag in ("--client-cert-auth", "--peer-client-cert-auth", "--trusted-ca-file", "--peer-trusted-ca-file"):
        assert flag in argv
    assert argv[argv.index("--initial-cluster-token") + 1] == FID
    assert "10.255.255.12:23791" in text and "10.255.255.11:23801" in text


def test_online_is_refused_without_approval_confirm_or_valid_manifest(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(xp, "port_open", boom)
    monkeypatch.setattr(xp, "tls_pin_matches", boom)
    assert xp.online_refusal(example(), FID, "plan")
    assert xp.online_refusal(good(), None, "provision") == "--confirm must repeat the fixture id"
    assert xp.online_refusal(good(), "other", "provision")
    m = good()
    m["hosts"]["A"]["address"] = "8.8.8.8"
    assert "error" in xp.online_refusal(m, FID, "provision")
    p = tmp_path / "m.json"
    p.write_text(json.dumps(good()))
    assert xp.main(["--manifest", str(p), "--stage", "provision", "--online", "pre-start"]) == 4


def test_online_checks_flag_preexisting_listener_and_pin_mismatch():
    m = good()
    opened = {("10.255.255.12", 23791)}
    pre = xp.online_checks(m, "pre-start", probe_open=lambda a, p: (a, p) in opened, probe_pin=None)
    assert [f.code for f in pre] == ["PREEXISTING_LISTENER"]
    post = xp.online_checks(m, "post-start", probe_open=lambda a, p: True,
                            probe_pin=lambda a, p, pin: not (a == "10.255.255.13" and p == 23791))
    assert [f.code for f in post] == ["PIN_MISMATCH"] and post[0].where == "hosts.C.ports.ledger_client"
    seen = []
    xp.online_checks(m, "post-start", probe_open=lambda a, p: True, probe_pin=lambda a, p, pin: seen.append(p) or True)
    assert 24221 in seen and 25001 in seen  # the NATS and sink listeners are pinned and probed too


def test_owned_process_handles(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", FID])
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", FID])
    try:
        rec = xp.record_process(str(tmp_path / "pids"), FID, "A", "etcd", child.pid)
        assert xp.owns(rec, FID) and not xp.owns(rec, "approval-failover-ffffffffffff")
        assert xp.stop_owned({**rec, "command": rec["command"] + " x"}, FID).startswith("refused")
        assert xp.stop_owned({**rec, "pid": 1}, FID).startswith("refused")
        assert other.poll() is None
        assert xp.stop_owned(rec, FID) in ("stopped", "killed")
        child.wait(timeout=5)
        assert xp.stop_owned(rec, FID).startswith("refused")  # gone: never signal a reused pid
        assert other.poll() is None
        assert oct((tmp_path / "pids" / "etcd.json").stat().st_mode & 0o777) == "0o600"
    finally:
        for p in (child, other):
            p.kill()
            p.wait()


# ------------------------------------------------------------------ ledger pipeline (in-memory KV)

class FakeKv:
    """In-memory linearizable store with fault switches. Not etcd; semantics of compare-and-set only."""

    def __init__(self):
        self.data, self.rev = {}, 1
        self.down = False
        self.lose_txn_reply = False
        self.rollback_error = False

    def read(self, key, linearizable=True):
        if self.rollback_error:
            raise xl.RollbackSuspected("test")
        if self.down:
            raise xl.KvUnavailable("no quorum")
        v, r = self.data.get(key, (None, 0))
        return xl.Row(copy.deepcopy(v), r, self.rev)

    def txn(self, compare, puts):
        if self.down:
            raise xl.KvUnavailable("no quorum")
        ok = all((c.kind == "absent" and c.key not in self.data) or
                 (c.kind == "mod" and self.data.get(c.key, (None, 0))[1] == c.revision) for c in compare)
        if ok:
            self.rev += 1
            for k, v in puts:
                self.data[k] = (copy.deepcopy(v), self.rev)
        if ok and self.lose_txn_reply:
            self.lose_txn_reply = False
            raise xl.KvUnavailable("reply lost after commit")
        return ok

    def snapshot(self):
        return copy.deepcopy((self.data, self.rev))

    def restore(self, snap):
        self.data, self.rev = copy.deepcopy(snap[0]), snap[1]


PINS = xl.Pins(FID, "op-synthetic", "agent-synthetic", "recipient-synthetic")


def envelope(ident="a", answer="allow", epoch=1, **over):
    d = {"id": ident, "answer": answer, "epoch": epoch, "fixture_id": FID, "operator": PINS.operator,
         "agent": PINS.agent, "recipient": PINS.recipient, "decision_revision": 1,
         "effect_id": f"effect-{ident}", "provenance": {"kind": "synthetic-unsigned", "ref": "none"}}
    d.update(over)
    return xl.Envelope.parse(json.dumps(d), PINS)


def witness(**over):
    d = {"fixture_id": FID, "epoch": 1, "receipt_count": 0, "min_revision": 1, "commit_count": 0, "issued_at": NOW.isoformat()}
    d.update(over)
    return xl.Witness.from_json(json.dumps(d), 300)


@pytest.fixture
def rig(tmp_path):
    kv = FakeKv()
    kv.data[f"/{FID}/policy"] = ({"epoch": 1, "enabled": True}, 1)
    kv.data[f"/{FID}/receipt_count"] = ({"n": 0}, 1)
    kv.data[f"/{FID}/commit_count"] = ({"n": 0}, 1)
    for i in "abcd":
        kv.data[f"/{FID}/item/{i}"] = ({"state": "pending", "epoch": 1, "decision_revision": 1}, 1)
    led = xl.Ledger(kv, PINS, witness(), clock=lambda: NOW)
    return kv, led, xl.SqliteSink(tmp_path / "sink.db"), tmp_path


def test_delivery_is_not_authority(rig):
    kv, led, _sink, _ = rig
    led.commit(envelope("a"), "nats")
    stored = kv.data[f"/{FID}/item/a"][0]
    assert stored["provenance_verified"] is False and stored["route"] == "nats"


def test_envelope_must_match_pins_and_shape():
    for bad in ({"operator": "someone-else"}, {"recipient": "x"}, {"fixture_id": "approval-failover-ffffffffffff"},
                {"answer": "maybe"}, {"epoch": 0}, {"id": "A/B"}, {"decision_revision": True}):
        with pytest.raises(ValueError):
            envelope(**bad)
    d = json.loads(json.dumps({"id": "a"}))
    with pytest.raises(ValueError):
        xl.Envelope.parse(json.dumps(d), PINS)


def test_duplicate_and_reordered_delivery_one_receipt_one_effect(rig):
    kv, led, sink, _ = rig
    b, a = envelope("b", "deny"), envelope("a")
    assert led.commit(b, "peer").state is xl.State.COMMITTED  # reordered: b before a
    assert led.commit(a, "nats").state is xl.State.COMMITTED
    assert led.commit(a, "peer").state is xl.State.ALREADY_COMMITTED  # same decision, second route
    assert led.commit(b, "nats").state is xl.State.ALREADY_COMMITTED
    first = led.execute(a, sink)
    again = led.execute(a, sink)  # redelivery after the receipt
    assert first.state is again.state is xl.State.RECEIPT_RECORDED
    assert first.receipt == again.receipt and sink.count("effect-a") == 1
    assert kv.data[f"/{FID}/receipt_count"][0]["n"] == 1


def test_conflicting_answer_never_applies(rig):
    _kv, led, sink, _ = rig
    led.commit(envelope("a", "allow"), "nats")
    assert led.commit(envelope("a", "deny"), "peer").state is xl.State.CONFLICT
    assert led.execute(envelope("a", "allow"), sink).state is xl.State.RECEIPT_RECORDED
    assert sink.count("effect-a") == 1


def test_no_quorum_fails_closed_then_recovers(rig):
    kv, led, sink, _ = rig
    kv.down = True
    assert led.commit(envelope("a"), "nats").state is xl.State.NO_QUORUM
    assert led.execute(envelope("a"), sink).state is xl.State.NO_QUORUM
    kv.down = False
    assert f"/{FID}/item/a/effect" not in kv.data and sink.count("effect-a") == 0
    assert led.commit(envelope("a"), "nats").state is xl.State.COMMITTED


def test_lost_approval_ack_is_unknown_then_reconciled_without_second_effect(rig):
    kv, led, sink, _ = rig
    kv.lose_txn_reply = True
    env = envelope("a")
    assert led.commit(env, "nats").state is xl.State.COMMIT_UNKNOWN  # committed, reply lost
    assert led.reconcile(env).state is xl.State.ALREADY_COMMITTED  # query the original id
    assert led.commit(env, "peer").state is xl.State.ALREADY_COMMITTED
    assert led.execute(env, sink).state is xl.State.RECEIPT_RECORDED and sink.count("effect-a") == 1


def test_lost_sink_ack_after_apply_returns_original_receipt(rig):
    kv, led, sink, tmp = rig
    env = envelope("a")
    led.commit(env, "nats")
    sink.drop_next_reply = True
    res = led.execute(env, sink)
    assert res.state is xl.State.RECEIPT_RECORDED and res.sink_calls == 2 and sink.count("effect-a") == 1
    # executor restart with only one attempt allowed: lost reply surfaces, replay recovers the original receipt
    led.commit(envelope("b", "deny"), "peer")
    sink.drop_next_reply = True
    lost = led.execute(envelope("b", "deny"), sink, attempts=1)
    assert lost.state is xl.State.SINK_REPLY_LOST and f"/{FID}/receipt/b" not in kv.data
    replay = led.execute(envelope("b", "deny"), sink)
    assert replay.state is xl.State.RECEIPT_RECORDED and sink.count("effect-b") == 1
    assert kv.data[f"/{FID}/receipt/b"][0]["receipt"] == replay.receipt
    assert kv.data[f"/{FID}/receipt_count"][0]["n"] == 2


def test_receipt_write_lost_leaves_sink_applied_but_unrecorded(rig):
    kv, led, sink, _ = rig
    env = envelope("a")
    led.commit(env, "nats")
    real = kv.txn
    kv.txn = lambda *a: (_ for _ in ()).throw(xl.KvUnavailable("lost"))
    res = led.execute(env, sink)
    assert res.state is xl.State.RECEIPT_UNRECORDED and res.receipt and sink.count("effect-a") == 1
    kv.txn = real
    assert led.execute(env, sink).state is xl.State.RECEIPT_RECORDED and sink.count("effect-a") == 1


def test_sink_not_called_without_authority_commit(rig):
    _kv, led, sink, _ = rig
    assert led.execute(envelope("a"), sink).state is xl.State.NOT_COMMITTED
    assert sink.count("effect-a") == 0


def test_missing_or_stale_witness_fails_closed(rig):
    kv, led, sink, _ = rig
    led.witness = None
    assert led.commit(envelope("a"), "nats").state is xl.State.NO_WITNESS
    led.witness = witness(issued_at=(NOW - dt.timedelta(seconds=301)).isoformat())
    assert led.commit(envelope("a"), "nats").state is xl.State.NO_WITNESS
    led.witness = witness(fixture_id="approval-failover-ffffffffffff")
    assert led.execute(envelope("a"), sink).state is xl.State.NO_WITNESS
    assert f"/{FID}/item/a/effect" not in kv.data


def test_revoked_epoch_is_stale_for_worker_replay(rig):
    kv, led, _sink, _ = rig
    kv.data[f"/{FID}/policy"] = ({"epoch": 2, "enabled": False}, 9)
    led.witness = witness(epoch=2)
    assert led.commit(envelope("a"), "peer").state is xl.State.STALE
    assert f"/{FID}/item/a/effect" not in kv.data


def test_whole_quorum_snapshot_restore_is_quarantined_by_witness(rig):
    kv, led, sink, _ = rig
    snap = kv.snapshot()  # taken before the receipt
    led.commit(envelope("a"), "nats")
    assert led.execute(envelope("a"), sink).state is xl.State.RECEIPT_RECORDED
    snap_after_rev = kv.rev
    kv.restore(snap)
    # the witness checkpoint (outside the snapshot) remembers a receipt, a later epoch and a later revision
    led.witness = witness(epoch=1, receipt_count=1, min_revision=snap_after_rev)
    res = led.commit(envelope("c"), "peer")
    assert res.state is xl.State.QUARANTINED
    assert led.execute(envelope("a"), sink).state is xl.State.QUARANTINED
    assert sink.count("effect-a") == 1 and f"/{FID}/item/c/effect" not in kv.data
    led.witness = witness(epoch=2)  # a revoked epoch the restored ledger never saw
    assert led.commit(envelope("c"), "peer").state is xl.State.QUARANTINED


def test_rollback_detected_by_client_is_quarantine(rig):
    kv, led, sink, _ = rig
    kv.rollback_error = True
    assert led.commit(envelope("a"), "nats").state is xl.State.QUARANTINED
    kv.rollback_error = False
    led.commit(envelope("a"), "nats")
    real = kv.read
    kv.read = lambda k, linearizable=True: (_ for _ in ()).throw(xl.RollbackSuspected("x")) if "/item/" in k else real(k)
    assert led.commit(envelope("b"), "nats").state is xl.State.QUARANTINED  # past the gate, on the item read
    assert led.execute(envelope("a"), sink).state is xl.State.QUARANTINED  # never "not committed"
    assert sink.count("effect-a") == 0


def test_peer_identity_pins():
    pin = {"peer_key": "a" * 64, "feed_key": "b" * 64}
    ok = {"peerKey": "a" * 64, "feedKey": "b" * 64}
    xl.check_peer_ready(ok, pin)
    with pytest.raises(ValueError):
        xl.check_peer_ready({**ok, "peerKey": "c" * 64}, pin)
    with pytest.raises(ValueError):
        xl.check_peer_ready(ok, None)
    assert xl.pair_pairs({"A": ok, "B": ok}, {"A": pin, "B": pin}) == [("A", "B"), ("B", "A")]
    with pytest.raises(ValueError):
        xl.pair_pairs({"A": ok, "B": {**ok, "feedKey": "d" * 64}}, {"A": pin, "B": pin})


# ------------------------------------------------------------------ TLS client against a throwaway fake gateway

OPENSSL = shutil.which("openssl")


class FakeGateway(http.server.ThreadingHTTPServer):
    def __init__(self, certfile, keyfile, cluster="c1"):
        super().__init__(("127.0.0.1", 0), self.Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile, keyfile)
        ctx.verify_mode = ssl.CERT_REQUIRED  # mutual TLS: the fixture CA is the test certificate itself
        ctx.load_verify_locations(certfile)
        self.socket = ctx.wrap_socket(self.socket, server_side=True)
        self.kv, self.rev, self.cluster, self.fail, self.hangup = {}, 5, cluster, False, False

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            import base64
            s = self.server
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            b = lambda t: base64.b64decode(t).decode()
            hdr = {"cluster_id": s.cluster, "revision": str(s.rev)}
            if s.hangup:
                return  # accepted and read the request, never answers
            if s.fail:
                self.send_response(500)
                out = {"error": "etcdserver: request timed out"}
            elif self.path == "/v3/kv/range":
                self.send_response(200)
                k = b(body["key"])
                out = {"header": hdr}
                if k in s.kv:
                    out["kvs"] = [{"value": base64.b64encode(s.kv[k][0].encode()).decode(), "mod_revision": str(s.kv[k][1])}]
            else:
                ok = True
                for c in body["compare"]:
                    k = b(c["key"])
                    ok &= (k not in s.kv) if c["target"] == "VERSION" else (k in s.kv and str(s.kv[k][1]) == c["mod_revision"])
                if ok:
                    s.rev += 1
                    for op in body["success"]:
                        p = op["request_put"]
                        s.kv[b(p["key"])] = (b(p["value"]), s.rev)
                self.send_response(200)
                out = {"header": {"cluster_id": s.cluster, "revision": str(s.rev)}, **({"succeeded": True} if ok else {})}
            data = json.dumps(out).encode()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


@pytest.fixture
def gateway(tmp_path):
    if not OPENSSL:
        pytest.skip("openssl not available")
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    r = subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
                        "-days", "1", "-subj", "/CN=fixture", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,digitalSignature,keyCertSign"],
                       capture_output=True, text=True)
    if r.returncode:
        pytest.skip("openssl cannot make a test certificate: " + r.stderr[-200:])
    srv = FakeGateway(str(cert), str(key))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    pin = __import__("hashlib").sha256(der).hexdigest()
    yield srv, str(cert), str(key), pin
    srv.shutdown()
    srv.server_close()


def _client(srv, cert, key, pin, **kw):
    ep = xl.Endpoint("127.0.0.1", srv.server_address[1], pin)
    return xl.EtcdTlsKv([ep], cert, cert, key, timeout=3, **kw)


def test_tls_client_reads_and_writes_with_matching_pin(gateway):
    srv, cert, key, pin = gateway
    kv = _client(srv, cert, key, pin)
    assert kv.read("/x").value is None
    assert kv.txn([xl.Cmp("absent", "/x")], [("/x", {"n": 1})]) is True
    row = kv.read("/x")
    assert row.value == {"n": 1} and row.mod_revision == 6
    assert kv.txn([xl.Cmp("absent", "/x")], [("/x", {"n": 2})]) is False


def test_tls_client_refuses_wrong_pin_and_unreachable(gateway):
    srv, cert, key, pin = gateway
    with pytest.raises(xl.KvUnavailable):
        _client(srv, cert, key, "0" * 64).read("/x")
    with pytest.raises(xl.KvUnavailable):
        _client(srv, cert, key, "0" * 64).txn([], [])
    srv.fail = True
    with pytest.raises(xl.KvUnavailable):
        _client(srv, cert, key, pin).read("/x")
    dead = xl.EtcdTlsKv([xl.Endpoint("127.0.0.1", 9, pin)], cert, cert, key, timeout=1)
    with pytest.raises(xl.KvUnavailable):
        dead.read("/x")
    with pytest.raises(ValueError):
        xl.EtcdTlsKv([], cert, cert, key)


def test_tls_client_detects_rollback_and_cluster_change(gateway):
    srv, cert, key, pin = gateway
    kv = _client(srv, cert, key, pin)
    kv.read("/x")
    srv.rev = 2  # restored-from-snapshot store: revision behind what this client saw
    with pytest.raises(xl.RollbackSuspected):
        kv.read("/x")
    srv.rev, srv.cluster = 9, "other"
    with pytest.raises(xl.RollbackSuspected):
        kv.read("/x")


def test_cert_pin_ok_is_exact():
    assert xl.cert_pin_ok(b"abc", __import__("hashlib").sha256(b"abc").hexdigest())
    assert not xl.cert_pin_ok(b"abd", __import__("hashlib").sha256(b"abc").hexdigest())


# ------------------------------------------------------------------ findings from the independent review

def test_execute_applies_only_the_committed_effect(rig):
    kv, led, sink, _ = rig
    led.commit(envelope("a"), "nats")
    assert led.execute(envelope("a"), sink).state is xl.State.RECEIPT_RECORDED
    forged = envelope("a", effect_id="effect-zzz")
    assert led.commit(forged, "peer").state is xl.State.CONFLICT
    res = led.execute(forged, sink)
    assert res.state is xl.State.CONFLICT and res.sink_calls == 0
    assert sink.count("effect-zzz") == 0 and sink.count("effect-a") == 1


def test_two_decisions_cannot_share_one_effect_id(rig):
    _kv, led, sink, _ = rig
    assert led.commit(envelope("a", effect_id="shared"), "nats").state is xl.State.COMMITTED
    assert led.commit(envelope("b", effect_id="shared"), "peer").state is xl.State.CONFLICT
    assert led.execute(envelope("b", effect_id="shared"), sink).state is xl.State.NOT_COMMITTED
    assert sink.count("shared") == 0


def test_sink_value_error_is_conflict_not_crash(rig):
    _kv, led, sink, _ = rig
    led.commit(envelope("a"), "nats")
    sink.apply("effect-a", "deny")  # the sink already holds a different decision for this effect id
    assert led.execute(envelope("a"), sink).state is xl.State.CONFLICT


def test_answer_is_bound_to_the_decision_revision(rig):
    kv, led, _sink, _ = rig
    kv.data[f"/{FID}/item/a"] = ({"state": "pending", "epoch": 1, "decision_revision": 7}, 1)
    assert led.commit(envelope("a", decision_revision=1), "peer").state is xl.State.STALE
    assert led.commit(envelope("a", decision_revision=7), "peer").state is xl.State.COMMITTED
    assert led.commit(envelope("a", decision_revision=1), "peer").state is xl.State.CONFLICT


def test_timeout_during_execute_is_unknown_not_denied(rig):
    kv, led, sink, _ = rig
    led.commit(envelope("a"), "nats")
    real = kv.read
    kv.read = lambda k, linearizable=True: (_ for _ in ()).throw(xl.KvUnavailable("t")) if "/item/" in k else real(k)
    assert led.execute(envelope("a"), sink).state is xl.State.NO_QUORUM
    assert sink.count("effect-a") == 0


def test_future_dated_witness_is_refused(rig):
    _kv, led, _sink, _ = rig
    led.witness = witness(issued_at=(NOW + dt.timedelta(days=365)).isoformat())
    assert led.commit(envelope("a"), "nats").state is xl.State.NO_WITNESS


def test_revision_guard_latches_and_persists(tmp_path):
    path = str(tmp_path / "guard.json")
    g = xl.RevisionGuard(path)
    g.observe({"cluster_id": "c", "revision": "10"})
    with pytest.raises(xl.RollbackSuspected):
        g.observe({"cluster_id": "c", "revision": "4"})
    with pytest.raises(xl.RollbackSuspected):  # latched even after the restored store passes the old mark
        g.observe({"cluster_id": "c", "revision": "99"})
    again = xl.RevisionGuard(path)  # a restarted client keeps both the mark and the latch
    with pytest.raises(xl.RollbackSuspected):
        again.observe({"cluster_id": "c", "revision": "99"})
    again.clear()
    assert again.observe({"cluster_id": "c", "revision": "99"}) == 99
    assert oct(pathlib.Path(path).stat().st_mode & 0o777) == "0o600"
    for bad in ({"revision": "1"}, {"cluster_id": "c"}, {"cluster_id": "", "revision": "1"}):
        with pytest.raises(xl.RollbackSuspected):
            xl.RevisionGuard().observe(bad)
    fresh = xl.RevisionGuard(path)
    with pytest.raises(xl.RollbackSuspected):
        fresh.observe({"cluster_id": "other", "revision": "100"})


def test_witness_requires_named_independent_place():
    m = good()
    del m["witness"]["host_id"]
    del m["witness"]["failure_domain"]
    assert "WITNESS_FIELD" in codes(m, "provision")


@pytest.mark.parametrize("mutate,code", [
    (_set(["hosts", "A", "listener_pins"], {}), "LISTENER_PINS"),
    (_set(["hosts", "B", "listener_pins"], {"nats": "5" * 64}), "LISTENER_PINS"),
    (_set(["nats", "tls_handshake_first"], False), "NATS_TLS"),
    (_set(["hosts", "C", "host_id"], "macbook-pro"), "MAC_HOST_BARRED"),
    (_set(["hosts", "C", "host_id"], "bigmac2"), "MAC_HOST_BARRED"),
    (_set(["hosts", "A", "stores", "nats"], "/var/tmp/approval-failover-0123456789ab/ledger/sub"), "STORE_SHARED"),
    (_set(["hosts", "A", "stores", "nats"], "/var/tmp/approval-failover-0123456789ab/./nats"), "STORE_PATH"),
    (_set(["hosts", "A", "stores", "nats"], "/var/tmp/approval-failover-0123456789ab"), "STORE_PATH"),
    (_set(["hosts", "A", "tls", "client_secret"], "x"), "INLINE_SECRET_KEY"),
    (_set(["hosts", "A", "tls", "privateKey"], "x"), "INLINE_SECRET_KEY"),
    (_set(["approval", "approved_at"], at(1)), "APPROVAL_FUTURE"),
    (_set(["hosts", "A", "owner"], "TO-BE-NAMED-BY-OPERATOR"), "PLACEHOLDER"),
    (_set(["hosts", "A", "tls", "server_cert_sha256"], "0" * 63 + "1"), "PLACEHOLDER"),
    (_set(["hosts", "C"], None), "HOST_TYPE"),
    (_set(["hosts", "B", "address"], "10.255.255.011"), "ADDRESS"),
    (_set(["hosts", "B", "failure_domain"], " Domain-1 "), "SHARED_FAILURE_DOMAIN"),
])
def test_review_hardening(mutate, code):
    m = good()
    mutate(m)
    assert code in codes(m, "provision")


def test_ipv6_spellings_collide():
    m = good()
    m["hosts"]["A"]["address"], m["hosts"]["B"]["address"] = "fd00::1", "fd00:0::1"
    assert "SHARED_ADDRESS" in codes(m, "provision")


def test_run_stage_refuses_identical_peer_pins():
    m = good("run")
    m["peers"]["pins"]["B"] = dict(m["peers"]["pins"]["A"])
    assert "PEER_PIN_SHARED" in codes(m, "run")


def test_record_process_refuses_a_non_fixture_command(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        with pytest.raises(ValueError):
            xp.record_process(str(tmp_path / "pids"), FID, "A", "etcd", child.pid)
        with pytest.raises(ValueError):
            xp.record_process(str(tmp_path / "pids"), FID, "A", "../etcd", child.pid)
    finally:
        child.kill()
        child.wait()


def test_online_default_probes_are_patchable(monkeypatch):
    calls = []
    monkeypatch.setattr(xp, "port_open", lambda a, p, t=2.0: calls.append((a, p)) or False)
    assert xp.online_checks(good(), "pre-start") == [] and calls  # the patch reached online_checks


def test_gateway_requires_a_client_certificate(gateway):
    srv, cert, _key, _pin = gateway
    ctx = ssl.create_default_context(cafile=cert)
    ctx.check_hostname = False
    import http.client as hc
    c = hc.HTTPSConnection("127.0.0.1", srv.server_address[1], timeout=3, context=ctx)
    with pytest.raises((OSError, ssl.SSLError, hc.HTTPException)):
        c.request("POST", "/v3/kv/range", "{}")
        c.getresponse().read()


def test_write_fails_over_after_a_hung_endpoint_without_double_apply(gateway):
    srv, cert, key, pin = gateway
    live = xl.Endpoint("127.0.0.1", srv.server_address[1], pin)
    dead = xl.Endpoint("127.0.0.1", 9, pin)
    kv = xl.EtcdTlsKv([dead, live], cert, cert, key, timeout=2)
    assert kv.txn([xl.Cmp("absent", "/k")], [("/k", {"n": 1})]) is True  # first endpoint refused the connection
    mute = FakeGateway(cert, key)
    mute.hangup = True  # accepts, reads the request, never answers (an isolated voter with its listener up)
    threading.Thread(target=mute.serve_forever, daemon=True).start()
    try:
        hung = xl.EtcdTlsKv([xl.Endpoint("127.0.0.1", mute.server_address[1], pin), live], cert, cert, key, timeout=1)
        assert hung.txn([xl.Cmp("absent", "/j")], [("/j", {"n": 1})]) is True
        assert srv.kv["/j"][0] == '{"n": 1}'
        assert hung.txn([xl.Cmp("absent", "/j")], [("/j", {"n": 2})]) is False  # retry of an applied CAS: compare fails
        assert srv.kv["/j"][0] == '{"n": 1}'
        only = xl.EtcdTlsKv([xl.Endpoint("127.0.0.1", mute.server_address[1], pin)], cert, cert, key, timeout=1)
        with pytest.raises(xl.KvUnavailable):
            only.txn([xl.Cmp("absent", "/q")], [("/q", {"n": 1})])
    finally:
        mute.shutdown()
        mute.server_close()


def test_bump_revision_restore_is_caught_by_the_commit_counter(rig):
    kv, led, sink, _ = rig
    snap = kv.snapshot()
    assert led.commit(envelope("a", "allow"), "nats").state is xl.State.COMMITTED  # committed, not yet receipted
    led.witness = witness(commit_count=1, min_revision=kv.rev)  # observer advances on every commit
    kv.restore(snap)
    kv.rev += 10**6  # etcdutl snapshot restore --bump-revision: revision checks all pass
    res = led.commit(envelope("a", "deny", effect_id="effect-a2"), "peer")
    assert res.state is xl.State.QUARANTINED and f"/{FID}/item/a/effect" not in kv.data
    assert led.execute(envelope("a", "deny", effect_id="effect-a2"), sink).state is xl.State.QUARANTINED
    assert sink.count("effect-a2") == 0


def test_only_pending_items_can_be_committed(rig):
    kv, led, _sink, _ = rig
    kv.data[f"/{FID}/item/a"] = ({"state": "withdrawn", "epoch": 1, "decision_revision": 1}, 1)
    assert led.commit(envelope("a"), "nats").state is xl.State.REJECTED


def test_receipted_decision_never_calls_the_sink_again(rig):
    _kv, led, sink, tmp = rig
    led.commit(envelope("a"), "nats")
    first = led.execute(envelope("a"), sink)
    (tmp / "sink.db").unlink()  # the sink store is lost: a redelivery must not apply a second effect
    again = led.execute(envelope("a"), sink)
    assert again.state is xl.State.RECEIPT_RECORDED and again.receipt == first.receipt and again.sink_calls == 0
    assert sink.count("effect-a") == 0


def test_shared_identities_across_hosts_are_refused():
    m = good()
    m["hosts"]["B"]["tls"]["server_cert_sha256"] = m["hosts"]["A"]["tls"]["server_cert_sha256"]
    assert "SHARED_SERVER_CERT_SHA256" in codes(m, "provision")
    m = good()
    m["hosts"]["B"]["tls"]["client_identity"] = "voter-a"
    assert "SHARED_CLIENT_IDENTITY" in codes(m, "provision")
    m = good("run")
    m["peers"]["pins"]["B"]["peer_key"] = m["peers"]["pins"]["A"]["peer_key"]
    assert "PEER_PIN_SHARED" in codes(m, "run")
    m = good("run")
    m["witness"]["checkpoint_file"] = "../../anything"
    assert "WITNESS_CHECKPOINT" in codes(m, "run")
    m = good()
    m["peers"]["pins"], m["artifacts"]["etcd"] = [], "x"
    assert {"PEER_PINS", "ARTIFACT"} <= codes(m, "provision")


def test_receipted_path_rechecks_the_envelope_and_witness_needs_commit_count(rig):
    _kv, led, sink, _ = rig
    led.commit(envelope("a"), "nats")
    led.execute(envelope("a"), sink)
    for bad in (envelope("a", "deny"), envelope("a", decision_revision=2), envelope("a", effect_id="effect-zzz")):
        res = led.execute(bad, sink)
        assert res.state is xl.State.CONFLICT and res.sink_calls == 0
    assert sink.count("effect-a") == 1
    with pytest.raises(KeyError):  # a checkpoint without commit_count must not silently disable the check
        xl.Witness.from_json(json.dumps({"fixture_id": FID, "epoch": 1, "receipt_count": 0, "min_revision": 1,
                                         "issued_at": NOW.isoformat()}), 300)
