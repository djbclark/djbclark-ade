"""Automatic `/loose` and LEAD lifecycle decision engine + per-handoff route evaluator (#1143).

Implements operator requirements (2026-12-01, Issue #1143):
1. Automatic lifecycle choice (`keep_working`, `handoff`, `finish_archive`, or `compact` under
   active-transaction wall pressure) without routine operator prompting.
2. Pre-compaction evaluation using actual context utilization/headroom, growth, expected next
   work, compaction vs cold-start/checkpoint/working-knowledge costs, active transactions, and
   standing role guards (`~81%` is an illustrative transfer zone, never a blind cutoff).
3. Per-handoff evaluation of the best available eligible provider/model/reasoning effort for the
   remaining work profile and fresh quota/cost — preferring cheaper qualified leads for watch and
   external-wait tails, escalating only for complex code/security decisions, surfacing the
   effective router floor (not merely aiuse's display floor), and NEVER inheriting frontier
   `astra` or `fable` automatically.
4. Safety invariants: preserve unattended (`yolo`) mode, standing watcher roles, and never force
   or archive before explicit successor acknowledgement.
5. Observable structured decision records persisted atomically (`0600`) when requested.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

VALID_WORK_PROFILES = (
    "done",
    "external_waits",
    "coordination",
    "routine_code",
    "complex_code",
    "security_review",
)

# Ordered route_agent.py kinds to evaluate per remaining work profile.
WORK_PROFILE_ROUTE_KINDS: dict[str, tuple[str, ...]] = {
    "done": (),
    "external_waits": ("bulk", "code", "judgment"),
    "coordination": ("code", "bulk", "judgment"),
    "routine_code": ("code", "judgment"),
    "complex_code": ("judgment", "code"),
    "security_review": ("judgment",),
}

# Expected additional context utilization percentage for the next wave of work.
WORK_PROFILE_GROWTH_PCT: dict[str, float] = {
    "done": 0.0,
    "external_waits": 4.0,
    "coordination": 8.0,
    "routine_code": 12.0,
    "complex_code": 18.0,
    "security_review": 15.0,
}

# Estimated token-equivalent cost of losing warm in-session working knowledge on transfer.
WORK_PROFILE_KNOWLEDGE_LOSS_TOKENS: dict[str, int] = {
    "done": 0,
    "external_waits": 10_000,
    "coordination": 25_000,
    "routine_code": 45_000,
    "complex_code": 140_000,
    "security_review": 110_000,
}

# Desired ceiling reasoning effort per remaining work profile when auto-routing a successor.
WORK_PROFILE_MAX_EFFORT: dict[str, str] = {
    "external_waits": "low",
    "coordination": "medium",
    "routine_code": "medium",
    "complex_code": "high",
    "security_review": "high",
}

EFFORT_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3, "max": 4, "ultracode": 4}

# Frontier-only model markers that MUST NEVER be automatically selected or inherited on handoff.
FRONTIER_MODEL_MARKERS = ("astra", "fable")

DEFAULT_QUOTA_FLOOR = 15.0
DEFAULT_COMPACTION_COST_TOKENS = 150_000
DEFAULT_COLD_START_COST_TOKENS = 35_000
DEFAULT_CHECKPOINT_OVERHEAD_TOKENS = 12_000
DEFAULT_AUTO_COMPACT_WALL_PCT = 88.0
DEFAULT_PRECOMPACT_ZONE_PCT = 78.0
DEFAULT_MODERATE_ZONE_PCT = 65.0
DEFAULT_FRESH_SUCCESSOR_MAX_PCT = 60.0
DEFAULT_LOW_HEADROOM_TOKENS = 60_000
MAX_ROUTE_CANDIDATE_ATTEMPTS = 6
_SAFE_POOL_RE = re.compile(r"^[a-zA-Z0-9_.-]+$")
_THINKING_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def is_frontier_model(model: str | None) -> bool:
    """True when `model` names a frontier-only model (`astra`, `fable`) barred from automatic handoff."""
    if not isinstance(model, str) or not model.strip():
        return False
    low = model.strip().lower()
    return any(marker in low for marker in FRONTIER_MODEL_MARKERS)


def model_cost_tier(provider: str | None, model: str | None, thinking: str | None = None) -> str:
    """Coarse observable cost tier (`frontier`, `high`, `standard`, `economy`, `unknown`)."""
    low_m = (model or "").strip().lower()
    low_p = (provider or "").strip().lower()
    low_t = (thinking or "").strip().lower()
    if not low_m and not low_p:
        return "unknown"
    if is_frontier_model(low_m):
        return "frontier"
    if "opus" in low_m or ("neon" in low_m and low_t == "high") or (low_p == "codex" and low_t == "high"):
        return "high"
    if any(tok in low_m for tok in ("carbon", "haiku", "flash", "mini", "nano", "lite", "small")):
        return "economy"
    return "standard"


COST_TIER_RANK: dict[str, int] = {
    "economy": 1,
    "standard": 2,
    "high": 3,
    "frontier": 4,
    "unknown": 2,
}


def cap_thinking_for_profile(thinking: str | None, work_profile: str) -> str | None:
    """Right-size reasoning effort for the remaining work profile (never escalates past router output)."""
    max_eff = WORK_PROFILE_MAX_EFFORT.get(work_profile)
    if not thinking or not isinstance(thinking, str) or not _THINKING_RE.fullmatch(thinking):
        return max_eff
    if not max_eff:
        return thinking
    cur_r = EFFORT_RANK.get(thinking.lower())
    cap_r = EFFORT_RANK.get(max_eff.lower())
    if cur_r is not None and cap_r is not None and cur_r > cap_r:
        return max_eff
    return thinking


def effective_pool_floor(
    pool: str,
    kind: str,
    *,
    cwd: str | Path,
    quota_info: Mapping[str, Any] | None = None,
    route_mod: Any = None,
    default_floor: float = DEFAULT_QUOTA_FLOOR,
) -> dict[str, Any]:
    """Compute the binding effective router floor for `(pool, kind, cwd)` and explain its source.

    Surfaces why a pool may appear above `aiuse`'s 5% display floor yet be ineligible under the
    handoff router (e.g. `codex` at 20% remaining vs `estimate_floor(codex:judgment)=25%`).
    """
    info = dict(quota_info) if isinstance(quota_info, Mapping) else {}
    components: dict[str, float] = {"default_floor": float(default_floor)}
    floor = float(default_floor)
    source = f"default_floor({default_floor:g}%)"

    if route_mod is None:
        try:
            here = str(Path(__file__).resolve().parent)
            if here not in sys.path:
                sys.path.insert(0, here)
            import route_agent as route_mod  # type: ignore[no-redef]
        except Exception:  # noqa: BLE001 - standalone copy fallback
            route_mod = None

    if route_mod is not None and isinstance(pool, str) and pool:
        svc = getattr(route_mod, "BY_NAME", {}).get(pool)
        if svc is not None:
            res = _finite(getattr(svc, "reserve_floor", 0.0)) or 0.0
            if res > 0:
                components["reserve_floor"] = res
                if res > floor:
                    floor, source = res, f"reserve_floor({pool})={res:g}%"
            plenty_kinds = getattr(svc, "plenty_kinds", ()) or ()
            if kind in plenty_kinds:
                plenty = _finite(getattr(route_mod, "PLENTY_MIN", 20.0)) or 20.0
                components["plenty_min"] = plenty
                if plenty > floor:
                    floor, source = plenty, f"plenty_min({pool}:{kind})={plenty:g}%"
            try:
                repo = route_mod.repo_of(str(cwd))
                est_floor, _cap = route_mod.estimate_floor(svc, kind, info, repo)
                est_val = _finite(est_floor) or 0.0
                if est_val > 0:
                    components["estimate_floor"] = est_val
                    if est_val > floor:
                        floor, source = est_val, f"estimate_floor({pool}:{kind})={est_val:g}%"
            except Exception:  # noqa: BLE001
                pass
        repo_scoped = getattr(route_mod, "REPO_SCOPED", {}) or {}
        scope = repo_scoped.get(pool)
        if scope is not None:
            sc_floor = _finite(getattr(scope, "min_headroom", 0.0)) or 0.0
            if sc_floor > 0:
                components["repo_scope_floor"] = sc_floor
                if sc_floor > floor:
                    floor, source = sc_floor, f"repo_scope_floor({pool})={sc_floor:g}%"

    remaining = _finite(info.get("remaining"))
    display_floor = _finite(info.get("display_floor"))
    below_floor = remaining is not None and remaining < floor
    return {
        "pool": pool,
        "kind": kind,
        "remaining_pct": remaining,
        "effective_floor_pct": floor,
        "floor_source": source,
        "floor_components": components,
        "display_floor_pct": display_floor,
        "below_floor": below_floor,
        "eligible": (remaining is None or not below_floor),
    }


def _parse_routed_model_spec(agent: str, raw_model: str) -> tuple[str, str, str | None] | None:
    if not isinstance(agent, str) or not agent.strip() or not isinstance(raw_model, str) or not raw_model.strip():
        return None
    try:
        spec = shlex.split(raw_model)
    except ValueError:
        return None
    if not spec or len(spec) not in (1, 3):
        return None
    if len(spec) == 3 and spec[1] != "--effort":
        return None
    provider = agent.strip()
    model = spec[0].strip()
    effort = spec[2].strip() if len(spec) == 3 else None
    if not provider or not model or any(c.isspace() for c in model) or model.startswith("-"):
        return None
    if effort is not None and not _THINKING_RE.fullmatch(effort):
        return None
    return provider, model, effort


def evaluate_handoff_route(
    work_profile: str,
    *,
    cwd: str | Path,
    lead_id: str,
    current_provider: str | None = None,
    current_model: str | None = None,
    current_thinking: str | None = None,
    role: str | None = None,
    excluded_pools: Sequence[str] = (),
    runner: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
    route_planner: Callable[[str, list[str]], dict[str, Any] | None] | None = None,
    mode_verifier: Callable[[str, str], dict[str, Any] | None] | None = None,
    quota_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate the best available eligible successor route for `work_profile` on a handoff.

    Never selects `astra` or `fable`. Enforces effective router floors, fresh quota, role pool
    constraints, and unattended mode verification (`mode_verifier` when provided).
    """
    if work_profile not in VALID_WORK_PROFILES:
        raise ValueError(f"unsupported work_profile: {work_profile!r}")
    kinds = WORK_PROFILE_ROUTE_KINDS[work_profile]
    if not kinds:
        return {
            "work_profile": work_profile,
            "eligible": False,
            "selected": None,
            "candidates_evaluated": [],
            "reason": "no-route-needed-for-done-profile",
        }

    route_script = str(Path(__file__).resolve().with_name("route_agent.py"))
    run_fn = runner or subprocess.run
    run_env = dict(os.environ if env is None else env)
    base_excluded = {p for p in excluded_pools if isinstance(p, str) and _SAFE_POOL_RE.fullmatch(p)}

    route_mod = None
    snapshot: Mapping[str, Any] = quota_snapshot if isinstance(quota_snapshot, Mapping) else {}
    role_allowed: set[str] | None = None
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import route_agent as route_mod  # type: ignore[no-redef]
        if not snapshot and route_planner is None:
            loaded, _age = route_mod.load_snapshot(bypass_memo=True)
            if isinstance(loaded, dict):
                snapshot = loaded
        if role:
            role_allowed = route_mod.role_allowed_pools(role)
    except Exception:  # noqa: BLE001
        route_mod = None
        if role:
            role_allowed = set()

    if role_allowed is not None and not role_allowed:
        return {
            "work_profile": work_profile,
            "eligible": False,
            "selected": None,
            "candidates_evaluated": [],
            "reason": f"role-{role}-has-no-accepted-pools",
        }

    def _call_planner(kind: str, excluded: list[str]) -> dict[str, Any] | None:
        if route_planner is not None:
            return route_planner(kind, excluded)
        argv = [
            sys.executable,
            route_script,
            "plan",
            "--kinds",
            kind,
            "--json",
            "--lead",
            lead_id or "self-handoff",
            "--slice",
            f"handoff-{work_profile}",
            "--cwd",
            str(cwd),
        ]
        if role:
            argv.extend(("--role", role))
        for pool in excluded:
            argv.extend(("--exclude", pool))
        try:
            res = run_fn(argv, env=run_env, capture_output=True, text=True, timeout=60)
            if res.returncode != 0:
                return None
            return json.loads(res.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            return None

    evaluated: list[dict[str, Any]] = []
    stale_seen = False

    for kind in kinds:
        excluded = set(base_excluded)
        for _ in range(MAX_ROUTE_CANDIDATE_ATTEMPTS):
            data = _call_planner(kind, sorted(excluded))
            if not isinstance(data, dict):
                evaluated.append({
                    "kind": kind,
                    "service": None,
                    "accepted": False,
                    "reject_reason": "router-unavailable",
                })
                break
            if data.get("stale") is not False:
                stale_seen = True
                evaluated.append({
                    "kind": kind,
                    "service": None,
                    "accepted": False,
                    "reject_reason": "quota-snapshot-stale",
                })
                break
            slices = data.get("slices")
            if not isinstance(slices, list) or len(slices) != 1 or not isinstance(slices[0], dict):
                evaluated.append({
                    "kind": kind,
                    "service": None,
                    "accepted": False,
                    "reject_reason": "router-invalid-plan",
                })
                break
            row = slices[0]
            svc_name = row.get("service")
            if not isinstance(svc_name, str) or not svc_name or not _SAFE_POOL_RE.fullmatch(svc_name):
                evaluated.append({
                    "kind": kind,
                    "service": None,
                    "accepted": False,
                    "reject_reason": str(row.get("why") or "no-eligible-pool"),
                    "barred": row.get("barred") if isinstance(row.get("barred"), list) else [],
                })
                break
            if svc_name in excluded:
                break

            q_info = dict(snapshot.get(svc_name) or {}) if isinstance(snapshot.get(svc_name), Mapping) else {}
            row_rem = _finite(row.get("remaining"))
            if row_rem is not None and "remaining" not in q_info:
                q_info["remaining"] = row_rem
            floor_info = effective_pool_floor(svc_name, kind, cwd=cwd, quota_info=q_info, route_mod=route_mod)
            if row_rem is not None:
                floor_info["remaining_pct"] = row_rem
                floor_info["below_floor"] = row_rem < floor_info["effective_floor_pct"]
                floor_info["eligible"] = not floor_info["below_floor"]

            parsed = _parse_routed_model_spec(str(row.get("agent") or ""), str(row.get("model") or ""))
            if parsed is None:
                evaluated.append({
                    "kind": kind,
                    "service": svc_name,
                    "accepted": False,
                    "reject_reason": "invalid-model-spec",
                    **floor_info,
                })
                excluded.add(svc_name)
                continue
            target_provider, target_model, routed_effort = parsed
            target_thinking = cap_thinking_for_profile(routed_effort, work_profile)

            if role_allowed is not None and svc_name not in role_allowed:
                evaluated.append({
                    "kind": kind,
                    "service": svc_name,
                    "provider": target_provider,
                    "model": target_model,
                    "accepted": False,
                    "reject_reason": f"role-{role}-pool-not-allowed",
                    **floor_info,
                })
                excluded.add(svc_name)
                continue

            if is_frontier_model(target_model):
                evaluated.append({
                    "kind": kind,
                    "service": svc_name,
                    "provider": target_provider,
                    "model": target_model,
                    "accepted": False,
                    "reject_reason": "frontier-model-disallowed-on-auto-handoff",
                    **floor_info,
                })
                excluded.add(svc_name)
                continue

            if floor_info["below_floor"]:
                evaluated.append({
                    "kind": kind,
                    "service": svc_name,
                    "provider": target_provider,
                    "model": target_model,
                    "accepted": False,
                    "reject_reason": (
                        f"below-effective-router-floor("
                        f"{floor_info['remaining_pct']:.0f}%<{floor_info['effective_floor_pct']:.0f}% "
                        f"via {floor_info['floor_source']})"
                    ),
                    **floor_info,
                })
                excluded.add(svc_name)
                continue

            mode_plan = None
            if mode_verifier is not None:
                try:
                    mode_plan = mode_verifier(target_provider, target_model)
                except Exception as exc:  # noqa: BLE001
                    evaluated.append({
                        "kind": kind,
                        "service": svc_name,
                        "provider": target_provider,
                        "model": target_model,
                        "accepted": False,
                        "reject_reason": f"mode-verification-failed: {exc}",
                        **floor_info,
                    })
                    excluded.add(svc_name)
                    continue
                if mode_plan is None:
                    evaluated.append({
                        "kind": kind,
                        "service": svc_name,
                        "provider": target_provider,
                        "model": target_model,
                        "accepted": False,
                        "reject_reason": "unattended-mode-unsupported",
                        **floor_info,
                    })
                    excluded.add(svc_name)
                    continue

            selected = {
                "service": svc_name,
                "provider": target_provider,
                "model": target_model,
                "thinking": target_thinking,
                "routed_thinking": routed_effort,
                "kind": kind,
                "remaining_pct": floor_info["remaining_pct"],
                "effective_floor_pct": floor_info["effective_floor_pct"],
                "floor_source": floor_info["floor_source"],
                "floor_components": floor_info["floor_components"],
                "cost_tier": model_cost_tier(target_provider, target_model, target_thinking),
                "why": str(row.get("why") or f"routed {kind} via {svc_name}"),
            }
            if mode_plan is not None:
                selected["mode_plan"] = mode_plan
            evaluated.append({
                "kind": kind,
                "service": svc_name,
                "provider": target_provider,
                "model": target_model,
                "thinking": target_thinking,
                "accepted": True,
                "reject_reason": None,
                **floor_info,
            })
            stepped_down = (
                COST_TIER_RANK.get(selected["cost_tier"], 2)
                < COST_TIER_RANK.get(model_cost_tier(current_provider, current_model, current_thinking), 2)
            )
            return {
                "work_profile": work_profile,
                "eligible": True,
                "selected": selected,
                "stepped_down_cost": stepped_down,
                "candidates_evaluated": evaluated,
                "reason": (
                    f"selected {target_provider}/{target_model}"
                    + (f" (thinking={target_thinking})" if target_thinking else "")
                    + f" via {svc_name} ({kind}, floor={floor_info['effective_floor_pct']:g}% "
                    + f"{floor_info['floor_source']})"
                ),
            }

    reason = "quota-snapshot-stale" if stale_seen else "no-eligible-successor-route"
    return {
        "work_profile": work_profile,
        "eligible": False,
        "selected": None,
        "stepped_down_cost": False,
        "candidates_evaluated": evaluated,
        "reason": reason,
    }


def evaluate_lifecycle(
    *,
    work_profile: str = "coordination",
    context_pct: float | None = None,
    context_tokens: int | None = None,
    context_ceiling: int | None = None,
    headroom_tokens: int | None = None,
    growth_tokens: int | None = None,
    fresh_successor: bool = False,
    active_transactions: bool = False,
    open_items_count: int = 0,
    active_claims_count: int = 0,
    standing_role: str | None = None,
    is_top_level: bool = True,
    current_provider: str | None = None,
    current_model: str | None = None,
    current_thinking: str | None = None,
    cwd: str | Path = ".",
    lead_id: str = "",
    role: str | None = None,
    excluded_pools: Sequence[str] = (),
    compaction_cost_tokens: int = DEFAULT_COMPACTION_COST_TOKENS,
    cold_start_cost_tokens: int = DEFAULT_COLD_START_COST_TOKENS,
    checkpoint_overhead_tokens: int = DEFAULT_CHECKPOINT_OVERHEAD_TOKENS,
    auto_compact_wall_pct: float = DEFAULT_AUTO_COMPACT_WALL_PCT,
    route_evaluator: Callable[..., dict[str, Any]] | None = None,
    route_planner: Callable[[str, list[str]], dict[str, Any] | None] | None = None,
    mode_verifier: Callable[[str, str], dict[str, Any] | None] | None = None,
    quota_snapshot: Mapping[str, Any] | None = None,
    runner: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Decide automatically: `keep_working`, `handoff`, `finish_archive`, or `compact`.

    Never asks the operator for a routine lifecycle choice; returns full observable decision
    telemetry, cost comparison, effective router floors, and safety invariants.
    """
    if work_profile not in VALID_WORK_PROFILES:
        raise ValueError(f"unsupported work_profile: {work_profile!r}")

    pct = _finite(context_pct)
    if pct is None and isinstance(context_tokens, int) and isinstance(context_ceiling, int) and context_ceiling > 0:
        pct = round((context_tokens / context_ceiling) * 100.0, 1)
    if headroom_tokens is None and isinstance(context_tokens, int) and isinstance(context_ceiling, int):
        headroom_tokens = max(0, context_ceiling - context_tokens)

    growth_est_pct = WORK_PROFILE_GROWTH_PCT[work_profile]
    projected_pct = round(pct + growth_est_pct, 1) if pct is not None else None

    if pct is None:
        compaction_risk = "unknown"
    elif pct >= DEFAULT_PRECOMPACT_ZONE_PCT or (projected_pct is not None and projected_pct >= auto_compact_wall_pct) or (
        headroom_tokens is not None and headroom_tokens <= DEFAULT_LOW_HEADROOM_TOKENS
    ):
        compaction_risk = "high"
    elif pct >= DEFAULT_MODERATE_ZONE_PCT or (projected_pct is not None and projected_pct >= DEFAULT_PRECOMPACT_ZONE_PCT):
        compaction_risk = "moderate"
    else:
        compaction_risk = "low"

    knowledge_loss = WORK_PROFILE_KNOWLEDGE_LOSS_TOKENS[work_profile]
    transfer_cost = cold_start_cost_tokens + checkpoint_overhead_tokens + knowledge_loss
    current_tier = model_cost_tier(current_provider, current_model, current_thinking)
    expensive_lead = current_tier in ("frontier", "high")

    cost_comparison = {
        "compaction_cost_tokens": compaction_cost_tokens,
        "cold_start_cost_tokens": cold_start_cost_tokens,
        "checkpoint_overhead_tokens": checkpoint_overhead_tokens,
        "working_knowledge_loss_tokens": knowledge_loss,
        "transfer_total_tokens": transfer_cost,
        "transfer_cheaper_than_compaction": transfer_cost < compaction_cost_tokens,
        "current_cost_tier": current_tier,
        "projected_context_pct": projected_pct,
        "compaction_risk": compaction_risk,
    }

    standing = standing_role.strip() if isinstance(standing_role, str) and standing_role.strip() else None
    safety_invariants = {
        "unattended_mode_preserved": True,
        "require_ack_before_archive": True,
        "no_force_archive": True,
        "standing_role_preserved": standing is not None,
        "never_auto_astra": True,
        "operator_prompt_required": False,
    }

    base: dict[str, Any] = {
        "schema_version": 1,
        "evaluated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "work_profile": work_profile,
        "context": {
            "pct": pct,
            "tokens": context_tokens,
            "ceiling": context_ceiling,
            "headroom_tokens": headroom_tokens,
            "growth_tokens": growth_tokens,
            "projected_pct": projected_pct,
            "auto_compact_wall_pct": auto_compact_wall_pct,
            "compaction_risk": compaction_risk,
        },
        "state": {
            "fresh_successor": bool(fresh_successor),
            "active_transactions": bool(active_transactions),
            "open_items_count": int(open_items_count),
            "active_claims_count": int(active_claims_count),
            "standing_role": standing,
            "is_top_level": bool(is_top_level),
            "current_provider": current_provider,
            "current_model": current_model,
            "current_thinking": current_thinking,
            "current_cost_tier": current_tier,
        },
        "cost_comparison": cost_comparison,
        "safety_invariants": safety_invariants,
        "recommended_route": None,
        "route_evaluation": None,
    }

    def _eval_route() -> dict[str, Any]:
        if route_evaluator is not None:
            return route_evaluator(
                work_profile,
                cwd=cwd,
                lead_id=lead_id,
                current_provider=current_provider,
                current_model=current_model,
                current_thinking=current_thinking,
                role=role,
                excluded_pools=excluded_pools,
            )
        return evaluate_handoff_route(
            work_profile,
            cwd=cwd,
            lead_id=lead_id,
            current_provider=current_provider,
            current_model=current_model,
            current_thinking=current_thinking,
            role=role,
            excluded_pools=excluded_pools,
            runner=runner,
            env=env,
            route_planner=route_planner,
            mode_verifier=mode_verifier,
            quota_snapshot=quota_snapshot,
        )

    # 1. Sub-agents / non-top-level slices never perform whole-session handoff or finish.
    if not is_top_level:
        return {
            **base,
            "decision": "keep_working",
            "reason_code": "non-top-level-session",
            "reason": "sub-agent or dispatched slice stays document-only; never auto-handoffs or archives parent",
        }

    # 2. Eligible finish when work is genuinely done, claims/items clear, and no standing role.
    if (
        work_profile == "done"
        and open_items_count == 0
        and active_claims_count == 0
        and not active_transactions
        and standing is None
    ):
        return {
            **base,
            "decision": "finish_archive",
            "reason_code": "work-complete-clean-finish",
            "reason": "all work complete, zero open items/claims, no standing role; request clean idle archive via bin/ade-request-archive",
        }

    # 3. Fresh successor guard: never immediately bounce a newly-accepted successor with low context.
    if fresh_successor and (pct is None or pct < DEFAULT_FRESH_SUCCESSOR_MAX_PCT):
        return {
            **base,
            "decision": "keep_working",
            "reason_code": "fresh-successor-healthy-context",
            "reason": "fresh successor with healthy context; continue directly without redundant transfer",
        }

    # 4. Active transaction protection: never transfer mid-transaction; compact only if at wall.
    if active_transactions:
        if pct is not None and pct >= auto_compact_wall_pct:
            return {
                **base,
                "decision": "compact",
                "reason_code": "active-transactions-at-compaction-wall",
                "reason": (
                    f"context at {pct:.1f}% (>= {auto_compact_wall_pct:.0f}% wall) with active in-flight transactions; "
                    "compact safely instead of transferring mid-transaction"
                ),
            }
        return {
            **base,
            "decision": "keep_working",
            "reason_code": "active-transactions-in-flight",
            "reason": "active transactions/unquiesced writes in flight; finish current transaction before transferring",
        }

    # 5. Evaluate whether a pre-compaction or cost-downsizing transfer is warranted.
    #    Notice: ~81% is NOT an unconditional cliff — complex_code with deep working knowledge
    #    stays in-session until either the milestone closes or context reaches the compaction wall.
    want_transfer = False
    transfer_trigger = ""

    if compaction_risk == "high":
        if transfer_cost < compaction_cost_tokens:
            want_transfer = True
            transfer_trigger = (
                f"pre-compaction transfer favored (context={pct:.1f}%, risk=high, "
                f"transfer_cost={transfer_cost} < compaction_cost={compaction_cost_tokens})"
            )
        elif pct is not None and pct >= auto_compact_wall_pct:
            want_transfer = True
            transfer_trigger = (
                f"context at compaction wall ({pct:.1f}% >= {auto_compact_wall_pct:.0f}%) with quiesced state; "
                "clean transfer beats unplanned auto-compaction"
            )
        else:
            return {
                **base,
                "decision": "keep_working",
                "reason_code": "preserve-complex-working-knowledge",
                "reason": (
                    f"context at {pct:.1f}% for {work_profile} (working-knowledge transfer cost {transfer_cost} "
                    f">= compaction cost {compaction_cost_tokens} and below {auto_compact_wall_pct:.0f}% wall); "
                    "keep working to finish the current milestone before handing off"
                ),
            }
    elif (
        compaction_risk == "moderate"
        and expensive_lead
        and work_profile in ("external_waits", "coordination")
    ):
        want_transfer = True
        transfer_trigger = (
            f"costly {current_tier} lead ({current_provider}/{current_model}) on {work_profile} "
            f"at {pct:.1f}% context; evaluate step-down to cheaper qualified lead"
        )

    if not want_transfer:
        return {
            **base,
            "decision": "keep_working",
            "reason_code": "healthy-context-keep-working",
            "reason": (
                f"context healthy ({'unknown' if pct is None else f'{pct:.1f}%'}, risk={compaction_risk}) "
                f"for {work_profile}; keep working"
            ),
        }

    # 6. Evaluate concrete successor route BEFORE committing to `handoff` (fail closed if unavailable).
    route_eval = _eval_route()
    base["route_evaluation"] = route_eval
    selected = route_eval.get("selected") if route_eval.get("eligible") else None
    base["recommended_route"] = selected

    if not selected:
        if pct is not None and pct >= auto_compact_wall_pct:
            return {
                **base,
                "decision": "compact",
                "reason_code": f"fallback-compact-{route_eval.get('reason', 'no-eligible-route')}",
                "reason": (
                    f"context at {pct:.1f}% wall and no eligible successor route available "
                    f"({route_eval.get('reason')}); compact locally and keep working"
                ),
            }
        return {
            **base,
            "decision": "keep_working",
            "reason_code": str(route_eval.get("reason") or "no-eligible-successor-route"),
            "reason": (
                f"transfer deferred ({route_eval.get('reason')}): no eligible successor with fresh quota "
                "above its effective router floor; keep working rather than spawning an unqualified lead"
            ),
        }

    # For moderate-risk cost step-down only transfer if the chosen route is actually cheaper.
    if compaction_risk == "moderate" and not route_eval.get("stepped_down_cost"):
        return {
            **base,
            "decision": "keep_working",
            "reason_code": "no-cheaper-qualified-successor",
            "reason": (
                f"moderate context ({pct:.1f}%) and best available successor ({selected['provider']}/{selected['model']}, "
                f"tier={selected['cost_tier']}) is not cheaper than current {current_tier} lead; keep working"
            ),
        }

    return {
        **base,
        "decision": "handoff",
        "reason_code": "auto-handoff-precompaction-or-cost",
        "reason": f"{transfer_trigger}; {route_eval['reason']}",
        "recommended_handoff_args": [
            "--work-profile",
            work_profile,
            "--quiesced",
        ],
    }


def record_lifecycle_decision(state_dir: Path, decision: Mapping[str, Any]) -> Path:
    """Append one observable lifecycle decision JSONL line atomically under `flock` (mode `0600`)."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = state_dir / "lifecycle-decisions.jsonl"
    lock_path = state_dir / "lifecycle-decisions.lock"
    line = json.dumps(dict(decision), sort_keys=True, separators=(",", ":")) + "\n"
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            existing = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
            fd, tmp = tempfile.mkstemp(prefix=".lifecycle-decisions.", dir=str(state_dir))
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(existing)
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, log_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return log_path
