"""bin/ade_lead_succession.py: a lead's replacement chain, read from ade-self-session's handoff records (offline)."""
import json
import os
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import ade_lead_succession as succ  # noqa: E402

A, B, C, D = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-00000000000{n}" for n in "1234")
STRANGER = "99999999-0000-4000-8000-000000000009"


def write_link(state: Path, home_dir: Path, pred: str, nxt: str, status="archived", ack="ok", **over):
    state.mkdir(parents=True, exist_ok=True)
    rec = {"schema_version": 1, "kind": "handoff", "predecessor": pred, "successor": nxt, "home": str(home_dir.resolve()),
           "status": status, "ack": ack}
    rec.update(over)
    if ack == "ok":  # the ack names the successor as finally recorded, so an overridden successor is tested on its own
        rec["ack"] = {"agent_id": rec["successor"]}
    (state / f"handoff-{pred}.json").write_text(json.dumps(rec))


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "self-session", tmp_path / "paseo-home"


def chain3(state, home):
    for pred, nxt in ((A, B), (B, C), (C, D)):
        write_link(state, home, pred, nxt)


def test_three_step_chain_resolves_forward_and_back(ledger):
    state, home = ledger
    chain3(state, home)
    assert succ.chain(A, state, home) == [A, B, C, D]
    assert succ.effective_lead(A, state, home) == D and succ.effective_lead(C, state, home) == D
    assert succ.effective_lead(D, state, home) == D
    assert succ.predecessors(D, state, home) == {A, B, C}
    assert succ.lineage(D, state, home) == {A, B, C, D}
    assert succ.lineage(B, state, home) == {A, B}  # a mid-chain id inherits only what came before it


def test_unreplaced_lead_is_its_own_lineage(ledger):
    state, home = ledger
    assert succ.effective_lead(A, state, home) == A and succ.lineage(A, state, home) == {A}  # no state dir at all
    chain3(state, home)
    assert succ.lineage(STRANGER, state, home) == {STRANGER}


@pytest.mark.parametrize("bad", [
    {"status": "awaiting-ack"}, {"status": "acknowledged"}, {"status": "archive-unknown"}, {"status": "creation-unknown"}, {"status": "creation-refused"},
    {"ack": None}, {"ack": {"agent_id": STRANGER}}, {"kind": "compact"}, {"predecessor": STRANGER},
    {"home": "/somewhere/else"}, {"successor": "not-a-uuid"}, {"successor": B}, {"successor": None},
])
def test_incomplete_or_foreign_record_is_no_link(ledger, bad):
    state, home = ledger
    write_link(state, home, A, B)
    write_link(state, home, B, C, **bad)  # the second hop is broken
    assert succ.chain(A, state, home) == [A, B]
    assert succ.effective_lead(A, state, home) == B
    assert succ.predecessors(C, state, home) == set()


def test_the_successor_of_a_record_is_checked_on_its_own(ledger):
    """Each bad successor carries a matching ack, so only the successor check itself can reject it (mutation guard)."""
    state, home = ledger
    for bad in ("not-a-uuid", B, None, 7, "AAAA"):  # B is the predecessor of its own record: a self-link
        write_link(state, home, B, C, successor=bad)
        assert succ.successor_of(B, state, home) is None, bad


def test_recent_lineage_is_bounded_but_lineage_is_whole(ledger):
    state, home = ledger
    ids = [f"{i:08x}-0000-4000-8000-000000000000" for i in range(1, 31)]
    for pred, nxt in zip(ids, ids[1:], strict=False):
        write_link(state, home, pred, nxt)
    head = ids[-1]
    assert len(succ.lineage(head, state, home)) == 30
    recent = succ.recent_lineage(head, state, home)
    assert recent == [head, *reversed(ids[-1 - succ.RECENT_PREDECESSORS:-1])]  # nearest first, bounded
    assert len(recent) == succ.RECENT_PREDECESSORS + 1
    assert succ.effective_lead(ids[0], state, home) == head  # no hop cap on the forward walk


def test_a_fifo_or_nested_json_record_never_hangs_or_raises(ledger):
    state, home = ledger
    write_link(state, home, A, B)
    state.joinpath(f"handoff-{B}.json").write_text("[" * 200000)  # RecursionError in a naive json.loads
    assert succ.effective_lead(A, state, home) == B
    (state / f"handoff-{B}.json").unlink()
    os.mkfifo(state / f"handoff-{B}.json")
    assert succ.effective_lead(A, state, home) == B  # O_NONBLOCK: a FIFO is neither opened blocking nor followed


def test_corrupt_oversized_symlinked_and_misnamed_records_are_no_link(ledger, tmp_path):
    state, home = ledger
    write_link(state, home, A, B)
    (state / f"handoff-{B}.json").write_text("{not json")
    assert succ.effective_lead(A, state, home) == B
    (state / f"handoff-{B}.json").write_text(json.dumps({"pad": "x" * (succ.MAX_RECORD_BYTES + 1)}))
    assert succ.effective_lead(A, state, home) == B
    (state / f"handoff-{B}.json").unlink()
    real = tmp_path / "elsewhere.json"
    write_link(tmp_path, home, B, C)
    (tmp_path / f"handoff-{B}.json").rename(real)
    os.symlink(real, state / f"handoff-{B}.json")
    assert succ.effective_lead(A, state, home) == B and succ.predecessors(C, state, home) == set()
    (state / "handoff-notauuid.json").write_text("{}")  # a stray name is skipped, not an error
    assert succ.predecessors(B, state, home) == {A}
    assert succ.successor_of("not-a-uuid", state, home) is None


def test_record_for_a_different_daemon_home_is_ignored(ledger, tmp_path):
    state, home = ledger
    write_link(state, tmp_path / "other-home", A, B)
    assert succ.effective_lead(A, state, home) == A and succ.predecessors(B, state, home) == set()


def test_cycle_raises_and_never_loops(ledger):
    state, home = ledger
    write_link(state, home, A, B)
    write_link(state, home, B, C)
    write_link(state, home, C, A)
    with pytest.raises(succ.SuccessionError):
        succ.chain(A, state, home)
    with pytest.raises(succ.SuccessionError):  # the backward walk terminates too, and resolves nothing
        succ.predecessors(A, state, home)
    with pytest.raises(succ.SuccessionError):
        succ.lineage(B, state, home)


def test_defaults_come_from_the_environment(tmp_path, monkeypatch):
    state, home = tmp_path / "s", tmp_path / "h"
    chain3(state, home)
    monkeypatch.setenv("ADE_SELF_SESSION_STATE", str(state))
    monkeypatch.setenv("PASEO_HOME", str(home))
    assert succ.effective_lead(A) == D and succ.lineage(D) == {A, B, C, D}


def test_a_group_writable_record_and_a_relative_home_are_no_link(ledger):
    state, home = ledger
    write_link(state, home, A, B)
    assert succ.successor_of(A, state, home) == B
    os.chmod(state / f"handoff-{A}.json", 0o664)  # planted-record defence: group/world-writable files never count
    assert succ.successor_of(A, state, home) is None
    write_link(state, home, C, D, home=".")
    assert succ.successor_of(C, state, home) is None
    write_link(state, home, B, C, home=None)  # a missing/non-string home was read as the literal "None" path
    assert succ.successor_of(B, state, home) is None


def test_a_record_owned_by_someone_else_is_no_link(ledger, monkeypatch):
    state, home = ledger
    write_link(state, home, A, B)
    assert succ.successor_of(A, state, home) == B
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(state / f"handoff-{A}.json").st_uid + 1)
    assert succ.successor_of(A, state, home) is None
