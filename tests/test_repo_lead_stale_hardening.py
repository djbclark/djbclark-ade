"""Hardening cases from the adversary review of the stale repo-lead change (2026-12-05)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import ade_lead_of as lead_of  # noqa: E402
from test_ade_lead_succession import write_link  # noqa: E402
from test_repo_lead_stale import (  # noqa: E402,F401
    DEAD, HEIR, PRED, finish_chain, inspect_of, isolated, rec_for, stored,
)


def test_retired_predecessor_stamp_does_not_block_takeover(tmp_path):
    """`finish` stamps ade.retired on the predecessor; a re-run must still be able to take over."""
    def tweak(native, repo_dir):
        native.rows[PRED]["Labels"] = {"ade.retired": "1"}

    _, _, _, finished, state, home = finish_chain(tmp_path, tweak=tweak)
    assert finished["repo_lead"]["status"] == "recorded" and finished["repo_lead"]["replaced"] == DEAD


def test_predecessor_in_another_repo_does_not_take_over(tmp_path):
    def tweak(native, repo_dir):
        native.rows[PRED]["Labels"] = {"ade.repo": "elsewhere"}

    _, _, _, finished, state, home = finish_chain(tmp_path, tweak=tweak)
    assert finished["repo_lead"]["status"] == "skipped-not-repo-lead"
    assert stored(state, home)["lead"] == DEAD


def test_live_agent_behind_an_unfinished_or_stale_handoff_record_keeps_the_record(tmp_path):
    """Records the succession readers ignore (archive-unknown without a reason, an old `acknowledged`) still hide a live lead."""
    state, home, rec = rec_for(tmp_path, DEAD)
    agents = {DEAD: {"Archived": True}, HEIR: {"Archived": False}}

    def assess():
        return lead_of.assess_repo_lead(rec, inspect=inspect_of(agents), state_dir=state, home=home)

    write_link(state, home, DEAD, HEIR, status="archive-unknown")  # crash between archive and the `archived` save
    assert assess()["state"] == "live"
    write_link(state, home, DEAD, HEIR, status="acknowledged", acknowledged_at="2020-01-01T00:00:00Z")
    assert assess()["state"] == "live"
    # two hops: DEAD -> MID (archived, handed off) -> HEIR (live)
    mid = "99999999-9999-4999-8999-999999999999"
    write_link(state, home, DEAD, mid, status="archive-unknown")
    write_link(state, home, mid, HEIR)
    agents[mid] = {"Archived": True}
    assert assess()["state"] == "live"
    agents[HEIR] = {"Archived": True}
    assert assess()["state"] == "stale"
    del agents[HEIR]  # a hop Paseo cannot show is no proof of death
    assert assess()["state"] == "unknown"
    # a record that exists but cannot be read is no proof either
    agents[HEIR] = {"Archived": True}
    unreadable = state / f"handoff-{HEIR}.json"
    unreadable.write_text("{")
    assert assess()["state"] == "unknown"


def stale_rows(*repos, state="stale", lead=DEAD):
    return [{"repo": r, "recorded": lead, "state": state, "remedy": "ade-self-session link ..."} for r in repos]


def fake_ping(tmp_path, exit_code=0):
    ping, log = tmp_path / "hermes-ping", tmp_path / "pings.log"
    ping.write_text(f"#!/bin/sh\necho \"$1\" >> {log}\nexit {exit_code}\n")
    ping.chmod(0o755)
    return ping, log


def count(log):
    return len(log.read_text().splitlines()) if log.exists() else 0


def test_notice_ledger_survives_outage_and_partial_runs_and_caps_pings(tmp_path):
    ledger = tmp_path / "ledger.json"
    ping, log = fake_ping(tmp_path)

    def run(rows, **kw):
        return lead_of._notify_stale(rows, ledger=ledger, hermes_ping=ping, dry_run=False, **kw)

    run(stale_rows("a", "b"))
    assert count(log) == 2
    run(stale_rows("a", state="unknown"), full_run=True)  # outage on `a`; `b` has no row but only a full run... see below
    run(stale_rows("a", "b"), full_run=True)
    # an unknown row never clears `a`; `b` had no row in the outage run, so a full run dropped it and it pings again
    assert count(log) == 3
    run(stale_rows("a", state="live"))  # a positive live row clears only `a`
    run(stale_rows("a"))
    assert count(log) == 4
    run([], full_run=True)  # both records gone
    assert json.loads(ledger.read_text()) == {}
    events = run(stale_rows("r1", "r2", "r3", "r4", "r5"))
    assert count(log) == 4 + lead_of.NOTIFY_MAX_PINGS
    assert any("ping cap" in e for e in events)
    assert len(json.loads(ledger.read_text())) == lead_of.NOTIFY_MAX_PINGS  # written per delivered ping


def test_partial_run_never_clears_other_repos(tmp_path):
    ledger = tmp_path / "ledger.json"
    ping, log = fake_ping(tmp_path)
    lead_of._notify_stale(stale_rows("a", "b"), ledger=ledger, hermes_ping=ping, dry_run=False)
    lead_of._notify_stale(stale_rows("a", state="unknown"), ledger=ledger, hermes_ping=ping, dry_run=False)  # not full
    lead_of._notify_stale(stale_rows("a", "b"), ledger=ledger, hermes_ping=ping, dry_run=False)
    assert count(log) == 2


def test_notice_ledger_tolerates_a_malformed_or_symlinked_file(tmp_path):
    ledger = tmp_path / "ledger.json"
    ping, log = fake_ping(tmp_path)
    ledger.write_text(json.dumps({"a": "not-a-dict", "b": {"lead": DEAD}}))
    ledger.chmod(0o600)
    lead_of._notify_stale(stale_rows("a", "b"), ledger=ledger, hermes_ping=ping, dry_run=False)
    assert count(log) == 1  # `b` already notified, `a`'s junk entry ignored
    ledger.unlink()
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps({"a": {"lead": DEAD}}))
    elsewhere.chmod(0o600)
    ledger.symlink_to(elsewhere)
    events = lead_of._notify_stale(stale_rows("a"), ledger=ledger, hermes_ping=ping, dry_run=False)
    assert count(log) == 2 and any("not written" in e or "symlink" in e for e in events)  # a symlink is never followed
