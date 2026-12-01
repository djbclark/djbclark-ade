"""Tests for verbatim standing `/goal` preservation across `ade-self-session` handoffs and `/baton`."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))

from test_self_session import (  # noqa: E402
    PRED,
    accept,
    run_args,
    setup as self_session_setup,  # noqa: F401
    ss,  # the module the shared fixtures use, so `ss.SessionError` is the class they raise (issue 1163)
)

OPERATOR_GOAL = (
    "keep working on what you think the most important thing or the lowest hanging fruit "
    "is at the moment, consulting me or near-frontier or frontier models as needed."
)


@pytest.mark.parametrize(
    "frontmatter, expected",
    [
        (f'goal: "{OPERATOR_GOAL}"', OPERATOR_GOAL),
        (f"goal: '{OPERATOR_GOAL}'", OPERATOR_GOAL),
        ('goal: "stop \\"/goal\\" from being clobbered"', 'stop "/goal" from being clobbered'),
        ("goal: 'don''t clobber /goal'", "don't clobber /goal"),
        ("goal: keep shipping clean fixes # inline comment", "keep shipping clean fixes"),
        ("goal: >-\n  first line of goal\n  second line of goal", "first line of goal second line of goal"),
        ("goal: >2\n  folded indent goal", "folded indent goal"),
        ("goal: |\n  line one\n  line two", "line one\nline two"),
        ("goal: |+\n  keep one\n  keep two", "keep one\nkeep two"),
        ("goal: | # note\n  literal body", "literal body"),
        ("goal: Safe \x1b[31mcolored\x1b[0m \u202egoal text", "Safe colored goal text"),
    ],
)
def test_checkpoint_frontmatter_goal_extracts_verbatim(tmp_path, frontmatter, expected):
    cp = tmp_path / "cp.md"
    cp.write_text(f"---\nrepo: djbclark-ade\n{frontmatter}\n---\nbody\n", encoding="utf-8")
    assert ss.checkpoint_frontmatter_goal(str(cp)) == expected


@pytest.mark.parametrize(
    "content",
    [
        "no frontmatter at all\n",
        "---\nrepo: djbclark-ade\n---\nno goal key\n",
        "---\ngoal: null\n---\n",
        "---\ngoal: ~\n---\n",
        "---\ngoal: \"\"\n---\n",
        "---\ngoal: \"<verbatim active /goal text, or omit when none>\"\n---\n",
        "---\ngoal: [a, b]\n---\n",
        "---\ngoal: {k: v}\n---\n",
        "---\ngoal: *alias\n---\n",
        "---\ngoal: one\ngoal: two\n---\n",
        "---\ngoal: \"unterminated\n---\n",
    ],
)
def test_checkpoint_frontmatter_goal_ignores_missing_null_or_malformed(tmp_path, content):
    cp = tmp_path / "cp.md"
    cp.write_text(content, encoding="utf-8")
    assert ss.checkpoint_frontmatter_goal(str(cp)) is None


def test_checkpoint_frontmatter_goal_refuses_multiline_unquoted_plain_scalar(tmp_path):
    cp = tmp_path / "plain_multi.md"
    cp.write_text("---\ngoal: first part\n  second part\n---\n", encoding="utf-8")
    with pytest.raises(ss.SessionError, match="multi-line unquoted plain scalar"):
        ss.checkpoint_frontmatter_goal(str(cp))


def test_checkpoint_frontmatter_goal_refuses_symlink_or_relative(tmp_path):
    real = tmp_path / "real.md"
    real.write_text("---\ngoal: keep working\n---\n", encoding="utf-8")
    link = tmp_path / "link.md"
    link.symlink_to(real)
    assert ss.checkpoint_frontmatter_goal(str(link)) is None
    assert ss.checkpoint_frontmatter_goal("relative/cp.md") is None


def test_handoff_carries_frontmatter_goal_into_record_prompt_and_finish(self_session_setup):
    service, native, checkpoint = self_session_setup
    checkpoint.write_text(
        f'---\nrepo: djbclark-ade\ngoal: "{OPERATOR_GOAL}"\n---\n# Handoff\nBody.\n',
        encoding="utf-8",
    )
    record = service.handoff(checkpoint, quiesced=True)
    assert record["goal"] == OPERATOR_GOAL
    assert record["goal_source"] == "checkpoint"

    call = run_args(native)
    prompt = call[-1]
    assert json.dumps(OPERATOR_GOAL, ensure_ascii=False) in prompt
    assert 'record["goal"]' in prompt
    assert "TEXT-ONLY" in prompt
    assert "Do NOT assert that your session /goal or get_goal reads active" in prompt
    assert "--goal" not in call
    assert record["goal_harness"] == "text_only"
    assert record["goal_state"] == "unverified_text_only"

    path = Path(record["record"])
    assert service.status(path)["goal"] == OPERATOR_GOAL
    accept(service, record, path)
    native.rows[PRED]["Status"] = "idle"
    finished = service.finish(path)
    assert finished["status"] == "archived"
    assert finished["goal"] == OPERATOR_GOAL
    assert finished["goal_source"] == "checkpoint"
    assert finished["goal_harness"] == "text_only"
    assert finished["goal_state"] == "unverified_text_only"


def test_handoff_native_goal_seeding_readback_verified_active_and_mismatch(self_session_setup):
    """Issue #1150: when Paseo advertises initialGoal capability, pass `--goal`, read back
    `Metadata['paseo.goal']`, and record `goal_harness` / `goal_state` (`verified_active`,
    `metadata_only`, or `mismatch`)."""
    service, native, checkpoint = self_session_setup
    checkpoint.write_text(f'---\ngoal: "{OPERATOR_GOAL}"\n---\nBody.\n', encoding="utf-8")

    # 1. Native seeding via provider capabilities + matching readback -> verified_active
    service.env["ADE_PASEO_GOAL_FLAG"] = "1"
    orig_inspect = service.inspect

    def inspect_native(agent_id):
        row = dict(orig_inspect(agent_id))
        if agent_id != PRED:
            row["Metadata"] = {
                "paseo.goal": {
                    "objective": OPERATOR_GOAL,
                    "harness": "native",
                    "seededAt": "2026-12-01T15:00:00Z",
                }
            }
        return row

    service.inspect = inspect_native
    record = service.handoff(checkpoint, quiesced=True)
    call = run_args(native)
    assert f"--goal={OPERATOR_GOAL}" in call
    assert "seeded via Paseo --goal" in call[-1]
    assert record["goal_harness"] == "native"
    assert record["goal_state"] == "verified_active"
    assert record["goal_seeded_at"] == "2026-12-01T15:00:00Z"

    # 2. Mismatch detected on inspect_goal_carry readback
    mismatch_row = {
        "Metadata": {
            "paseo.goal": {
                "objective": "different objective",
                "harness": "native",
            }
        }
    }
    res_mm = service.inspect_goal_carry(dict(record), mismatch_row)
    assert res_mm == {"goal_harness": "native", "goal_state": "mismatch"}

    # 3. metadata_only (e.g. Antigravity preserving #11387) stays unverified_text_only
    meta_row = {
        "Metadata": {
            "paseo.goal": {
                "objective": OPERATOR_GOAL,
                "harness": "metadata_only",
            }
        }
    }
    res_meta = service.inspect_goal_carry(dict(record), meta_row)
    assert res_meta == {"goal_harness": "metadata_only", "goal_state": "unverified_text_only"}


def test_handoff_pi_successor_injects_pi_goal_pacing_env(self_session_setup):
    """Issue #1150 + #1157: Pi self-handoffs inject default PI_GOAL_* continuation pacing env flags."""
    service, native, checkpoint = self_session_setup
    native.rows[PRED]["Provider"] = "pi"
    native.rows[PRED]["Model"] = "clinepass/cline-pass/deepseek-v4.1-flash"
    native.rows[PRED]["AvailableModes"] = []
    native.providers = [{"provider": "pi", "status": "available", "enabled": True, "modes": []}]
    checkpoint.write_text(f'---\ngoal: "{OPERATOR_GOAL}"\n---\nBody.\n', encoding="utf-8")
    record = service.handoff(checkpoint, quiesced=True)
    call = run_args(native)
    assert "PI_GOAL_MIN_INTERVAL_MS=30000" in call
    assert "PI_GOAL_MAX_INTERVAL_MS=1800000" in call
    assert "PI_GOAL_MAX_IDLE_CONTINUATIONS=5" in call
    assert record["goal_harness"] == "text_only"
    assert record["goal_state"] == "unverified_text_only"


def test_handoff_explicit_goal_asserts_equality_with_frontmatter_and_guards_replay(self_session_setup):
    service, native, checkpoint = self_session_setup
    checkpoint.write_text('---\ngoal: "older wording"\n---\nBody.\n', encoding="utf-8")

    # Conflicting --goal vs checkpoint frontmatter goal is refused (one authoritative source, no silent override).
    with pytest.raises(ss.SessionError, match="does not match checkpoint frontmatter goal"):
        service.handoff(checkpoint, quiesced=True, requested_goal=OPERATOR_GOAL)
    assert native.created == 0

    # Matching --goal and frontmatter goal passes and records both sources (including multiline literal `|-`).
    multi_goal = "First objective\nSecond objective"
    checkpoint.write_text("---\ngoal: |-\n  First objective\n  Second objective\n---\nBody.\n", encoding="utf-8")
    assert ss.goal_ident(multi_goal) == multi_goal
    assert ss.checkpoint_frontmatter_goal(str(checkpoint)) == multi_goal

    checkpoint.write_text(f'---\ngoal: "{OPERATOR_GOAL}"\n---\nBody.\n', encoding="utf-8")
    record = service.handoff(checkpoint, quiesced=True, requested_goal=OPERATOR_GOAL)
    assert record["goal"] == OPERATOR_GOAL
    assert record["goal_source"] == "requested+checkpoint"

    # Idempotent replay with same --goal succeeds and does not launch a second successor.
    same = service.handoff(checkpoint, quiesced=True, requested_goal=OPERATOR_GOAL)
    assert same["goal"] == OPERATOR_GOAL
    assert native.created == 1

    # Conflicting --goal on active transaction is refused.
    with pytest.raises(ss.SessionError, match="different requested goal"):
        service.handoff(checkpoint, quiesced=True, requested_goal="something else")

    # Empty or oversized --goal (and oversized frontmatter goal) is refused rather than truncated.
    with pytest.raises(ss.SessionError, match="non-empty"):
        ss.goal_ident("   \x1b[31m\x1b[0m  ")
    with pytest.raises(ss.SessionError, match="at most"):
        ss.goal_ident("x" * (ss.GOAL_LIMIT + 1))
    big_cp = checkpoint.parent / "big_goal.md"
    big_cp.write_text(f"---\ngoal: {'y' * (ss.GOAL_LIMIT + 5)}\n---\n", encoding="utf-8")
    with pytest.raises(ss.SessionError, match="refusing rather than truncating"):
        ss.checkpoint_frontmatter_goal(str(big_cp))


def test_handoff_inherits_goal_across_creation_refused_retry(self_session_setup):
    service, native, checkpoint = self_session_setup
    checkpoint.write_text("Plain checkpoint without frontmatter.\n", encoding="utf-8")

    # First attempt refused by Paseo before agent creation -> status creation-refused with goal recorded.
    native.run_result = (1, "", json.dumps({"error": {"code": "INVALID_THINKING_OPTION", "message": "bad thinking"}}))
    native.labelled = []
    refused = service.handoff(checkpoint, quiesced=True, requested_goal=OPERATOR_GOAL)
    assert refused["status"] == "creation-refused"
    assert refused["goal"] == OPERATOR_GOAL

    # Retry without repeating --goal inherits the recorded verbatim goal.
    native.run_result = None
    retried = service.handoff(checkpoint, quiesced=True)
    assert retried["status"] == "awaiting-ack"
    assert retried["goal"] == OPERATOR_GOAL
    assert json.dumps(OPERATOR_GOAL, ensure_ascii=False) in run_args(native)[-1]


def test_provider_ls_capability_probe_and_accept_mismatch_warning(self_session_setup):
    """Issue #1172: exercise provider ls `supportsInitialGoal` probe and `accept`-time mismatch warning."""
    service, native, checkpoint = self_session_setup
    checkpoint.write_text(f'---\ngoal: "{OPERATOR_GOAL}"\n---\nBody.\n', encoding="utf-8")

    # 1. Capability advertised via provider ls (no ADE_PASEO_GOAL_FLAG env override)
    orig_native = service.native

    def fake_native(*args, **kw):
        res = orig_native(*args, **kw)
        if args[:2] == ("provider", "ls") and isinstance(res, list):
            return [{**row, "capabilities": {"initialGoal": True}} if row.get("provider") == "claude" else row for row in res]
        return res

    service.native = fake_native
    assert service._provider_supports_initial_goal("claude") == (True, True)
    assert service._provider_supports_initial_goal("antigravity") == (False, False)

    # 2. accept-time readback mismatch emits a self.progress warning
    progress_msgs = []
    service.progress = progress_msgs.append
    record = service.handoff(checkpoint, quiesced=True)
    path = Path(record["record"])
    succ_id = record["successor"]
    native.rows[succ_id]["Metadata"] = {
        "paseo.goal": {
            "objective": "truncated or mutated objective",
            "harness": "native",
        }
    }
    accepted = accept(service, record, path)
    assert accepted["goal_harness"] == "native"
    assert accepted["goal_state"] == "mismatch"
    assert any("carried /goal mismatch at accept" in m for m in progress_msgs)


def test_skills_and_docs_document_goal_preservation():
    self_handoff = (ROOT / "skills" / "self-handoff" / "SKILL.md").read_text(encoding="utf-8")
    baton = (ROOT / "skills" / "baton" / "SKILL.md").read_text(encoding="utf-8")
    steps = (ROOT / "skills" / "steps" / "SKILL.md").read_text(encoding="utf-8")
    doc = (ROOT / "docs" / "self-session.md").read_text(encoding="utf-8")
    cli = (ROOT / "bin" / "ade-self-session").read_text(encoding="utf-8")

    assert 'goal: "' in self_handoff
    assert "Preserve active `/goal` across handoff and `/baton`" in baton
    assert "Do not assert" in baton or "do **not** assert" in baton
    assert "exit_plan_mode" in steps
    assert "Standing `/goal` survives handoff" in doc
    assert "'--goal'" in cli
