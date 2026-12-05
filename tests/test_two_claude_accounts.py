"""Two Claude subscriptions behind one aiuse pool_id: account keying and per-account wrap-up lines (2026-12-05).

aiuse reports a $200 Max 20x (djbclark@gmail.com) and a $20 Pro (djbclark@mit.edu) under the same `pool_id`
`anthropic:subscription` and family `default`; only `account` tells them apart, and a default `claude` launch runs as
cswap's ACTIVE account. Rows below are trimmed copies of a real `aiuse --available --json` (2026-12-05)."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import quota_nudge as nudge  # noqa: E402
import route_agent as r  # noqa: E402

MAX = "djbclark@gmail.com"
PRO = "djbclark@mit.edu"


def max_row(headroom=85.0, usable=True):
    return {"provider": "claude", "vendor": "anthropic", "pool_id": "anthropic:subscription", "account": MAX,
            "pool_family": "default", "usable_now": usable, "binding_window": "Claude Code weekly",
            "headroom_percent": headroom, "floor_percent": 5.0, "headroom_above_floor_percent": headroom - 5.0,
            "monthly_price": 200.0, "age_seconds": 30.0}


def pro_row(headroom=100.0, usable=True, weekly=100.0):
    return {"provider": "claude", "vendor": "anthropic", "pool_id": "anthropic:subscription", "account": PRO,
            "pool_family": "default", "usable_now": usable, "binding_window": "Claude Code 5-hour",
            "headroom_percent": headroom, "floor_percent": 20.0, "headroom_above_floor_percent": headroom - 20.0,
            "monthly_price": 20.0, "age_seconds": 30.0,
            "windows": [{"label": "Claude Code 5-hour", "remaining_percent": headroom, "headroom_percent": headroom,
                         "pool_family": "default", "state": "ok"},
                        {"label": "Claude Code weekly", "remaining_percent": weekly, "headroom_percent": weekly,
                         "pool_family": "default", "state": "ok"}]}


def claude(rows, active, monkeypatch):
    monkeypatch.setenv("ROUTE_AGENT_CLAUDE_ACTIVE_ACCOUNT", active)
    return r._providers_from_available(rows, 30.0).get("claude")


def test_pro_exhausted_does_not_read_as_max_headroom_for_default_launch(monkeypatch):
    entry = claude([max_row(85.0), pro_row(0.0, usable=False)], MAX, monkeypatch)
    assert entry["remaining"] == 85.0
    assert entry["account"] == MAX
    assert entry["floor_percent"] == 5.0
    assert [o["account"] for o in entry["other_accounts"]] == [PRO]
    assert entry["other_accounts"][0]["launchable"] is False


def test_max_headroom_is_never_offered_for_the_pro_account_and_vice_versa(monkeypatch):
    entry = claude([max_row(85.0), pro_row(40.0)], PRO, monkeypatch)
    assert entry["remaining"] == 40.0 and entry["account"] == PRO and entry["floor_percent"] == 20.0
    entry = claude([max_row(85.0), pro_row(40.0)], MAX, monkeypatch)
    assert entry["remaining"] == 85.0 and entry["account"] == MAX


def test_account_match_ignores_case_and_a_missing_active_row_reads_unavailable_not_the_other_account(monkeypatch):
    entry = claude([max_row(85.0), pro_row(40.0)], MAX.upper(), monkeypatch)
    assert entry["remaining"] == 85.0
    # the active (Max) account is absent from --available (exhausted): the Pro row must not stand in for it
    monkeypatch.setenv("ROUTE_AGENT_CLAUDE_ACTIVE_ACCOUNT", MAX)
    assert "claude" not in r._providers_from_available([pro_row(40.0)], 30.0)


def test_unknown_active_account_keeps_the_fail_closed_fold(monkeypatch):
    entry = claude([max_row(85.0), pro_row(40.0)], "", monkeypatch)
    assert entry["remaining"] == 40.0          # tightest wins; nothing is dropped
    assert "other_accounts" not in entry


def test_active_account_is_read_from_cswap_sequence_json(tmp_path, monkeypatch):
    monkeypatch.delenv("ROUTE_AGENT_CLAUDE_ACTIVE_ACCOUNT", raising=False)
    seq = tmp_path / "sequence.json"
    monkeypatch.setenv("CSWAP_SEQUENCE_JSON", str(seq))
    assert r.active_claude_account() is None                       # unreadable
    seq.write_text(json.dumps({"activeAccountNumber": 3, "accounts": {
        "2": {"email": MAX, "uuid": "x"}, "3": {"email": "DJBClark@MIT.edu"}}}))
    assert r.active_claude_account() == PRO
    seq.write_text(json.dumps({"activeAccountNumber": 9, "accounts": {"2": {"email": MAX}}}))
    assert r.active_claude_account() is None                       # unknown slot
    seq.write_text("[1]")
    assert r.active_claude_account() is None                       # malformed


def advisory(quota):
    return {row["pool"]: row for row in nudge.report(quota, profiles={})}


def test_wrap_up_lines_scale_with_the_accounts_price(monkeypatch):
    base = {"age_s": 30, "windows": {}}
    max_ = {**base, "remaining": 20.0, "floor_percent": 5.0, "account": MAX}
    pro = {**base, "remaining": 20.0, "floor_percent": 20.0, "account": PRO}
    rows = advisory({"max": max_, "pro": pro})
    # the same 20% left: ok on the $200 account (lines 5/15), a wrap-up trigger on the $20 one (lines 20/60)
    assert (rows["max"]["level"], rows["max"]["critical_left"], rows["max"]["conserve_left"]) == ("ok", 5, 15)
    assert (rows["pro"]["level"], rows["pro"]["critical_left"], rows["pro"]["conserve_left"]) == ("critical", 20, 60)
    assert rows["pro"]["basis"] == "floor_percent"
    assert advisory({"pro": {**pro, "remaining": 59.0}})["pro"]["level"] == "conserve"
    assert advisory({"pro": {**pro, "remaining": 61.0}})["pro"]["level"] == "ok"


def test_weekly_window_is_the_named_binding_window_for_pro(monkeypatch):
    pro = {"age_s": 30, "remaining": 35.0, "floor_percent": 20.0, "account": PRO,
           "windows": {"Claude Code 5-hour": 90.0, "Claude Code weekly": 35.0}}
    row = advisory({"claude": pro})["claude"]
    assert row["level"] == "conserve" and row["window"] == "Claude Code weekly"


def test_missing_or_invalid_floor_falls_back_to_the_global_lines():
    for floor in (None, 0, -3, float("nan"), True, "20", 101):
        row = advisory({"p": {"age_s": 1, "remaining": 25.0, "floor_percent": floor}})["p"]
        assert (row["level"], row["critical_left"], row["conserve_left"], row["basis"]) == ("conserve", 10, 30, "global")


def test_explicit_pool_override_beats_the_floor_and_old_config_has_no_derivation(tmp_path):
    cfg = tmp_path / "c.toml"
    quota = {"p": {"age_s": 1, "remaining": 25.0, "floor_percent": 20.0}}
    cfg.write_text("[thresholds]\ncritical_left=10\nconserve_left=30\nmax_age_seconds=60\n"
                   "critical_floor_multiple=1\nconserve_floor_multiple=3\n[pools.p]\nconserve_left=40\n")
    row = nudge.report(quota, config=cfg, profiles={})[0]
    assert (row["critical_left"], row["conserve_left"], row["level"]) == (20, 40, "conserve")   # floor 20 -> critical; 40 overridden
    cfg.write_text("[thresholds]\ncritical_left=10\nconserve_left=30\nmax_age_seconds=60\n")   # no multiples
    row = nudge.report(quota, config=cfg, profiles={})[0]
    assert (row["basis"], row["critical_left"], row["conserve_left"]) == ("global", 10, 30)


def test_reminder_prints_account_lines_and_the_other_account(capsys, monkeypatch):
    monkeypatch.setattr(nudge, "load_profiles", lambda *a, **k: {})
    quota = {"claude": {"age_s": 1, "remaining": 85.0, "floor_percent": 5.0, "account": MAX,
                        "windows": {"Claude Code weekly": 85.0},
                        "other_accounts": [{"account": PRO, "remaining": 100.0, "binding_window": "Claude Code 5-hour"}]}}
    nudge.print_reminder(quota)
    out = capsys.readouterr().out
    assert "claude: ok (85% left)" in out and MAX in out and "lines 5/15 (floor_percent)" in out
    assert f"not launchable by default: {PRO}" in out
