"""The shared frontier-capacity reservation ledger (bin/ade_frontier_reservations.py) and its use by `route_agent.py plan` /
`reserve` / `release` / `renew` / `attach` / `ls` (2026-12-05; docs/gates.md "Frontier reservations").

Nothing touches the real ledger: conftest points ADE_FRONTIER_RESERVATIONS at a per-test file, and these tests pass explicit paths.
Quota readings are canned (`IDLE`, `route_agent.load_snapshot` patched); the frontier gate is the all-closed code default (1 per pool).
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))

import ade_frontier_reservations as led  # noqa: E402
import route_agent as r  # noqa: E402
from test_route_agent import IDLE  # noqa: E402

T0 = 1_800_000_000.0


@pytest.fixture
def path(tmp_path) -> Path:
    return tmp_path / "ledger" / "frontier-reservations.json"


def take(path, holder="A", pool="codex", cap=1, now=T0, **kw):
    return led.reserve(pool=pool, holder=holder, peers=set(), cap=cap, estimate_pct=kw.pop("estimate_pct", 20.0),
                       now=now, path=path, **kw)


# -- the ledger module ----------------------------------------------------------------------------------------------

def test_reserve_records_a_row_and_the_cap_refuses_the_next(path):
    row = take(path, repo="tendcf", slice_="rev1", consumers=["agent-1"])
    assert row["state"] == "held" and row["consumers"] == ["agent-1"] and row["until"] == T0 + led.DEFAULT_TTL_S
    with pytest.raises(led.Refused, match=r"cap: 1 frontier reservation\(s\) held on codex .*A \(tendcf/rev1\)"):
        take(path, holder="B")
    assert [x["id"] for x in led.read_rows(path)] == [row["id"]]
    take(path, holder="B", pool="claude")                      # another pool is another slot


def test_shared_quota_peers_share_one_slot(path):
    take(path, pool="antigravity-neon", holder="A")
    with pytest.raises(led.Refused, match="cap"):
        led.reserve(pool="antigravity-carbon", holder="B", peers={"antigravity-neon"}, cap=1, estimate_pct=5, now=T0, path=path)


def test_two_processes_race_for_the_last_slot_and_exactly_one_wins(path, tmp_path):
    """Six processes release at once on a go-file; the check and the write share the flock, so exactly `cap` win."""
    script = tmp_path / "racer.py"
    script.write_text(textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(ROOT / "bin")!r})
        import ade_frontier_reservations as led
        go = Path(sys.argv[2])
        while not go.exists():
            pass
        try:
            led.reserve(pool="codex", holder=sys.argv[1], peers=set(), cap=2, estimate_pct=1.0, path=Path(sys.argv[3]))
        except led.Refused:
            sys.exit(3)
        except led.LedgerError as exc:
            print(exc, file=sys.stderr); sys.exit(1)
        """))
    go = tmp_path / "go"
    procs = [subprocess.Popen([sys.executable, "-I", str(script), f"h{i}", str(go), str(path)], stderr=subprocess.PIPE, text=True)
             for i in range(6)]
    time.sleep(1.0)
    go.touch()
    codes = [p.wait(timeout=60) for p in procs]
    assert sorted(codes) == [0, 0, 3, 3, 3, 3], [p.stderr.read() for p in procs]
    assert len(led.read_rows(path)) == 2


def test_a_reservation_expires_at_its_ttl_and_the_slot_frees(path):
    take(path, ttl=60)
    with pytest.raises(led.Refused):
        take(path, holder="B", now=T0 + 59)
    row = take(path, holder="B", now=T0 + 61)                 # expired: pruned on this write
    assert [x["holder"] for x in led.read_rows(path)] == ["B"] and row["holder"] == "B"
    assert led.view(now=T0 + 61 + led.DEFAULT_TTL_S + 1, path=path).rows == []


def test_release_frees_the_slot_but_the_estimate_counts_until_a_newer_reading(path):
    row = take(path, consumers=["c1"])
    rel = led.release(row["id"], now=T0 + 100, path=path)
    assert rel["state"] == "settling" and rel["released_at"] == T0 + 100 and rel["consumers"] == ["c1"]
    take(path, holder="B", now=T0 + 101)                      # the slot is free (cap counts held rows only)
    # still counted for headroom: a reading captured BEFORE the release does not reconcile it, unknown capture time does not
    assert [x["state"] for x in led.view(now=T0 + 101, reading_at=T0 + 50, path=path).rows] == ["settling", "held"]
    assert [x["state"] for x in led.view(now=T0 + 101, reading_at=None, path=path).rows] == ["settling", "held"]
    # a reading captured after the release reconciles it: gone, and the next write prunes it
    assert [x["state"] for x in led.view(now=T0 + 101, reading_at=T0 + 100, path=path).rows] == ["held"]
    # and the settle limit ends it even with no newer reading
    assert [x["state"] for x in led.view(now=T0 + 100 + led.SETTLE_MAX_S + 1, reading_at=None, path=path).rows] == ["held"]


def test_release_is_idempotent_unused_drops_and_unknown_is_none(path):
    row = take(path)
    first = led.release(row["id"], now=T0 + 10, path=path)
    again = led.release(row["id"], now=T0 + 20, path=path)
    assert again["released_at"] == first["released_at"] == T0 + 10
    assert led.release("fr-nope", now=T0, path=path) is None
    other = take(path, holder="B", pool="claude")
    assert led.release(other["id"], unused=True, now=T0 + 30, path=path)["id"] == other["id"]
    assert [x["id"] for x in led.read_rows(path)] == [row["id"]]


def test_renew_extends_never_shortens_and_attach_adds_consumers(path):
    row = take(path, ttl=600)
    assert led.renew(row["id"], 60, now=T0 + 10, path=path)["until"] == T0 + 600
    assert led.renew(row["id"], 3600, now=T0 + 10, path=path)["until"] == T0 + 10 + 3600
    got = led.attach(row["id"], ["c2", "c1", "c2"], now=T0 + 20, path=path)
    assert got["consumers"] == ["c1", "c2"]
    led.release(row["id"], now=T0 + 30, path=path)
    assert led.renew(row["id"], 60, now=T0 + 31, path=path) is None     # a released reservation is not renewable
    assert led.attach("fr-nope", ["x"], now=T0, path=path) is None


@pytest.mark.parametrize("text", ["{bad", "", "[]", '{"schema": 1}', '{"schema": 2, "r": []}', '{"schema": 1, "r": [1]}',
                                  '{"schema": 1, "r": [{"id": "x"}]}'])
def test_a_corrupt_ledger_fails_closed_and_is_never_overwritten(path, text):
    path.parent.mkdir(parents=True)
    path.write_text(text)
    with pytest.raises(led.LedgerError):
        take(path)
    for call in (lambda: led.release("x", path=path), lambda: led.renew("x", 60, path=path),
                 lambda: led.attach("x", ["c"], path=path)):
        with pytest.raises(led.LedgerError):
            call()
    assert path.read_text() == text
    v = led.view(now=T0, path=path)
    assert v.error and v.rows == []


def test_a_duplicate_id_or_unwritable_directory_fails_closed(path, tmp_path):
    row = take(path)
    path.write_text(json.dumps({"schema": 1, "r": [row, row]}))
    with pytest.raises(led.LedgerError, match="repeats"):
        take(path, holder="B")
    blocked = tmp_path / "file"
    blocked.write_text("x")
    with pytest.raises(led.LedgerError):
        take(blocked / "sub" / "ledger.json")


def test_a_missing_ledger_is_empty_not_an_error(path):
    assert led.read_rows(path) == [] and led.view(now=T0, path=path).error is None


def test_admit_callback_refusal_records_nothing(path):
    with pytest.raises(led.Refused, match="headroom"):
        take(path, admit=lambda rows: "headroom: no")
    assert led.read_rows(path) == []


# -- plan -----------------------------------------------------------------------------------------------------------

def row_for(pool="codex", holder="OTHER", est=20.0, state="held"):
    x = {"id": f"fr-{pool}-{holder}", "kind": "frontier", "pool": pool, "holder": holder, "repo": "", "slice": "", "consumers": [],
         "estimate_pct": est, "created": T0, "until": T0 + 1e9, "state": state}
    if state == "settling":
        x.update(released_at=T0, settle_until=T0 + 1e9)
    return x


@pytest.fixture
def closed_gate():
    with mock.patch.object(r, "frontier_gate", return_value=dict(r.ade_gates.FRONTIER_DEFAULTS)), \
            mock.patch.object(r, "KEEPER_RESERVE", None):
        yield


def names(rows):
    return [c.service.name if c else None for _, c in rows]


def test_baseline_plan_takes_codex_then_claude(closed_gate):
    assert names(r.plan(["frontier", "frontier"], quota=IDLE)) == ["codex", "claude"]


def test_plan_does_not_offer_the_slot_another_holder_reserved(closed_gate):
    rows = r.plan(["frontier", "frontier"], quota=IDLE, reservations=[row_for("codex", "OTHER")], holder="ME")
    assert names(rows) == ["claude", None]


def test_plan_does_not_count_the_planning_holders_own_reservation(closed_gate):
    rows = r.plan(["frontier"], quota=IDLE, reservations=[row_for("codex", "ME")], holder="ME")
    assert names(rows) == ["codex"]


def test_plan_with_no_holder_counts_every_reservation(closed_gate):
    assert names(r.plan(["frontier"], quota=IDLE, reservations=[row_for("codex", "ME")])) == ["claude"]


def test_a_settling_reservation_frees_the_slot_but_still_subtracts_headroom(closed_gate):
    settling = row_for("codex", "OTHER", est=75.0, state="settling")
    quota = dict(IDLE, codex={"remaining": 100.0})
    assert names(r.plan(["frontier"], quota=quota, reservations=[settling], holder="ME")) == ["claude"]   # 25% left < the estimate floor
    assert names(r.plan(["frontier"], quota=quota, reservations=[], holder="ME")) == ["codex"]


def test_subtract_reservations_hits_remaining_windows_and_shared_peers_and_leaves_the_input_alone(closed_gate):
    quota = {"antigravity-neon": {"remaining": 50.0, "windows": {"5h": 40.0, "week": None}},
             "antigravity-carbon": {"remaining": 50.0, "windows": {"5h": 40.0}}, "codex": {"remaining": 90.0}}
    out = r.subtract_reservations(quota, [row_for("antigravity-neon", est=30.0), row_for("antigravity-neon", "B", est=30.0)])
    assert out["antigravity-neon"] == {"remaining": 0.0, "windows": {"5h": 0.0, "week": None}}
    assert out["antigravity-carbon"]["remaining"] == 0.0 and out["codex"] == {"remaining": 90.0}
    assert quota["antigravity-neon"]["remaining"] == 50.0


def test_an_unreadable_ledger_blocks_frontier_slices_only(closed_gate):
    refusals: list = []
    rows = r.plan(["frontier", "code"], quota=IDLE, reservations=[], reservation_error="boom", refusals=refusals)
    assert names(rows)[0] is None and names(rows)[1] is not None
    assert "failing closed: boom" in refusals[0] and refusals[1] is None


def test_plan_without_a_ledger_argument_is_unchanged(closed_gate):
    assert names(r.plan(["frontier"], quota=IDLE)) == ["codex"]


# -- the CLI --------------------------------------------------------------------------------------------------------

@pytest.fixture
def cli(closed_gate, path, monkeypatch):
    monkeypatch.setenv("ADE_FRONTIER_RESERVATIONS", str(path))
    monkeypatch.setenv("PASEO_AGENT_ID", "ME")
    state = {"quota": IDLE, "age": 30.0}
    monkeypatch.setattr(r, "load_snapshot", lambda bypass_memo=False: (state["quota"], state["age"]))

    def run(*argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = r.main(list(argv))
            except SystemExit as exc:
                rc = exc.code
        return rc, out.getvalue(), err.getvalue()
    run.state = state
    return run


def test_cli_reserve_release_ls_roundtrip(cli):
    rc, out, _ = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--repo", "tendcf", "--slice", "rev1",
                     "--consumer", "agent-1", "--json")
    row = json.loads(out)
    assert rc == 0 and row["holder"] == "ME" and row["estimate_pct"] > 0 and row["consumers"] == ["agent-1"]
    rc, _, err = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "OTHER")
    assert rc == 75 and "cap: 1" in err and "ME (tendcf/rev1)" in err
    rc, out, _ = cli("ls", "--pool", "codex", "--json")
    assert rc == 0 and [x["id"] for x in json.loads(out)] == [row["id"]]
    assert cli("attach", row["id"], "--consumer", "agent-2")[0] == 0
    rc, out, _ = cli("ls", "--json")
    assert json.loads(out)[0]["consumers"] == ["agent-1", "agent-2"]
    assert cli("renew", row["id"], "--ttl", "7200")[0] == 0
    assert cli("release", row["id"])[0] == 0
    assert cli("release", "fr-nope")[0] == 66


def test_cli_plan_skips_a_pool_another_lead_reserved_and_names_none_when_alone(cli):
    assert cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "OTHER")[0] == 0
    rc, out, _ = cli("plan", "--kinds", "frontier", "--json")
    assert rc == 0 and json.loads(out)["slices"][0]["service"] == "claude"
    rc, out, _ = cli("plan", "--kinds", "frontier", "--holder", "OTHER", "--json")
    assert json.loads(out)["slices"][0]["service"] == "codex"


def test_cli_a_released_estimate_holds_headroom_until_a_fresher_reading(cli, path):
    cli.state["quota"] = dict(IDLE, codex={"remaining": 80.0, "age_s": 600.0})      # codex's reading was captured 10 minutes ago
    rc, out, _ = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "OTHER", "--estimate", "30", "--json")
    assert rc == 0
    assert cli("release", json.loads(out)["id"])[0] == 0                      # released now, after that reading was captured
    rc, _, err = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "ME")
    assert rc == 75 and "headroom" in err                                     # 80 - 30 = 50 left: under the 60% frontier estimate floor
    rc, out, _ = cli("plan", "--kinds", "frontier", "--json")
    assert json.loads(out)["slices"][0]["service"] != "codex"
    cli.state["quota"] = dict(IDLE, codex={"remaining": 80.0, "age_s": 0.0})  # a reading of codex captured after the release
    rc, _, err = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "ME")
    assert rc == 0, err


def test_cli_another_pools_fresh_reading_does_not_reconcile_a_stale_codex_row(cli):
    """Adversary MED-1: the payload can be fresh while one pool's own row is old; each release is judged by its OWN pool's reading."""
    cli.state["age"] = 0.0
    cli.state["quota"] = dict(IDLE, codex={"remaining": 80.0, "age_s": 900.0}, claude={"remaining": 90.0, "age_s": 0.0})
    rc, out, _ = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "OTHER", "--estimate", "30", "--json")
    assert rc == 0 and cli("release", json.loads(out)["id"])[0] == 0
    assert cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "ME")[0] == 75
    cli.state["quota"] = dict(IDLE, codex={"remaining": 80.0})                # no per-pool age at all: unknown, never reconciled
    assert cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "ME")[0] == 75


def test_cli_plan_rereads_quota_past_the_memo_when_a_release_is_unsettled(cli):
    assert cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "OTHER")[0] == 0
    rid = json.loads(cli("ls", "--json")[1])[0]["id"]
    assert cli("release", rid)[0] == 0
    seen: list[bool] = []
    cli_state = cli.state

    def snapshot(bypass_memo=False):
        seen.append(bypass_memo)
        return cli_state["quota"], cli_state["age"]
    with mock.patch.object(r, "load_snapshot", snapshot):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            r.main(["plan", "--kinds", "frontier", "--json"])
    assert seen == [False, True]            # the normal read, then the fresh one the unreconciled release asks for


def test_cli_corrupt_ledger_fails_closed_everywhere(cli, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{bad")
    rc, _, err = cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "A")
    assert rc == 1 and "failing closed" in err
    rc, out, _ = cli("plan", "--kinds", "frontier,code", "--json")
    slices = json.loads(out)["slices"]
    assert slices[0]["service"] is None and "failing closed" in slices[0]["why"] and slices[1]["service"] is not None
    assert cli("ls")[0] == 1 and cli("release", "x")[0] == 1
    assert path.read_text() == "{bad"


def test_cli_usage_errors(cli):
    assert cli("reserve", "--kinds", "code", "--pool", "codex", "--holder", "A")[0] == 2
    assert cli("reserve", "--kinds", "frontier", "--pool", "nope", "--holder", "A")[0] == 2
    assert cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "A", "--ttl", "0")[0] == 2


def test_cli_holder_guard_on_release_renew_attach(cli):
    rid = json.loads(cli("reserve", "--kinds", "frontier", "--pool", "codex", "--json")[1])["id"]     # holder ME
    for verb in (("release",), ("renew",), ("attach", "--consumer", "c")):
        assert cli(*verb[:1], rid, *verb[1:], "--holder", "OTHER")[0] == 66
    assert cli("release", rid, "--holder", "ME")[0] == 0


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "101", "500"])
def test_cli_estimate_must_be_a_finite_percentage(cli, bad):
    assert cli("reserve", "--kinds", "frontier", "--pool", "codex", "--holder", "A", "--estimate", bad)[0] == 2


# -- hostile or damaged ledger contents (adversary MED-2, LOW-1) ----------------------------------------------------

@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -5.0, 150.0])
def test_reserve_refuses_a_non_finite_or_out_of_range_estimate(path, bad):
    with pytest.raises(ValueError, match="percentage"):
        take(path, estimate_pct=bad)


def test_rows_with_a_hostile_estimate_or_timestamp_fail_closed(path):
    good = take(path)
    for field, value in (("estimate_pct", -10), ("estimate_pct", 1e9), ("until", 1e300), ("created", -1), ("until", "x")):
        path.write_text(json.dumps({"schema": 1, "r": [{**good, field: value}]}))
        with pytest.raises(led.LedgerError, match="schema"):
            led.read_rows(path)
    path.write_text('{"schema": 1, "r": [{"id": "x", "estimate_pct": NaN}]}')
    with pytest.raises(led.LedgerError):
        led.read_rows(path)


def test_undecodable_and_deeply_nested_files_are_ledger_errors_not_tracebacks(path):
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(led.LedgerError):
        led.read_rows(path)
    path.write_text("[" * 200000)
    with pytest.raises(led.LedgerError):
        led.read_rows(path)


def test_a_write_never_prunes_a_reconciled_settling_row_early(path):
    """Adversary MED-1, second half: a reading that reconciles one caller's view must not delete the row for everyone."""
    row = take(path)
    led.release(row["id"], now=T0 + 10, path=path)
    take(path, holder="B", pool="claude", now=T0 + 20, reading_at=T0 + 15)         # a reader that sees it reconciled writes
    assert [x["state"] for x in led.read_rows(path)] == ["settling", "held"]       # still there for a caller with an older reading
    assert led.view(now=T0 + 21, reading_at=T0 + 5, path=path).rows[0]["state"] == "settling"


def test_the_cap_may_be_a_callable_of_the_counted_rows_and_admit_sees_only_unreconciled_rows(path):
    row = take(path, cap=1)
    led.release(row["id"], now=T0 + 10, path=path)
    seen = []
    take(path, holder="B", cap=lambda rows: seen.append([x["id"] for x in rows]) or 1, reading_at=lambda r: T0 + 50, now=T0 + 60,
         admit=lambda rows: seen.append(("admit", [x["id"] for x in rows])))
    assert seen == [[], ("admit", [])]                                              # reconciled: neither the cap nor admit counts it


def test_release_renew_attach_with_the_wrong_holder_change_nothing(path):
    row = take(path)
    assert led.release(row["id"], holder="B", path=path, now=T0 + 1) is None
    assert led.renew(row["id"], 60, holder="B", path=path, now=T0 + 1) is None
    assert led.attach(row["id"], ["x"], holder="B", path=path, now=T0 + 1) is None
    assert led.read_rows(path)[0] == row
    assert led.release(row["id"], holder="A", path=path, now=T0 + 1)["state"] == "settling"
