#!/usr/bin/env python3
"""Maintain the durable handoff log for a session, spanning every workspace
it touches (e.g. a worktree task and the matching ~/tendcf-ops or ~/ops deploy checkout at
once).

The canonical log lives at ``<state-root>/chains/<chain-key>/SESSION_LOG.md``
and carries a `workspaces` list, one entry per touched (repo, task) location
with its own git anchor for staleness checking. Every touched location also
gets a small pointer file at the conventional
``<state-root>/<repo>/<task>/SESSION_LOG.md`` path that just redirects to the
canonical file — that's what preserves the existing "ls the repo directory,
read whatever's there" discovery behavior. A workspace marked ``"side": true``
(a repo another chain owns, touched in passing) is recorded with its git anchor
but gets no pointer, keeps its sidecars, and does not make the log stale; a
chain made only of side workspaces is found through ``chains/``.

The program deliberately has no hook-style error suppression: a failed git
command, malformed input, or unwritable state directory is an invocation
error and must be visible to its caller.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml


LOG_NAME = "SESSION_LOG.md"
DEFAULT_MAX_AGE_DAYS = 7.0
MAX_FUTURE_SKEW_SECONDS = 3600.0  # Reject timestamps >1h in the future so bad clocks/typos cannot shadow live logs
REPO_MIRROR_REL = Path("agents") / "state" / "handoffs"
# Explicit (host, owner) allowlist (never a cross-product: frdminc is GitHub-only, Opus R2 F2).
DEFAULT_TRUSTED_MIRROR_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("github.com", "djbclark"),
    ("github.com", "frdminc"),
    ("forgejo.mit.edu", "djbclark"),
})
_SCP_REMOTE_RE = re.compile(r"^(?:[^/@\s:]+@)?([^:/\s]+):([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.I)
HISTORY_HEADING = "## Recent History"
CURRENT_HEADING = "## Current State"
POINTER_NOTE = (
    "This is a pointer file — the durable log lives at the path in "
    "`redirect` above. See site-private docs/session-handoff-compaction-spec.md §3.\n"
)


@dataclass
class HistoryEntry:
    timestamp: str
    writer: str
    lines: list[str]


def now_stamp() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value))
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug or "root"


def run_git(repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo_dir, check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout.strip()


def repository_state(repo_dir: Path) -> tuple[str, str, bool]:
    head = run_git(repo_dir, "rev-parse", "HEAD")
    try:
        branch = run_git(repo_dir, "symbolic-ref", "--short", "HEAD")
    except subprocess.CalledProcessError:
        branch = "HEAD"
    dirty = bool(run_git(repo_dir, "status", "--porcelain"))
    return branch, head, dirty


def split_document(text: str) -> tuple[dict[str, Any], str]:
    """Return YAML frontmatter and the markdown following it."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    raw = text[4:end]
    parsed = yaml.safe_load(raw) or {}
    if not isinstance(parsed, dict):
        raise ValueError("frontmatter must be a mapping")
    return parsed, text[end + 5 :]


def parse_history(body: str) -> list[HistoryEntry]:
    if HISTORY_HEADING not in body:
        return []
    history = body.split(HISTORY_HEADING, 1)[1]
    entries: list[HistoryEntry] = []
    current: HistoryEntry | None = None
    for line in history.splitlines():
        if line.startswith("### ") and " — " in line:
            stamp, writer = line[4:].split(" — ", 1)
            current = HistoryEntry(stamp.strip(), writer.strip(), [])
            entries.append(current)
        elif current is not None:
            current.lines.append(line)
    # Trailing blank lines are formatting, not entry content.
    for entry in entries:
        while entry.lines and not entry.lines[-1].strip():
            entry.lines.pop()
    return entries


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None


def _aware_utc(stamp: datetime | None, fallback_tz: Any) -> datetime | None:
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=fallback_tz)
    return stamp.astimezone(timezone.utc)


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _age_bucket(age_days: float | None) -> str:
    if age_days is None:
        return "unstamped"
    if age_days <= 1.0:
        return "<=1d"
    if age_days <= 7.0:
        return "2-7d"
    if age_days <= 30.0:
        return "8-30d"
    if age_days <= 90.0:
        return "31-90d"
    return ">90d"


def _extract_active_work(body: str) -> str:
    for line in body.splitlines():
        s = line.strip()
        if s.lower().startswith("- active work:"):
            return s.split(":", 1)[1].strip()
    return ""


def _safe_repo_name(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    clean = name.strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", ".."):
        return None
    return clean


def _parse_trusted_remote(remote_url: str) -> tuple[str, str] | None:
    """Host-anchored `(host, owner)` parser for HTTPS/SSH and SCP-style remotes (no plaintext http/git, #1183)."""
    raw = str(remote_url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    if "://" in raw:
        try:
            parts = urlsplit(raw)
            _ = parts.port
        except ValueError:
            return None
        if parts.scheme.lower() not in ("https", "ssh"):
            return None
        host = (parts.hostname or "").lower()
        segs = [s for s in parts.path.strip("/").split("/") if s]
        if not host or len(segs) != 2:
            return None
        owner = segs[0].lower()
    else:
        m = _SCP_REMOTE_RE.fullmatch(raw)
        if not m:
            return None
        host, owner = m.group(1).lower(), m.group(2).lower()
    if not host or not owner or ".." in owner:
        return None
    return host, owner


def _trusted_mirror_pairs(extra: list[str] | None = None) -> frozenset[tuple[str, str]]:
    """Build explicit `(host, owner)` allowlist. Bare `owner` entries bind to `github.com`; `host/owner` binds explicitly."""
    pairs = set(DEFAULT_TRUSTED_MIRROR_PAIRS)
    items: list[str] = []
    env_raw = os.environ.get("ADE_TRUSTED_MIRROR_OWNERS", "")
    items.extend(env_raw.split(","))
    items.extend(extra or [])
    for raw in items:
        s = raw.strip().lower()
        if not s:
            continue
        if "/" in s:
            host, owner = s.split("/", 1)
            if host and owner and "/" not in owner:
                pairs.add((host, owner))
        else:
            pairs.add(("github.com", s))
    return frozenset(pairs)


def _remote_spec_is_trusted(root: Path, remote_spec: str, trusted_pairs: frozenset[tuple[str, str]]) -> bool:
    """Check a branch remote value (named remote first, else direct URL as written by `gh pr checkout`) against `trusted_pairs`."""
    spec = remote_spec.strip()
    if not spec or spec == ".":
        return False
    # Resolve named remote section first so a local remote named like a trusted URL cannot mask an evil url (Opus R3 III 1a).
    has_named = subprocess.run(
        ["git", "-C", str(root), "config", "--get", f"remote.{spec}.url"],
        capture_output=True, text=True, check=False,
    )
    if has_named.returncode == 0:
        try:
            resolved_url = run_git(root, "remote", "get-url", "--", spec)
        except subprocess.CalledProcessError:
            return False
        parsed = _parse_trusted_remote(resolved_url)
        return parsed is not None and parsed in trusted_pairs
    parsed = _parse_trusted_remote(spec)
    if parsed is not None:
        return parsed in trusted_pairs
    try:
        resolved_url = run_git(root, "remote", "get-url", "--", spec)
    except subprocess.CalledProcessError:
        return False
    parsed = _parse_trusted_remote(resolved_url)
    return parsed is not None and parsed in trusted_pairs


def _origin_fetch_refspecs_heads_only(root: Path) -> tuple[bool, str]:
    """Require at least one `remote.origin.fetch` refspec and require every non-negative source to stay under `refs/heads/`."""
    res = subprocess.run(
        ["git", "-C", str(root), "config", "--get-all", "remote.origin.fetch"],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        return False, "origin has no verifiable remote.origin.fetch refspec"
    specs = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if not specs:
        return False, "origin has empty remote.origin.fetch refspecs"
    for spec in specs:
        if spec.startswith("^"):
            continue
        lhs = spec.split(":", 1)[0].lstrip("+")
        if not lhs.startswith("refs/heads/"):
            return False, f"remote.origin.fetch includes non-branch refspec {spec!r}"
    return True, "ok"


def _verify_mirror_trust(
    root: Path,
    mirror: Path,
    *,
    trusted_pairs: frozenset[tuple[str, str]],
) -> tuple[bool, str]:
    """Authenticate an in-repo mirror before preferring it over state_root (Codex Security P2 / Opus R2 F1-F3).

    Requires:
    - `mirror` is a regular file (not a symlink) whose realpath stays under `<root>/agents/state/handoffs/`.
    - `root` is a git checkout whose `origin` remote is host-anchored to an allowed `(host, owner)` pair (https/ssh/scp).
    - HEAD is on a named branch (not detached), `branch.<b>.merge` does not start with `refs/pull/`,
      and `branch.<b>.remote` / `branch.<b>.pushRemote` / `remote.pushDefault` (when set) all resolve to trusted `(host, owner)` pairs.
    - The branch tracks an upstream ref under `refs/remotes/origin/` (`@{upstream}`), `mirror` is git-tracked and clean,
      and `HEAD:<rel>` equals `@{upstream}:<rel>` (proving the exact mirror blob exists on the trusted `origin` remote).
    """
    if mirror.is_symlink():
        return False, "mirror file is a symlink"
    try:
        mirror_base = os.path.realpath(root / REPO_MIRROR_REL)
        mirror_real = os.path.realpath(mirror)
        if os.path.commonpath([mirror_base, mirror_real]) != mirror_base:
            return False, "mirror realpath escapes agents/state/handoffs"
        top = run_git(root, "rev-parse", "--show-toplevel")
        if os.path.realpath(top) != os.path.realpath(root):
            return False, "candidate root is not a git repository toplevel"
        origin_url = run_git(root, "remote", "get-url", "--", "origin")
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False, "candidate root is not a git repo with an origin remote"

    parsed = _parse_trusted_remote(origin_url)
    if parsed is None:
        return False, "unrecognized or plaintext origin remote URL"
    if parsed not in trusted_pairs:
        return False, f"untrusted origin remote {parsed[0]}/{parsed[1]}"

    try:
        branch = run_git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    except subprocess.CalledProcessError:
        return False, "detached HEAD checkout is not a trusted mirror source"
    if not branch:
        return False, "empty branch name"

    mrg = subprocess.run(
        ["git", "-C", str(root), "config", "--get", f"branch.{branch}.merge"],
        capture_output=True, text=True, check=False,
    )
    if mrg.returncode not in (0, 1):
        return False, "unreadable branch merge config"
    merge_ref = mrg.stdout.strip() if mrg.returncode == 0 else ""
    if merge_ref.startswith("refs/pull/"):
        return False, f"branch {branch!r} tracks a pull-request ref"

    # Opus R2 F1: reject fork-PR checkouts where gh sets branch.<b>.remote / pushRemote to the fork URL.
    for cfg_key in (f"branch.{branch}.remote", f"branch.{branch}.pushRemote", "remote.pushDefault"):
        rc_cfg = subprocess.run(
            ["git", "-C", str(root), "config", "--get", cfg_key],
            capture_output=True, text=True, check=False,
        )
        if rc_cfg.returncode not in (0, 1):
            return False, f"unreadable git config {cfg_key}"
        if rc_cfg.returncode == 0 and rc_cfg.stdout.strip():
            val = rc_cfg.stdout.strip()
            if not _remote_spec_is_trusted(root, val, trusted_pairs):
                return False, f"{cfg_key} points to untrusted remote"

    # Require a verified upstream under refs/remotes/origin/ (closes no-upstream pull/N/head fetch checkouts).
    up = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--symbolic-full-name", "--verify", "@{upstream}"],
        capture_output=True, text=True, check=False,
    )
    if up.returncode != 0 or not up.stdout.strip().startswith("refs/remotes/origin/"):
        return False, f"branch {branch!r} has no verified refs/remotes/origin/ upstream"

    # Opus R3 N1: positive refs/heads/ allowlist on both branch.<b>.merge and every remote.origin.fetch refspec.
    if not merge_ref.startswith("refs/heads/"):
        return False, f"branch {branch!r} merge ref is not under refs/heads/"
    fetch_ok, fetch_why = _origin_fetch_refspecs_heads_only(root)
    if not fetch_ok:
        return False, fetch_why

    rel = mirror.relative_to(root).as_posix()
    tracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--error-unmatch", "--", rel],
        capture_output=True, text=True, check=False,
    )
    if tracked.returncode != 0:
        return False, "mirror file is untracked in git"
    dirty = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "--", rel],
        capture_output=True, text=True, check=False,
    )
    if dirty.returncode != 0 or dirty.stdout.strip():
        return False, "mirror file has uncommitted working-tree modifications"

    # Verify the working-tree file hash, HEAD:<rel>, and @{upstream}:<rel> are all identical blobs (closes skip-worktree too).
    disk_blob = subprocess.run(
        ["git", "-C", str(root), "hash-object", "--", str(mirror)],
        capture_output=True, text=True, check=False,
    )
    head_blob = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"HEAD:{rel}"],
        capture_output=True, text=True, check=False,
    )
    up_blob = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"@{{upstream}}:{rel}"],
        capture_output=True, text=True, check=False,
    )
    if (
        disk_blob.returncode != 0
        or head_blob.returncode != 0
        or up_blob.returncode != 0
        or not head_blob.stdout.strip()
        or disk_blob.stdout.strip() != head_blob.stdout.strip()
        or head_blob.stdout.strip() != up_blob.stdout.strip()
    ):
        return False, "mirror blob does not match trusted origin upstream ref"
    return True, "ok"


def _is_future_stamp(stamp: datetime | None, now_utc: datetime) -> bool:
    if stamp is None:
        return False
    return (stamp - now_utc).total_seconds() > MAX_FUTURE_SKEW_SECONDS


def _infer_chain_key(canonical_path: Path | None, frontmatter: dict[str, Any], dir_: Path) -> str | None:
    def _valid(raw: str) -> str | None:
        slug = safe_slug(raw)
        if not slug or slug in (".", "..") or "/" in slug or "\\" in slug:
            return None
        return slug

    chain = frontmatter.get("chain")
    if isinstance(chain, list) and chain and isinstance(chain[0], str) and chain[0].strip():
        return _valid(chain[0].strip())
    if isinstance(chain, str) and chain.strip():
        return _valid(chain.strip())
    for candidate in (canonical_path.parent if canonical_path else None, dir_):
        if candidate is not None and candidate.parent.name == "chains" and candidate.name:
            return _valid(candidate.name)
    return None


def _find_repo_mirror(
    chain_key: str | None,
    frontmatter: dict[str, Any],
    *,
    repo_dir: Path | None = None,
    src_root: Path | None = None,
    fallback_tz: Any = None,
    now_utc: datetime | None = None,
    trusted_pairs: frozenset[tuple[str, str]] = DEFAULT_TRUSTED_MIRROR_PAIRS,
    rejected_notes: list[str] | None = None,
) -> Path | None:
    """Locate the freshest authenticated in-repo mirror at `<repo>/agents/state/handoffs/<chain-key>/SESSION_LOG.md` (#1183)."""
    if not chain_key:
        return None
    candidate_roots: list[Path] = []
    if repo_dir is not None:
        candidate_roots.append(repo_dir.expanduser())
    workspaces = frontmatter.get("workspaces")
    if isinstance(workspaces, list):
        for ws in workspaces:
            if not isinstance(ws, dict) or ws.get("side") is True:
                continue  # Opus F7: only consult owned workspaces for mirror resolution
            ws_dir = ws.get("dir")
            if isinstance(ws_dir, str) and ws_dir.strip():
                candidate_roots.append(Path(ws_dir).expanduser())
            repo_name = _safe_repo_name(ws.get("repo"))
            if repo_name and src_root is not None:
                candidate_roots.append(src_root.expanduser() / repo_name)
    seen_real: set[str] = set()
    best_path: Path | None = None
    best_stamp: datetime | None = None
    tz = fallback_tz or datetime.now().astimezone().tzinfo
    now_ref = now_utc or _aware_utc(datetime.now().astimezone(), tz)
    assert now_ref is not None
    for root in candidate_roots:
        try:
            if not root.is_dir():
                continue
            key_real = os.path.realpath(root)
        except OSError:
            continue
        if key_real in seen_real:
            continue
        seen_real.add(key_real)
        mirror = root / REPO_MIRROR_REL / chain_key / LOG_NAME
        if not mirror.exists():
            continue
        trusted, why = _verify_mirror_trust(root, mirror, trusted_pairs=trusted_pairs)
        if not trusted:
            if rejected_notes is not None:
                rejected_notes.append(f"ignored unverified repo mirror {mirror}: {why}")
            continue
        try:
            m_fm, _ = split_document(mirror.read_text())
        except (OSError, ValueError, yaml.YAMLError):
            continue
        m_stamp = _aware_utc(parse_timestamp(m_fm.get("updated_at")), tz)
        if _is_future_stamp(m_stamp, now_ref):
            if rejected_notes is not None:
                rejected_notes.append(
                    f"ignored repo mirror {mirror}: updated_at is more than 1h in the future"
                )
            continue
        if best_path is None or (m_stamp is not None and (best_stamp is None or m_stamp > best_stamp)):
            best_path = mirror
            best_stamp = m_stamp
    return best_path


def retain(entries: list[HistoryEntry]) -> list[HistoryEntry]:
    cutoff = datetime.now().astimezone() - timedelta(days=30)
    kept: list[HistoryEntry] = []
    for entry in entries:
        stamp = parse_timestamp(entry.timestamp)
        # An unparseable legacy timestamp is retained; silently deleting it is
        # worse than allowing a human to repair it.
        if stamp is not None:
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=cutoff.tzinfo)
            if stamp < cutoff:
                continue
        kept.append(entry)
        if len(kept) == 10:
            break
    return kept


def list_sidecars(state_dir: Path) -> list[Path]:
    return sorted(state_dir.glob("precompact-*.md"), key=lambda p: p.name)


def sidecar_entries(state_dir: Path) -> tuple[list[HistoryEntry], list[Path]]:
    """Make one history record per compaction, and list all files to remove."""
    files = list_sidecars(state_dir)
    by_name = {p.name: p for p in files}
    consumed: set[str] = set()
    entries: list[HistoryEntry] = []
    to_delete: list[Path] = []
    for path in files:
        if path.name in consumed:
            continue
        enriched_suffix = "-enriched.md"
        if path.name.endswith(enriched_suffix):
            base_name = path.name[: -len(enriched_suffix)] + ".md"
            if base_name in by_name:
                # The ordinary sidecar produces the record and points at this.
                continue
        companion = by_name.get(path.stem + "-enriched.md")
        frontmatter, body = split_document(path.read_text())
        timestamp = str(frontmatter.get("updated_at") or now_stamp())
        trigger = str(frontmatter.get("trigger") or "unknown")
        lines = [f"- unplanned compaction ({trigger})."]
        summary = " ".join(line.strip() for line in body.splitlines() if line.strip())
        if summary:
            lines.append(f"- Sidecar summary: {summary}")
        if companion is not None:
            lines.append(f"- Enriched sidecar summary: {companion.read_text().strip()}")
            consumed.add(companion.name)
            to_delete.append(companion)
        entries.append(HistoryEntry(timestamp, "compaction", lines))
        consumed.add(path.name)
        to_delete.append(path)
    return entries, to_delete


class _FrontmatterDumper(yaml.SafeDumper):
    """SafeDumper that keeps multiline strings as YAML `|` block scalars instead of wrapped quoted lines."""


def _represent_frontmatter_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    if "\n" in value:
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", value)


_FrontmatterDumper.add_representer(str, _represent_frontmatter_str)


def render_frontmatter(frontmatter: dict[str, Any]) -> str:
    # Keep long single-line scalars (e.g. verbatim `goal:`) on one line (`width=10_000`) and emit
    # multiline strings as YAML `|` block scalars so neither `ade-self-session` nor `ade-handoff-verify`
    # ever sees a wrapped plain/quoted multiline scalar.
    dumped = yaml.dump(frontmatter, Dumper=_FrontmatterDumper, sort_keys=False,
                       default_flow_style=False, allow_unicode=True, width=10_000)
    return "---\n" + dumped + "---\n"


def render(frontmatter: dict[str, Any], active_work: str, blockers: list[str],
           next_steps: list[str], entries: list[HistoryEntry]) -> str:
    values: list[str] = [render_frontmatter(frontmatter).rstrip("\n"), "",
                         CURRENT_HEADING, f"- Active work: {active_work}"]
    values.append("- Blockers: " + ("; ".join(blockers) if blockers else "None"))
    values.append("- Next steps:")
    values.extend(f"  - {step}" for step in next_steps)
    values.extend(["", HISTORY_HEADING])
    for entry in entries:
        values.append(f"### {entry.timestamp} — {entry.writer}")
        values.extend(entry.lines or ["- No details recorded."])
        values.append("")
    return "\n".join(values).rstrip() + "\n"


def render_pointer(frontmatter: dict[str, Any]) -> str:
    return render_frontmatter(frontmatter) + "\n" + POINTER_NOTE


def atomic_write(path: Path, content: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".session_log_", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def require_payload(raw: str) -> dict[str, Any]:
    data = json.loads(raw)
    required = ("session_id", "writer", "chain", "latest_handoff", "active_work",
                "blockers", "next_steps", "history_bullets", "workspaces")
    if not isinstance(data, dict) or any(key not in data for key in required):
        raise ValueError("payload is missing required fields")
    for key in ("session_id", "writer", "latest_handoff", "active_work"):
        if not isinstance(data[key], str):
            raise ValueError(f"payload {key} must be a string")
    for key in ("chain", "blockers", "next_steps", "history_bullets"):
        if not isinstance(data[key], list) or not all(isinstance(item, str) for item in data[key]):
            raise ValueError(f"payload {key} must be a list of strings")
    if len(data["history_bullets"]) > 3:
        raise ValueError("history_bullets may contain at most 3 items")
    if not data["chain"]:
        raise ValueError("chain must be non-empty — every session belongs to at least one chain")
    workspaces = data["workspaces"]
    if not isinstance(workspaces, list) or not workspaces:
        raise ValueError("workspaces must be a non-empty list of {repo, task, dir}")
    for ws in workspaces:
        if not isinstance(ws, dict) or not all(
            isinstance(ws.get(k), str) and ws.get(k) for k in ("repo", "task", "dir")
        ):
            raise ValueError("each workspace needs non-empty string repo, task, and dir")
        if not isinstance(ws.get("side", False), bool):
            raise ValueError("workspace side must be true or false")
    return data


def resolve_canonical(state_root: Path, dir_: Path) -> tuple[Path | None, dict[str, Any], str, bool]:
    """Follow a workspace's pointer file to the canonical log.

    Returns (canonical_path, frontmatter, body, existed). A pointer file
    with no `redirect` key is a pre-migration legacy log — treated as
    already canonical so old logs keep working until migrated.
    """
    pointer_path = dir_ / LOG_NAME
    if not pointer_path.exists():
        return None, {}, "", False
    frontmatter, body = split_document(pointer_path.read_text())
    redirect = frontmatter.get("redirect")
    if not redirect:
        return pointer_path, frontmatter, body, True
    canonical_path = state_root / redirect
    if not canonical_path.exists():
        return canonical_path, {}, "", False
    canonical_frontmatter, canonical_body = split_document(canonical_path.read_text())
    return canonical_path, canonical_frontmatter, canonical_body, True


def _resolve_freshest(
    state_root: Path,
    dir_: Path,
    *,
    repo_dir: Path | None = None,
    src_root: Path | None = None,
    use_repo_mirror: bool = True,
    trusted_pairs: frozenset[tuple[str, str]] = DEFAULT_TRUSTED_MIRROR_PAIRS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resolve the canonical Tier 1 log, preferring a fresher authenticated in-repo mirror when available (#1183)."""
    now_dt = now if now is not None else datetime.now().astimezone()
    now_utc = _aware_utc(now_dt, now_dt.tzinfo)
    assert now_utc is not None

    state_path: Path | None = None
    state_fm: dict[str, Any] = {}
    state_body = ""
    state_existed = False
    if dir_.is_dir():
        state_path, state_fm, state_body, state_existed = resolve_canonical(state_root, dir_)

    chain_key = _infer_chain_key(state_path, state_fm, dir_)
    raw_state_stamp = _aware_utc(parse_timestamp(state_fm.get("updated_at")), now_dt.tzinfo) if state_existed else None
    state_future = _is_future_stamp(raw_state_stamp, now_utc)
    state_stamp = None if state_future else raw_state_stamp

    warnings: list[str] = []
    if state_future:
        warnings.append(
            f"state-root copy {state_path} has future updated_at (>1h ahead of clock); treating timestamp as invalid"
        )

    mirror_path: Path | None = None
    mirror_fm: dict[str, Any] = {}
    mirror_body = ""
    mirror_stamp: datetime | None = None
    if use_repo_mirror:
        mirror_path = _find_repo_mirror(
            chain_key,
            state_fm,
            repo_dir=repo_dir,
            src_root=src_root,
            fallback_tz=now_dt.tzinfo,
            now_utc=now_utc,
            trusted_pairs=trusted_pairs,
            rejected_notes=warnings,
        )
        if mirror_path is not None:
            mirror_fm, mirror_body = split_document(mirror_path.read_text())
            raw_m_stamp = _aware_utc(parse_timestamp(mirror_fm.get("updated_at")), now_dt.tzinfo)
            mirror_stamp = None if _is_future_stamp(raw_m_stamp, now_utc) else raw_m_stamp

    use_mirror = False
    if mirror_path is not None:
        if not state_existed:
            use_mirror = True
            warnings.append(
                f"state-root copy missing; reading maintained repo mirror {mirror_path} (read-only for client seats)"
            )
        elif mirror_stamp is not None and (state_stamp is None or mirror_stamp > state_stamp):
            use_mirror = True
            if state_stamp is not None:
                behind_days = round((mirror_stamp - state_stamp).total_seconds() / 86400.0, 1)
                warnings.append(
                    f"state-root copy {state_path} is {behind_days}d behind maintained repo mirror {mirror_path}; "
                    "preferring repo mirror (read-only for client seats)"
                )
            else:
                warnings.append(
                    f"state-root copy {state_path} has no valid updated_at; preferring maintained repo mirror {mirror_path}"
                )

    if use_mirror:
        chosen_path = mirror_path
        chosen_fm = mirror_fm
        chosen_body = mirror_body
        chosen_stamp = mirror_stamp
        chosen_future = False
        source = "repo_mirror"
        existed = True
    elif state_existed:
        chosen_path = state_path
        chosen_fm = state_fm
        chosen_body = state_body
        chosen_stamp = state_stamp
        chosen_future = state_future
        source = "state_root"
        existed = True
    else:
        return {
            "exists": False,
            "chain_key": chain_key,
            "frontmatter": None,
            "body": "",
            "canonical_path": str(state_path) if state_path else None,
            "source": None,
            "state_root_path": str(state_path) if state_path else None,
            "mirror_path": None,
            "mirror_newer": False,
            "updated_at": None,
            "age_days": None,
            "age_days_exact": None,
            "age_stale": None,
            "workspaces": None,
            "stale": None,
            "warnings": warnings,
        }

    # Keep exact float age for classification & sorting; round only for display (CodeRabbit r4763179232).
    age_days_exact: float | None = None
    age_days: float | None = None
    if chosen_stamp is not None and not chosen_future:
        age_days_exact = max(0.0, (now_utc - chosen_stamp).total_seconds() / 86400.0)
        age_days = round(age_days_exact, 2)

    return {
        "exists": existed,
        "frontmatter": _json_safe(chosen_fm),
        "body": chosen_body,
        "canonical_path": str(chosen_path) if chosen_path else None,
        "source": source,
        "state_root_path": str(state_path) if state_existed and state_path else None,
        "mirror_path": str(mirror_path) if mirror_path else None,
        "mirror_newer": use_mirror,
        "updated_at": _json_safe(chosen_fm.get("updated_at")),
        "age_days": age_days,
        "age_days_exact": age_days_exact,
        "chain_key": chain_key,
        "warnings": warnings,
    }


def read_command(
    state_root: Path,
    dir_: Path,
    *,
    max_age_days: float = DEFAULT_MAX_AGE_DAYS,
    repo_dir: Path | None = None,
    src_root: Path | None = None,
    use_repo_mirror: bool = True,
    trusted_pairs: frozenset[tuple[str, str]] = DEFAULT_TRUSTED_MIRROR_PAIRS,
    strict_fresh: bool = False,
) -> int:
    resolved = _resolve_freshest(
        state_root,
        dir_,
        repo_dir=repo_dir,
        src_root=src_root,
        use_repo_mirror=use_repo_mirror,
        trusted_pairs=trusted_pairs,
    )
    if not resolved["exists"]:
        out_missing = {k: v for k, v in resolved.items() if k != "age_days_exact"}
        print(json.dumps(out_missing))
        return 0
    frontmatter = resolved["frontmatter"]
    workspaces = frontmatter.get("workspaces")
    staleness = None
    if isinstance(workspaces, list):
        staleness = []
        for ws in workspaces:
            try:
                actual_head = run_git(Path(ws["dir"]), "rev-parse", "HEAD")
                stale = actual_head != ws.get("head_sha")
            except Exception:  # noqa: BLE001 - a git probe that fails for any reason marks the workspace head stale, never aborts the log
                actual_head, stale = None, True
            staleness.append({"repo": ws.get("repo"), "task": ws.get("task"),
                              "actual_head": actual_head, "stale": stale,
                              "side": bool(ws.get("side"))})
    # Side workspaces belong to other chains, so their heads move without this
    # chain: report them, but only owned workspaces make the log stale.
    owned = [w for w in staleness or [] if not w["side"]]
    overall_stale = any(w["stale"] for w in owned) if staleness else None

    age_days_exact = resolved["age_days_exact"]
    age_days = resolved["age_days"]
    age_stale = age_days_exact is None or age_days_exact > max_age_days
    warnings = list(resolved["warnings"])
    if age_stale:
        if age_days_exact is None:
            warnings.append("Tier 1 log has no valid updated_at timestamp; treat as stale and verify against repo state")
        else:
            warnings.append(
                f"Tier 1 log is {age_days_exact:.1f}d old (exceeds {max_age_days:g}d freshness threshold); "
                "verify against repo state or maintained repo mirror before trusting"
            )

    out = {
        "exists": True,
        "chain_key": resolved["chain_key"],
        "frontmatter": frontmatter,
        "body": resolved["body"],
        "canonical_path": resolved["canonical_path"],
        "source": resolved["source"],
        "state_root_path": resolved["state_root_path"],
        "mirror_path": resolved["mirror_path"],
        "mirror_newer": resolved["mirror_newer"],
        "updated_at": resolved["updated_at"],
        "age_days": age_days,
        "age_stale": age_stale,
        "workspaces": staleness,
        "stale": overall_stale,
        "legacy_unmigrated": staleness is None,
        "warnings": warnings,
    }
    print(json.dumps(out))
    return 3 if (strict_fresh and age_stale) else 0


def discover_command(
    state_root: Path,
    *,
    max_age_days: float = DEFAULT_MAX_AGE_DAYS,
    include_stale: bool = False,
    repo_dir: Path | None = None,
    src_root: Path | None = None,
    use_repo_mirror: bool = True,
    trusted_pairs: frozenset[tuple[str, str]] = DEFAULT_TRUSTED_MIRROR_PAIRS,
) -> int:
    """List chains with freshness filtering and authenticated repo-mirror resolution (#1183)."""
    now_dt = datetime.now().astimezone()
    chain_dirs: dict[str, Path] = {}
    chains_root = state_root / "chains"
    if chains_root.is_dir():
        for entry in sorted(chains_root.iterdir(), key=lambda p: p.name):
            if entry.is_dir() and (entry / LOG_NAME).is_file():
                chain_dirs[entry.name] = entry
    if use_repo_mirror and repo_dir is not None:
        mirror_root = repo_dir.expanduser() / REPO_MIRROR_REL
        if mirror_root.is_dir():
            for entry in sorted(mirror_root.iterdir(), key=lambda p: p.name):
                if entry.is_dir() and (entry / LOG_NAME).is_file() and entry.name not in chain_dirs:
                    chain_dirs[entry.name] = chains_root / entry.name

    buckets = {"<=1d": 0, "2-7d": 0, "8-30d": 0, "31-90d": 0, ">90d": 0, "unstamped": 0}
    rows: list[tuple[float, dict[str, Any]]] = []
    fresh_count = 0
    stale_count = 0

    for chain_key, cdir in chain_dirs.items():
        try:
            resolved = _resolve_freshest(
                state_root,
                cdir,
                repo_dir=repo_dir,
                src_root=src_root,
                use_repo_mirror=use_repo_mirror,
                trusted_pairs=trusted_pairs,
                now=now_dt,
            )
        except (OSError, ValueError, yaml.YAMLError):
            buckets["unstamped"] += 1
            stale_count += 1
            continue
        if not resolved["exists"]:
            continue
        age_days_exact = resolved["age_days_exact"]
        age_days = resolved["age_days"]
        age_stale = age_days_exact is None or age_days_exact > max_age_days
        buckets[_age_bucket(age_days_exact)] += 1
        if age_stale:
            stale_count += 1
        else:
            fresh_count += 1
        if age_stale and not include_stale:
            continue
        fm = resolved["frontmatter"] or {}
        ws_list = fm.get("workspaces") if isinstance(fm.get("workspaces"), list) else []
        ws_summary = [
            {"repo": w.get("repo"), "task": w.get("task"), "side": bool(w.get("side"))}
            for w in ws_list if isinstance(w, dict)
        ]
        row = {
            "chain_key": chain_key,
            "canonical_path": resolved["canonical_path"],
            "source": resolved["source"],
            "mirror_newer": resolved["mirror_newer"],
            "updated_at": resolved["updated_at"],
            "age_days": age_days,
            "age_stale": age_stale,
            "active_work": _extract_active_work(resolved["body"]),
            "workspaces": ws_summary,
            "warnings": resolved["warnings"],
        }
        sort_key = age_days_exact if age_days_exact is not None else float("inf")
        rows.append((sort_key, row))

    rows.sort(key=lambda item: (item[0], item[1]["chain_key"]))
    payload = {
        "state_root": str(state_root),
        "max_age_days": max_age_days,
        "total": fresh_count + stale_count,
        "fresh_count": fresh_count,
        "stale_count": stale_count,
        "buckets": buckets,
        "chains": [r for _, r in rows],
    }
    print(json.dumps(payload))
    return 0


def write_command(state_root: Path, raw: str) -> None:
    payload = require_payload(raw)
    chain = payload["chain"]
    chain_key = safe_slug(chain[0])
    canonical_dir = state_root / "chains" / chain_key
    canonical_dir.mkdir(parents=True, exist_ok=True)
    canonical_path = canonical_dir / LOG_NAME

    workspace_records: list[dict[str, Any]] = []
    folded_entries: list[HistoryEntry] = []
    sidecar_deletions: list[Path] = []
    for ws in payload["workspaces"]:
        repo_dir = Path(ws["dir"]).expanduser()
        branch, head_sha, dirty = repository_state(repo_dir)
        record = {
            "repo": ws["repo"], "task": ws["task"], "dir": str(repo_dir),
            "branch": branch, "head_sha": head_sha, "dirty": dirty,
        }
        workspace_records.append(record)
        # A side workspace is a repo this chain touched but another chain owns:
        # its git state is recorded, but its pointer and sidecars stay with the owner.
        if ws.get("side"):
            record["side"] = True
            continue
        ws_state_dir = state_root / ws["repo"] / ws["task"]
        ws_state_dir.mkdir(parents=True, exist_ok=True)
        entries, deletions = sidecar_entries(ws_state_dir)
        folded_entries.extend(entries)
        sidecar_deletions.extend(deletions)

    _, old_body = split_document(canonical_path.read_text()) if canonical_path.exists() else ({}, "")
    frontmatter = {
        "schema_version": 2, "updated_at": now_stamp(),
        "session_id": payload["session_id"], "writer": payload["writer"],
        "chain": chain, "latest_handoff": payload["latest_handoff"],
        "workspaces": workspace_records,
    }
    # Keep the history heading independently timestamped.  Besides describing
    # the event more precisely, this avoids conflating a document update with
    # its entry when an operator edits a historical heading by hand.
    entry_stamp = (datetime.now().astimezone() + timedelta(seconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%S%z")
    new_entry = HistoryEntry(entry_stamp, payload["writer"],
                             [f"- {line}" for line in payload["history_bullets"]])
    folded_entries.sort(key=lambda e: e.timestamp)
    entries = retain([new_entry, *folded_entries, *parse_history(old_body)])
    atomic_write(canonical_path, render(frontmatter, payload["active_work"], payload["blockers"],
                                        payload["next_steps"], entries))
    for sidecar in sidecar_deletions:
        sidecar.unlink()

    for ws in workspace_records:
        if ws.get("side"):
            continue
        pointer_dir = state_root / ws["repo"] / ws["task"]
        pointer_dir.mkdir(parents=True, exist_ok=True)
        pointer_frontmatter = {
            "schema_version": 2, "updated_at": now_stamp(),
            "chain": chain, "redirect": f"chains/{chain_key}/{LOG_NAME}",
        }
        atomic_write(pointer_dir / LOG_NAME, render_pointer(pointer_frontmatter))


def fold_command(state_root: Path, dir_: Path) -> None:
    canonical_path, frontmatter, body, existed = resolve_canonical(state_root, dir_)
    if not existed or canonical_path is None:
        raise FileNotFoundError(f"cannot fold sidecars: no session log found via {dir_}")
    folded, deletions = sidecar_entries(dir_)
    frontmatter["updated_at"] = now_stamp()
    # Current State is retained verbatim in fold mode.
    current = body.split(HISTORY_HEADING, 1)[0]
    entries = retain([*folded, *parse_history(body)])
    history_lines = [HISTORY_HEADING]
    for entry in entries:
        history_lines.extend([f"### {entry.timestamp} — {entry.writer}", *entry.lines, ""])
    content = (render_frontmatter(frontmatter) + "\n" + current.lstrip("\n") + "\n"
              + "\n".join(history_lines).rstrip() + "\n")
    atomic_write(canonical_path, content)
    for sidecar in deletions:
        sidecar.unlink()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("read", "write", "fold", "discover"))
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--dir", type=Path,
                        help="workspace pointer directory (<state-root>/<repo>/<task>); "
                             "required for read/fold, unused for write/discover")
    parser.add_argument("--repo-dir", type=Path, default=None,
                        help="optional repo checkout to check for maintained in-repo mirror "
                             "(<repo>/agents/state/handoffs/<chain-key>/SESSION_LOG.md)")
    parser.add_argument("--src-root", type=Path, default=Path.home() / "src",
                        help="parent directory for resolving local repo mirrors by workspace repo name (default: ~/src)")
    parser.add_argument("--no-repo-mirror", action="store_true",
                        help="disable maintained in-repo mirror resolution and read state-root only")
    parser.add_argument("--trusted-mirror-owner", action="append", default=[],
                        help="additional trusted mirror entry as `host/owner` or bare GitHub `owner` "
                             "(repeatable; also via comma-separated ADE_TRUSTED_MIRROR_OWNERS)")
    parser.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS,
                        help=f"freshness threshold in days for read/discover (default: {DEFAULT_MAX_AGE_DAYS:g})")
    parser.add_argument("--strict-fresh", action="store_true",
                        help="with read, exit 3 when the resolved Tier 1 log exceeds --max-age-days or lacks updated_at")
    parser.add_argument("--include-stale", action="store_true",
                        help="with discover, include stale chains (> --max-age-days) in the output list")
    args = parser.parse_args()
    if not math.isfinite(args.max_age_days) or args.max_age_days < 0:
        raise ValueError("--max-age-days must be a finite number >= 0")
    trusted_pairs = _trusted_mirror_pairs(args.trusted_mirror_owner)
    state_root = args.state_root.expanduser()
    if args.command == "write":
        write_command(state_root, sys.stdin.read())
        return 0
    if args.command == "discover":
        return discover_command(
            state_root,
            max_age_days=args.max_age_days,
            include_stale=args.include_stale,
            repo_dir=args.repo_dir,
            src_root=args.src_root,
            use_repo_mirror=not args.no_repo_mirror,
            trusted_pairs=trusted_pairs,
        )
    if args.dir is None:
        raise ValueError(f"--dir is required for {args.command}")
    dir_ = args.dir.expanduser()
    if args.command == "read":
        if not dir_.is_dir() and (args.no_repo_mirror or args.repo_dir is None):
            raise NotADirectoryError(dir_)
        return read_command(
            state_root,
            dir_,
            max_age_days=args.max_age_days,
            repo_dir=args.repo_dir,
            src_root=args.src_root,
            use_repo_mirror=not args.no_repo_mirror,
            trusted_pairs=trusted_pairs,
            strict_fresh=args.strict_fresh,
        )
    if not dir_.is_dir():
        raise NotADirectoryError(dir_)
    fold_command(state_root, dir_)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"session_log.py: {error}", file=sys.stderr)
        raise SystemExit(1) from error
