#!/usr/bin/env python3
"""ade_gh_cache: shared GitHub REST ETag cache, cached login, and 20% REST-core reserve ledger.

Pure stdlib (Python 3.9+), zero external dependencies. Used by `bin/ade-merge-ready`,
`bin/review_bots.py`, `bin/ade_fork_sync.py`, and `bin/ade-gh-guard` to reduce shared
GitHub REST core API consumption:

- Conditional GETs (`If-None-Match` via `gh api <path> -i`): HTTP 304 Not Modified returns
  the cached body at 0 REST quota cost.
- Passive REST-core rate-limit ledger (`rate-limit.json`, 0600, atomic write): updated for
  free from `X-RateLimit-*` response headers whenever `X-RateLimit-Resource` is `core`.
  `check_rest_reserve()` guards non-essential REST callers at a 20% reserve floor (default
  1,000/5,000) without making extra `rate_limit` API calls.
- Cached `gh api user` login (`login-<hash>.json`, 24h TTL, keyed by real `gh` binary
  identity + `GH_HOST` + `GH_CONFIG_DIR`).
- Lightweight REST-risk classification for `bin/ade-gh-guard` (warn below 20% REST core;
  shed `--watch` REST polls below 20% and non-essential REST reads below 5% unless
  `ADE_GH_ALLOW_LOW_QUOTA=1`; never blocks GraphQL, `rate_limit`, `gh event`, or writes).

Cache directory defaults to `~/.local/state/djbclark-ade/gh-cache` (override via
`ADE_GH_CACHE_DIR`). Never persists tokens, cookies, or authorization headers.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping

ENV_CACHE_DIR = "ADE_GH_CACHE_DIR"
ENV_ALLOW_LOW_QUOTA = "ADE_GH_ALLOW_LOW_QUOTA"
ENV_SHED_REST = "ADE_GH_SHED_REST"

DEFAULT_RESERVE_RATIO = 0.20
CRITICAL_SHED_RATIO = 0.05
DEFAULT_LOGIN_TTL_S = 86400
MAX_LEDGER_AGE_S = 3600
MAX_CACHE_FILE_BYTES = 4 * 1024 * 1024
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_ETAG_LEN = 256

_HTTP_STATUS_RE = re.compile(r"^HTTP/\d(?:\.\d)?\s+(\d{3})(?:\s[^\r\n]*)?\r?$", re.IGNORECASE)
_ETAG_SAFE_RE = re.compile(r"^[\x21-\x7e]{1,256}$")
_LOGIN_SAFE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")
_HOST_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}$")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

GhRawRunner = Callable[[list[str]], tuple[int, str, str]]


class GhCacheError(RuntimeError):
    """Base error for `ade_gh_cache` operations."""


class RestReserveLowError(GhCacheError):
    """Raised when local REST-core reserve is below threshold and a network call would spend quota."""

    def __init__(self, decision: ReserveDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class RestGetError(GhCacheError):
    """Raised when a `gh api` REST GET fails with a non-304/non-200 error."""

    def __init__(self, returncode: int, status: int | None, detail: str) -> None:
        self.returncode = returncode
        self.status = status
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True)
class ReserveDecision:
    ok: bool
    remaining: int | None = None
    limit: int | None = None
    reset_epoch: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class RestGetResult:
    status: int
    body: str
    from_cache: bool = False
    not_modified: bool = False
    etag: str = ""


def resolve_cache_dir(
    cache_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    src = os.environ if env is None else env
    raw = (src.get(ENV_CACHE_DIR) or "").strip()
    if raw:
        return Path(raw).expanduser()
    home = Path(src.get("HOME") or str(Path.home())).expanduser()
    return home / ".local" / "state" / "djbclark-ade" / "gh-cache"


def _ensure_safe_dir(path: Path) -> bool:
    """Create `path` (0700) and verify it is a real directory, not a symlink."""
    try:
        if path.is_symlink():
            return False
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return False
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return True
    except OSError:
        return False


def _read_json_safe(path: Path, max_bytes: int = MAX_CACHE_FILE_BYTES) -> dict[str, Any] | None:
    """Read a regular non-symlink JSON object with bounded size; return None on any error."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, max_bytes + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                return None
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        obj = json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> bool:
    """Atomically write a 0600 JSON object beside `path`; fail-open returning False on I/O errors."""
    if not _ensure_safe_dir(path.parent):
        return False
    if path.is_symlink():
        return False
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(data) > MAX_CACHE_FILE_BYTES:
        return False
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
        try:
            os.chmod(fd, 0o600)
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(tmp_name, path)
        tmp_name = None
        return True
    except OSError:
        return False
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def parse_http_response(raw: str) -> tuple[int | None, dict[str, str], str]:
    """Parse `gh api ... -i` HTTP header block(s) and body into `(status, lower_headers, body)`.

    When `raw` does not begin with an HTTP status line (for example, raw JSON from a test
    mock without `-i` support), returns `(None, {}, raw)`.
    """
    text = raw or ""
    status_code: int | None = None
    headers: dict[str, str] = {}
    rest = text
    while True:
        stripped = rest.lstrip("\r\n")
        first_nl = stripped.find("\n")
        first_line = stripped if first_nl < 0 else stripped[:first_nl]
        m = _HTTP_STATUS_RE.match(first_line)
        if not m:
            if status_code is None:
                return None, {}, text
            return status_code, headers, stripped
        sep_idx = stripped.find("\r\n\r\n")
        sep_len = 4
        nl_idx = stripped.find("\n\n")
        if nl_idx >= 0 and (sep_idx < 0 or nl_idx < sep_idx):
            sep_idx = nl_idx
            sep_len = 2
        status_code = int(m.group(1))
        header_block = stripped if sep_idx < 0 else stripped[:sep_idx]
        cur_headers: dict[str, str] = {}
        for line in header_block.splitlines()[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                cur_headers[k.strip().lower()] = v.strip()
        headers = cur_headers
        if sep_idx < 0:
            return status_code, headers, ""
        rest = stripped[sep_idx + sep_len :]
        # Stop unwrapping once the body no longer starts with another HTTP header block (redirect chain).
        next_stripped = rest.lstrip("\r\n")
        next_nl = next_stripped.find("\n")
        next_line = next_stripped if next_nl < 0 else next_stripped[:next_nl]
        if not _HTTP_STATUS_RE.match(next_line):
            return status_code, headers, rest


def _rate_limit_path(
    cache_dir: Path | str | None = None,
    *,
    host: str = "github.com",
    env: Mapping[str, str] | None = None,
) -> Path:
    root = resolve_cache_dir(cache_dir, env=env)
    h = host.lower().strip() if _HOST_SAFE_RE.fullmatch((host or "").strip()) else "github.com"
    if h == "github.com":
        return root / "rate-limit.json"
    digest = hashlib.sha256(h.encode("utf-8")).hexdigest()[:16]
    return root / f"rate-limit-{digest}.json"


def _parse_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def record_rate_limit(
    headers: Mapping[str, str],
    *,
    cache_dir: Path | str | None = None,
    host: str = "github.com",
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> bool:
    """Passively record REST `core` rate-limit headers from an HTTP response. Returns True if written."""
    low = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    resource = (low.get("x-ratelimit-resource") or "core").lower()
    if resource != "core":
        return False
    limit = _parse_nonneg_int(low.get("x-ratelimit-limit"))
    remaining = _parse_nonneg_int(low.get("x-ratelimit-remaining"))
    reset = _parse_nonneg_int(low.get("x-ratelimit-reset"))
    if limit is None or limit <= 0 or remaining is None or reset is None:
        return False
    ts = float(time.time() if now is None else now)
    path = _rate_limit_path(cache_dir, host=host, env=env)
    existing = _read_json_safe(path)
    # Never let an older/higher remaining overwrite a fresher lower remaining within the same reset window.
    if existing is not None and existing.get("reset") == reset:
        ex_rem = _parse_nonneg_int(existing.get("remaining"))
        ex_upd = existing.get("updated_at")
        if (
            ex_rem is not None
            and isinstance(ex_upd, (int, float))
            and ts < float(ex_upd)
        ):
            return False
    return _write_json_atomic(
        path,
        {
            "resource": "core",
            "limit": limit,
            "remaining": remaining,
            "reset": reset,
            "updated_at": ts,
        },
    )


def read_rate_limit(
    *,
    cache_dir: Path | str | None = None,
    host: str = "github.com",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    obj = _read_json_safe(_rate_limit_path(cache_dir, host=host, env=env))
    if obj is None:
        return None
    limit = _parse_nonneg_int(obj.get("limit"))
    remaining = _parse_nonneg_int(obj.get("remaining"))
    reset = _parse_nonneg_int(obj.get("reset"))
    updated = obj.get("updated_at")
    if limit is None or limit <= 0 or remaining is None or reset is None or not isinstance(updated, (int, float)):
        return None
    return {
        "limit": limit,
        "remaining": remaining,
        "reset": reset,
        "updated_at": float(updated),
    }


def _fmt_utc(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def check_rest_reserve(
    *,
    min_ratio: float = DEFAULT_RESERVE_RATIO,
    min_abs: int | None = None,
    cache_dir: Path | str | None = None,
    host: str = "github.com",
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> ReserveDecision:
    """Check whether passive local REST-core telemetry stays above `min_ratio` (default 20%)."""
    ts = float(time.time() if now is None else now)
    ledger = read_rate_limit(cache_dir=cache_dir, host=host, env=env)
    if ledger is None:
        return ReserveDecision(ok=True)
    reset = ledger["reset"]
    if ts >= reset or (ts - ledger["updated_at"]) > MAX_LEDGER_AGE_S:
        return ReserveDecision(
            ok=True,
            remaining=ledger["remaining"],
            limit=ledger["limit"],
            reset_epoch=reset,
        )
    limit = ledger["limit"]
    remaining = ledger["remaining"]
    floor = max(int(limit * min_ratio), int(min_abs or 0))
    if remaining == 0 or remaining < floor:
        return ReserveDecision(
            ok=False,
            remaining=remaining,
            limit=limit,
            reset_epoch=reset,
            reason=(
                f"GitHub REST core reserve low ({remaining}/{limit}, floor {floor}, "
                f"resets {_fmt_utc(reset)})"
            ),
        )
    return ReserveDecision(
        ok=True,
        remaining=remaining,
        limit=limit,
        reset_epoch=reset,
    )


def _validate_rest_path(path: str) -> str:
    if not isinstance(path, str):
        raise GhCacheError("REST path must be a string")
    cleaned = path.strip()
    if not cleaned or cleaned.startswith(("-", "/")) or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise GhCacheError(f"invalid GitHub REST path: {path!r}")
    base_part = cleaned.split("?", 1)[0]
    if ".." in base_part.split("/"):
        raise GhCacheError(f"path traversal refused in GitHub REST path: {path!r}")
    return cleaned


def _etag_entry_path(
    host: str,
    path: str,
    *,
    cache_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    root = resolve_cache_dir(cache_dir, env=env)
    key = hashlib.sha256(f"{host.lower()}\0{path}".encode("utf-8")).hexdigest()
    return root / "etag" / f"{key}.json"


def _default_gh_runner(gh_bin: str = "gh", timeout: float = 30.0) -> GhRawRunner:
    def _run(argv: list[str]) -> tuple[int, str, str]:
        p = subprocess.run(
            [gh_bin, *argv],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return p.returncode, p.stdout or "", p.stderr or ""

    return _run


def cached_rest_get(
    path: str,
    runner: GhRawRunner | None = None,
    *,
    gh_bin: str = "gh",
    timeout: float = 30.0,
    host: str = "github.com",
    extra_headers: tuple[str, ...] = (),
    cache_404_ttl_s: float = 0.0,
    reserve_min_ratio: float | None = None,
    cache_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> RestGetResult:
    """Perform a conditional GET via `gh api <path> -i` with ETag/`If-None-Match` caching.

    - HTTP 304 Not Modified returns the cached body without spending GitHub REST quota.
    - Passively records `X-RateLimit-*` core headers on every HTTP response.
    - When `reserve_min_ratio` is set and local REST core is below the floor (without a
      cached ETag, or when remaining == 0), raises `RestReserveLowError` without hitting GitHub.
    """
    clean_path = _validate_rest_path(path)
    ts = float(time.time() if now is None else now)
    entry_path = _etag_entry_path(host, clean_path, cache_dir=cache_dir, env=env)
    cached = _read_json_safe(entry_path)

    if (
        cache_404_ttl_s > 0
        and cached is not None
        and cached.get("status") == 404
        and isinstance(cached.get("validated_at"), (int, float))
        and (ts - float(cached["validated_at"])) < cache_404_ttl_s
    ):
        return RestGetResult(status=404, body="", from_cache=True, not_modified=False, etag="")

    cached_etag = ""
    if (
        cached is not None
        and cached.get("status") == 200
        and isinstance(cached.get("body"), str)
        and isinstance(cached.get("etag"), str)
        and _ETAG_SAFE_RE.fullmatch(cached["etag"])
    ):
        cached_etag = cached["etag"]

    if reserve_min_ratio is not None:
        dec = check_rest_reserve(
            min_ratio=reserve_min_ratio,
            cache_dir=cache_dir,
            host=host,
            env=env,
            now=ts,
        )
        # An unconditional request (no ETag) or a fully depleted 0-remaining core window cannot proceed.
        if not dec.ok and (not cached_etag or dec.remaining == 0):
            raise RestReserveLowError(dec)

    argv: list[str] = ["api", clean_path, "-i"]
    if host and host.lower() != "github.com":
        if not _HOST_SAFE_RE.fullmatch(host):
            raise GhCacheError(f"invalid GitHub host: {host!r}")
        argv.extend(["--hostname", host])
    for hdr in extra_headers:
        if any(c in hdr for c in ("\r", "\n", "\x00")):
            raise GhCacheError("invalid HTTP header")
        argv.extend(["-H", hdr])
    if cached_etag:
        argv.extend(["-H", f"If-None-Match: {cached_etag}"])

    call = runner or _default_gh_runner(gh_bin=gh_bin, timeout=timeout)
    rc, stdout, stderr = call(argv)
    status, headers, body = parse_http_response(stdout)
    if headers:
        record_rate_limit(headers, cache_dir=cache_dir, host=host, env=env, now=ts)

    if status == 304 and cached is not None and cached.get("status") == 200 and isinstance(cached.get("body"), str):
        new_etag = headers.get("etag") or cached_etag
        if _ETAG_SAFE_RE.fullmatch(new_etag):
            _write_json_atomic(
                entry_path,
                {
                    "status": 200,
                    "etag": new_etag,
                    "body": cached["body"],
                    "validated_at": ts,
                },
            )
        return RestGetResult(
            status=200,
            body=cached["body"],
            from_cache=True,
            not_modified=True,
            etag=new_etag,
        )

    if status == 200 or (status is None and rc == 0):
        resp_etag = (headers.get("etag") or "").strip()
        if status == 200 and _ETAG_SAFE_RE.fullmatch(resp_etag) and len(body.encode("utf-8")) <= MAX_BODY_BYTES:
            _write_json_atomic(
                entry_path,
                {
                    "status": 200,
                    "etag": resp_etag,
                    "body": body,
                    "validated_at": ts,
                },
            )
        return RestGetResult(
            status=200,
            body=body,
            from_cache=False,
            not_modified=False,
            etag=resp_etag,
        )

    if status == 404 or (rc != 0 and "HTTP 404" in f"{stderr}\n{stdout}"):
        if cache_404_ttl_s > 0 and status == 404:
            _write_json_atomic(entry_path, {"status": 404, "validated_at": ts})
        return RestGetResult(status=404, body=body, from_cache=False, not_modified=False, etag="")

    detail = (stderr or stdout).strip().replace("\n", " ")[:300] or f"gh api {clean_path} failed (rc={rc})"
    raise RestGetError(rc, status, detail)


def _gh_identity_key(gh_bin: str, env: Mapping[str, str]) -> str:
    resolved = gh_bin
    try:
        if os.sep in gh_bin:
            resolved = os.path.realpath(gh_bin)
        else:
            for d in (env.get("PATH") or "").split(os.pathsep):
                cand = os.path.join(d, gh_bin) if d else ""
                if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                    resolved = os.path.realpath(cand)
                    break
        st = os.stat(resolved)
        bin_sig = f"{resolved}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        bin_sig = resolved
    host = (env.get("GH_HOST") or "github.com").strip().lower()
    cfg = (env.get("GH_CONFIG_DIR") or env.get("HOME") or "").strip()
    token_fp = hashlib.sha256((env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").encode("utf-8")).hexdigest()[:12]
    return hashlib.sha256(f"{bin_sig}\0{host}\0{cfg}\0{token_fp}".encode("utf-8")).hexdigest()[:24]


def cached_gh_login(
    gh_bin: str = "gh",
    runner: GhRawRunner | None = None,
    *,
    ttl_s: float = DEFAULT_LOGIN_TTL_S,
    cache_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> str:
    """Return the authenticated GitHub login, caching for `ttl_s` (24h) per `gh` identity."""
    proc_env = os.environ if env is None else env
    ts = float(time.time() if now is None else now)
    key = _gh_identity_key(gh_bin, proc_env)
    path = resolve_cache_dir(cache_dir, env=proc_env) / f"login-{key}.json"
    cached = _read_json_safe(path)
    if (
        cached is not None
        and isinstance(cached.get("login"), str)
        and _LOGIN_SAFE_RE.fullmatch(cached["login"])
        and isinstance(cached.get("updated_at"), (int, float))
        and (ts - float(cached["updated_at"])) < ttl_s
    ):
        return cached["login"]

    call = runner or _default_gh_runner(gh_bin=gh_bin, timeout=30.0)
    rc, stdout, stderr = call(["api", "user", "-q", ".login"])
    if rc != 0:
        raise RuntimeError(f"gh api user failed: {(stderr or stdout).strip()}")
    login = (stdout or "").strip()
    if not login:
        raise RuntimeError("gh api user returned empty login")
    if _LOGIN_SAFE_RE.fullmatch(login):
        _write_json_atomic(path, {"login": login, "updated_at": ts})
    return login


def classify_gh_rest_risk(argv: list[str]) -> str:
    """Classify a `gh` command's REST-core quota risk for `bin/ade-gh-guard`.

    Returns one of:
      - `"poll_watch"`: blocking REST polling loop (`gh pr checks --watch`, `gh run watch`)
      - `"rest_read"`: read-only REST-core-heavy command (`gh pr checks`, `gh run list|view`,
        `gh release list|view`, non-GraphQL/non-`rate_limit` GET `gh api`)
      - `"safe"`: GraphQL, `rate_limit`, `gh event`, `gh auth`, writes/mutations, or unknown
    """
    if not argv:
        return "safe"
    # Skip leading global flags (e.g. -R owner/repo, --hostname host).
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in ("-R", "--repo", "--hostname") and i + 1 < len(argv):
            i += 2
            continue
        i += 1
    if i >= len(argv):
        return "safe"
    group = argv[i].lower()
    sub = argv[i + 1].lower() if i + 1 < len(argv) and not argv[i + 1].startswith("-") else ""
    rest = argv[i + 1 :]

    if group in ("auth", "event", "browse", "config", "completion", "extension", "ext", "ssh-key", "gpg-key"):
        return "safe"

    if group == "pr" and sub == "checks":
        if any(a in ("-w", "--watch") for a in rest):
            return "poll_watch"
        return "rest_read"

    if group == "run":
        if sub == "watch":
            return "poll_watch"
        if sub in ("list", "ls", "view", "download"):
            return "rest_read"
        return "safe"

    if group == "release":
        if sub in ("list", "ls", "view"):
            return "rest_read"
        return "safe"

    if group == "api":
        # Check method and whether this is GraphQL or rate_limit or a write.
        has_body_field = False
        endpoint = ""
        j = i + 1
        while j < len(argv):
            tok = argv[j]
            low = tok.lower()
            if low in ("-x", "--method") and j + 1 < len(argv):
                if argv[j + 1].upper() in _MUTATING_METHODS:
                    return "safe"
                j += 2
                continue
            if low.startswith("--method="):
                if tok.split("=", 1)[1].upper() in _MUTATING_METHODS:
                    return "safe"
                j += 1
                continue
            if low.startswith("-x") and len(tok) > 2:
                if tok[2:].upper() in _MUTATING_METHODS:
                    return "safe"
                j += 1
                continue
            if low in ("--input",) or low.startswith("--input="):
                return "safe"
            if low in ("-f", "--field", "--raw-field") or low.startswith(("--field=", "--raw-field=")) or (
                tok.startswith(("-f", "-F")) and len(tok) > 2 and not tok.startswith("--")
            ):
                has_body_field = True
                j += 2 if low in ("-f", "--field", "--raw-field") else 1
                continue
            if low in ("-h", "--header", "-q", "--jq", "-t", "--template", "--hostname", "--cache") and j + 1 < len(argv):
                j += 2
                continue
            if tok.startswith("-"):
                j += 1
                continue
            if not endpoint:
                endpoint = tok.lstrip("/").lower()
            j += 1
        if endpoint == "graphql" or endpoint == "rate_limit" or endpoint.startswith("rate_limit?"):
            return "safe"
        if has_body_field:
            # Without explicit -X GET, -f/-F makes `gh api` POST (a write/mutation).
            explicit_get = any(
                (argv[k].lower() in ("-x", "--method") and k + 1 < len(argv) and argv[k + 1].upper() == "GET")
                or argv[k].lower() in ("-xget", "--method=get")
                for k in range(i + 1, len(argv))
            )
            if not explicit_get:
                return "safe"
        return "rest_read"

    return "safe"
