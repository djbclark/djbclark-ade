"""ade_temp_steer: reversible provider-gated temporary queue->steer workaround (2026-12-10).

Temporary operator workaround until Paseo Fork 13 (PRs #18/#19: Stop-held peer auto-drain
and native max_queue_wait cooperative soft-steer) is rolled out.

When explicitly enabled via `~/.local/state/djbclark-ade/temp-steer-workaround.json`
(managed by `bin/ade-temp-steer on|off|status`), allows `bin/ade-paseo-guard` to promote
local `paseo send --behavior queue` (or omitted `--behavior`) to `--behavior steer` ONLY
when the live recipient is verified safe for non-aborting native steering:
  - Provider base is in `STEERABLE_PROVIDERS` (`claude`, `codex`, `pi`) — NEVER
    `antigravity`, `hermes`, or unknown (Fork 12 falls back to `replaceAdmittedForegroundTurn`
    and aborts active turns, subagents, and background tasks).
  - `Archived` is `False` and `Status` is `"running"`.
  - `PendingPermissions` is explicitly `[]` (never steer while an operator card is open).
  - Not `ade.kind=external-review` and no unexpired/invalid `ade.nosteer_until` lease.
  - Not redirected by succession and not targeting a remote `--host` / `PASEO_HOST`.

Fails closed to `queue` on any error, missing field, or ambiguity. Zero overhead when off.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping

STEERABLE_PROVIDERS: frozenset[str] = frozenset({"claude", "codex", "pi"})
DEFAULT_STATE_REL = Path(".local/state/djbclark-ade/temp-steer-workaround.json")
ENV_STATE_FILE = "ADE_TEMP_STEER_STATE_FILE"
ENV_DISABLE = "ADE_NO_TEMP_STEER"
MAX_STATE_BYTES = 16 * 1024


def state_file_path(env: Mapping[str, str] | None = None) -> Path:
    src = os.environ if env is None else env
    explicit = (src.get(ENV_STATE_FILE) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = Path(src.get("HOME") or str(Path.home())).expanduser()
    return home / DEFAULT_STATE_REL


def is_enabled(env: Mapping[str, str] | None = None) -> tuple[bool, frozenset[str], Path]:
    """Return `(enabled, allowed_providers, state_path)`. Fails closed to disabled."""
    src = os.environ if env is None else env
    path = state_file_path(src)
    if (src.get(ENV_DISABLE) or "").strip() == "1":
        return False, frozenset(), path
    if path.parent.is_symlink() or path.is_symlink():
        return False, frozenset(), path
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return False, frozenset(), path
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or (st.st_mode & 0o022) != 0
            or st.st_size > MAX_STATE_BYTES
        ):
            return False, frozenset(), path
        raw = os.read(fd, MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            return False, frozenset(), path
    except OSError:
        return False, frozenset(), path
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False, frozenset(), path
    if not isinstance(doc, dict) or doc.get("enabled") is not True:
        return False, frozenset(), path
    raw_provs = doc.get("providers")
    if raw_provs is None:
        allowed = STEERABLE_PROVIDERS
    elif isinstance(raw_provs, list) and all(isinstance(p, str) for p in raw_provs):
        allowed = frozenset(p.strip().lower() for p in raw_provs) & STEERABLE_PROVIDERS
    else:
        return False, frozenset(), path
    return bool(allowed), allowed, path


def write_state(
    enabled: bool,
    *,
    reason: str = "",
    providers: Iterable[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Enable or disable the temporary workaround atomically. Never widens `STEERABLE_PROVIDERS`."""
    path = state_file_path(env)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError(f"refused symlink temp-steer state path: {path}")
    if not enabled:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return path
    chosen = (
        sorted(STEERABLE_PROVIDERS)
        if providers is None
        else sorted({str(p).strip().lower() for p in providers} & STEERABLE_PROVIDERS)
    )
    if not chosen:
        raise ValueError(f"providers must intersect {sorted(STEERABLE_PROVIDERS)}")
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    payload = json.dumps(
        {
            "enabled": True,
            "providers": chosen,
            "reason": reason or "operator temporary workaround 2026-12-10 until Paseo Fork 13 PRs #18/#19",
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        indent=2,
        sort_keys=True,
    ).encode("utf-8") + b"\n"
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-steer-", suffix=".json", dir=str(path.parent))
        with os.fdopen(fd, "wb") as f:
            os.chmod(f.fileno(), 0o600)
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path


def _parse_iso_utc(value: str) -> float | None:
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


def _extract_labels(rec: Mapping[str, Any]) -> dict[str, str] | None:
    raw = rec.get("Labels") if "Labels" in rec else rec.get("labels")
    if not isinstance(raw, dict):
        return None
    return {str(k): str(v) for k, v in raw.items()}


def should_promote_to_steer(
    target: str,
    *,
    inspect_fn: Callable[[str], dict[str, Any] | None],
    labels_fn: Callable[[str], dict[str, str] | None] | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Fail-closed eligibility check for temporary `queue` -> `steer` promotion."""
    enabled, allowed_providers, _ = is_enabled(env=env)
    if not enabled:
        return False, "disabled"
    try:
        rec = inspect_fn(target)
    except Exception:  # noqa: BLE001
        return False, "inspect_error"
    if not isinstance(rec, dict):
        return False, "inspect_missing"

    archived = rec.get("Archived") if "Archived" in rec else rec.get("archived")
    if archived is not False:
        return False, "archived_or_unknown"

    status = str(rec.get("Status") or rec.get("status") or "").strip().lower()
    if status != "running":
        return False, f"status:{status or 'unknown'}"

    prov_raw = str(rec.get("Provider") or rec.get("provider") or "").strip().lower()
    base_prov = prov_raw.split("/", 1)[0] if prov_raw else ""
    if base_prov not in allowed_providers:
        return False, f"provider_not_steerable:{base_prov or 'unknown'}"

    pending = rec.get("PendingPermissions") if "PendingPermissions" in rec else rec.get("pendingPermissions")
    if not isinstance(pending, list) or len(pending) != 0:
        return False, "pending_permissions"

    ts = float(time.time() if now is None else now)
    labels = _extract_labels(rec)
    if labels is None and labels_fn is not None:
        target_id = str(rec.get("Id") or rec.get("id") or target).strip()
        try:
            labels = labels_fn(target_id)
        except Exception:  # noqa: BLE001
            return False, "label_check_error"
        if labels is None:
            return False, "label_check_unavailable"
    if labels is not None:
        if labels.get("ade.kind", "").strip().lower() == "external-review":
            return False, "external_review"
        nosteer = labels.get("ade.nosteer_until", "").strip()
        if nosteer:
            until = _parse_iso_utc(nosteer)
            if until is None or until > ts:
                return False, "nosteer_until"

    return True, f"temp_steer:{base_prov}"


def default_inspect_and_labels(
    *,
    paseo_bin: str,
    env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[Callable[[str], dict[str, Any] | None], Callable[[str], dict[str, str] | None]]:
    proc_env = dict(os.environ if env is None else env)
    proc_env.pop("ADE_REAL_PASEO", None)

    def _inspect(target: str) -> dict[str, Any] | None:
        p = subprocess.run(
            [paseo_bin, "agent", "inspect", target, "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=proc_env,
            timeout=timeout,
            check=False,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return None
        doc = json.loads(p.stdout)
        return doc if isinstance(doc, dict) else None

    def _labels(target_id: str) -> dict[str, str] | None:
        p = subprocess.run(
            [paseo_bin, "ls", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=proc_env,
            timeout=timeout,
            check=False,
        )
        if p.returncode != 0 or not p.stdout.strip():
            return None
        doc = json.loads(p.stdout)
        items = doc if isinstance(doc, list) else (doc.get("agents") if isinstance(doc, dict) else None)
        if not isinstance(items, list):
            return None
        for a in items:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or a.get("Id") or "").strip()
            if aid == target_id:
                raw = a.get("labels") if "labels" in a else a.get("Labels")
                if raw is None:
                    return {}
                if isinstance(raw, dict):
                    return {str(k): str(v) for k, v in raw.items()}
                return None
        return None

    return _inspect, _labels


def rewrite_send_behavior_to_steer(args: list[str]) -> tuple[list[str], bool]:
    """Option-value-aware rewrite of `paseo [agent] send` `--behavior queue` (or omitted) -> `--behavior steer`.

    Never mutates prompt text, operands of other value flags, or anything after `--`.
    Leaves explicit `--behavior steer` or `--behavior interrupt` untouched (returns `changed=False`).
    """
    import archived_send_gate as gate  # noqa: PLC0415

    value_opts = set(gate.VALUE_FLAGS) | {"--behavior", "--format", "--home"}
    out: list[str] = []
    i = 0
    send_idx: int | None = None
    saw_behavior = False
    changed = False

    while i < len(args):
        tok = args[i]
        if tok == "--":
            out.extend(args[i:])
            break
        if tok == "--behavior":
            saw_behavior = True
            if i + 1 < len(args):
                val = args[i + 1]
                if val.strip().lower() == "queue":
                    out.extend(["--behavior", "steer"])
                    changed = True
                else:
                    out.extend([tok, val])
                i += 2
            else:
                out.append(tok)
                i += 1
            continue
        if tok.startswith("--behavior="):
            saw_behavior = True
            val = tok.split("=", 1)[1]
            if val.strip().lower() == "queue":
                out.append("--behavior=steer")
                changed = True
            else:
                out.append(tok)
            i += 1
            continue
        if tok in value_opts or gate._takes_value(tok):
            out.append(tok)
            if i + 1 < len(args):
                out.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if send_idx is None and tok == "send":
            send_idx = len(out)
        out.append(tok)
        i += 1

    if not saw_behavior and send_idx is not None:
        out = [*out[: send_idx + 1], "--behavior", "steer", *out[send_idx + 1 :]]
        changed = True
    return out, changed
