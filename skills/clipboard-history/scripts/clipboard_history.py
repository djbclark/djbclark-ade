#!/usr/bin/env python3
"""Read-only macOS CopyClip and OctoClip clipboard history lookup and safe single-entry recovery.

Design guarantees:
- Strictly read-only access to CopyClip (`copyclip.sqlite`) and OctoClip (`clips.db` + `.clipbundle`).
- Never reads OctoClip's `secrets/` directory.
- `list` and `find` emit metadata ONLY (timestamps, source app, byte size, `looks_secret` boolean)
  and NEVER print clipboard text into transcripts.
- `get` fetches one explicitly selected entry and fails closed (exit 3, empty stdout) if the text
  matches credential/secret patterns.
- `restore --to-clipboard` / `restore --to-file` delivers exact bytes without echoing them to stdout.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

COREDATA_EPOCH_OFFSET = 978307200  # 2001-01-01T00:00:00Z
MAX_LIMIT = 100
MAX_SCAN_LIMIT = 2000
MAX_READ_BYTES = 2_000_000
DEFAULT_GET_MAX_BYTES = 65_536

OCTOCLIP_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,128}$")
OCTOCLIP_ITEM_ID_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")

# Conservative fail-closed secret detectors for `looks_secret()` (never prints the matched text).
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:gh[pousr]_|github_pat_|sk-[A-Za-z0-9_-]{12,}|csp_live_|xox[bpars]-)[A-Za-z0-9_-]+"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"://[^/\s:@]+:[^@\s/]+@"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|password|passwd|auth[_-]?token|bearer[_-]?token|client[_-]?secret|session[_-]?token|refresh[_-]?token)\s*[:=]\s*\S{6,}"
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
)
_PLAIN_HASH_RE = re.compile(r"^[0-9a-fA-F]{32,128}$")
_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_+/=.-]{32,256}$")


def looks_secret(text: str) -> bool:
    """Return True if text matches known credential/token/private-key patterns."""
    if not text:
        return False
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            return True
    stripped = text.strip()
    if (
        "\n" not in stripped
        and " " not in stripped
        and "/" not in stripped
        and not _PLAIN_HASH_RE.fullmatch(stripped)
        and _OPAQUE_TOKEN_RE.fullmatch(stripped)
    ):
        has_upper = any(c.isupper() for c in stripped)
        has_lower = any(c.islower() for c in stripped)
        has_digit = any(c.isdigit() for c in stripped)
        if has_upper and has_lower and has_digit:
            return True
    return False


def _utc_iso(ts_seconds: Optional[float]) -> Optional[str]:
    if ts_seconds is None:
        return None
    try:
        dt = datetime.datetime.fromtimestamp(float(ts_seconds), tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        return None


def _default_copyclip_db() -> Path:
    override = (os.environ.get("COPYCLIP_DB_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    return (
        Path.home()
        / "Library/Containers/com.fiplab.clipboard/Data/Library/Application Support/CopyClip/copyclip.sqlite"
    )


def _default_octoclip_dir() -> Path:
    override = (os.environ.get("OCTOCLIP_APP_SUPPORT_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/Containers/app.octoclip.v1/Data/Library/Application Support/app.octoclip.v1"


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"database not found: {db_path}")
    uri = "file:" + urllib.parse.quote(str(db_path.resolve()), safe="/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=2.0)


def _read_regular_bounded(path: Path, max_bytes: int = MAX_READ_BYTES) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {path}")
        if st.st_size > max_bytes:
            raise ValueError(f"entry exceeds {max_bytes} byte limit ({st.st_size} bytes)")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"entry exceeds {max_bytes} byte limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- CopyClip backend


def _copyclip_fetch(
    *,
    limit: int,
    app_filter: Optional[str] = None,
    since_unix: Optional[float] = None,
    entry_id: Optional[str] = None,
) -> List[Tuple[Dict[str, Any], Optional[str]]]:
    db = _default_copyclip_db()
    con = _connect_ro(db)
    try:
        sql = (
            "SELECT c.Z_PK, c.ZDATERECORDED, COALESCE(a.ZNAME, ''), COALESCE(c.ZTYPE, ''), c.ZCONTENTS "
            "FROM ZCLIPPING c LEFT JOIN ZSOURCEAPP a ON c.ZSOURCE = a.Z_PK "
        )
        clauses: List[str] = []
        params: List[Any] = []
        if entry_id is not None:
            try:
                pk = int(entry_id)
                if pk < 1:
                    raise ValueError
            except ValueError:
                raise ValueError(f"invalid CopyClip id: {entry_id!r}") from None
            clauses.append("c.Z_PK = ?")
            params.append(pk)
        if app_filter:
            clauses.append("LOWER(COALESCE(a.ZNAME, '')) LIKE ?")
            params.append(f"%{app_filter.lower()}%")
        if since_unix is not None:
            clauses.append("c.ZDATERECORDED >= ?")
            params.append(since_unix - COREDATA_EPOCH_OFFSET)
        if clauses:
            sql += "WHERE " + " AND ".join(clauses) + " "
        sql += "ORDER BY c.ZDATERECORDED DESC, c.Z_PK DESC LIMIT ?"
        params.append(limit)
        out: List[Tuple[Dict[str, Any], Optional[str]]] = []
        for pk, dt_raw, app_name, ctype, content in con.execute(sql, params):
            ts_unix = (float(dt_raw) + COREDATA_EPOCH_OFFSET) if dt_raw is not None else None
            text = content if isinstance(content, str) else None
            raw_bytes = len(text.encode("utf-8")) if text is not None else 0
            meta = {
                "source": "copyclip",
                "id": str(pk),
                "timestamp_utc": _utc_iso(ts_unix),
                "timestamp_unix": ts_unix,
                "source_app": app_name or None,
                "kind": ctype or "text",
                "byte_size": raw_bytes,
                "looks_secret": looks_secret(text) if text is not None else False,
            }
            out.append((meta, text))
        return out
    finally:
        con.close()


# ---------------------------------------------------------------- OctoClip backend


def _octoclip_read_bundle_text(base_dir: Path, clip_id: str) -> Optional[str]:
    if not OCTOCLIP_ID_RE.fullmatch(clip_id):
        raise ValueError(f"invalid OctoClip id: {clip_id!r}")
    clips_root = (base_dir / "assets" / "clips").resolve()
    bundle = (clips_root / f"{clip_id}.clipbundle").resolve()
    try:
        bundle.relative_to(clips_root)
    except ValueError:
        raise ValueError(f"clip bundle path escaped clips root: {clip_id!r}") from None
    summary_path = bundle / "info.clipsummary"
    if not summary_path.is_file():
        return None
    doc = json.loads(_read_regular_bounded(summary_path, 512_000).decode("utf-8", "replace"))
    items = ((doc.get("content") or {}).get("items") or []) if isinstance(doc, dict) else []
    preferred_types = ("public.utf8-plain-text", "text/plain", "public.text")
    candidates: List[Tuple[int, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        for entry in item.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            inner = ((entry.get("data") or {}).get("inner") or {}) if isinstance(entry.get("data"), dict) else {}
            if not isinstance(inner, dict):
                continue
            iid = inner.get("id")
            desc = inner.get("descriptor") if isinstance(inner.get("descriptor"), dict) else {}
            dtype = desc.get("type")
            if isinstance(iid, str) and OCTOCLIP_ITEM_ID_RE.fullmatch(iid) and dtype in preferred_types:
                candidates.append((preferred_types.index(dtype), iid))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    items_root = (bundle / "items").resolve()
    for _, iid in candidates:
        for ext in (".clipdata", ".txt"):
            p = (items_root / f"{iid}{ext}").resolve()
            try:
                p.relative_to(items_root)
            except ValueError:
                continue
            if p.exists():
                return _read_regular_bounded(p, MAX_READ_BYTES).decode("utf-8", "replace")
    return None


def _octoclip_fetch(
    *,
    limit: int,
    app_filter: Optional[str] = None,
    since_unix: Optional[float] = None,
    entry_id: Optional[str] = None,
    load_text: bool = True,
) -> List[Tuple[Dict[str, Any], Optional[str]]]:
    base_dir = _default_octoclip_dir()
    db = base_dir / "clips.db"
    con = _connect_ro(db)
    try:
        sql = (
            "SELECT h.id, h.created_at, COALESCE(a.macos, h.source_app_id, ''), "
            "COALESCE(h.preview_type, h.type, 'clip'), COALESCE(h.byte_size, 0) "
            "FROM history_index h LEFT JOIN clip_apps a ON h.source_app_id = a.id "
        )
        clauses: List[str] = ["h.type = 'clip'"]
        params: List[Any] = []
        if entry_id is not None:
            if not OCTOCLIP_ID_RE.fullmatch(entry_id):
                raise ValueError(f"invalid OctoClip id: {entry_id!r}")
            clauses.append("h.id = ?")
            params.append(entry_id)
        if app_filter:
            clauses.append("LOWER(COALESCE(a.macos, h.source_app_id, '')) LIKE ?")
            params.append(f"%{app_filter.lower()}%")
        if since_unix is not None:
            clauses.append("h.created_at >= ?")
            params.append(int(since_unix * 1000))
        sql += "WHERE " + " AND ".join(clauses) + " ORDER BY h.created_at DESC LIMIT ?"
        params.append(limit)
        out: List[Tuple[Dict[str, Any], Optional[str]]] = []
        for cid, created_ms, app_name, ptype, byte_size in con.execute(sql, params):
            ts_unix = (float(created_ms) / 1000.0) if created_ms is not None else None
            text: Optional[str] = None
            secret = False
            if load_text:
                try:
                    text = _octoclip_read_bundle_text(base_dir, str(cid))
                except (OSError, ValueError):
                    text = None
                if text is not None:
                    secret = looks_secret(text)
            meta = {
                "source": "octoclip",
                "id": str(cid),
                "timestamp_utc": _utc_iso(ts_unix),
                "timestamp_unix": ts_unix,
                "source_app": app_name or None,
                "kind": ptype or "clip",
                "byte_size": len(text.encode("utf-8")) if text is not None else int(byte_size or 0),
                "looks_secret": secret,
            }
            out.append((meta, text))
        return out
    finally:
        con.close()


def _resolve_sources(source: str) -> List[str]:
    if source == "copyclip":
        return ["copyclip"]
    if source == "octoclip":
        return ["octoclip"]
    avail: List[str] = []
    if _default_copyclip_db().is_file():
        avail.append("copyclip")
    if (_default_octoclip_dir() / "clips.db").is_file():
        avail.append("octoclip")
    if not avail:
        raise FileNotFoundError("neither CopyClip nor OctoClip database is available")
    return avail


def _fetch_combined(
    source: str,
    *,
    limit: int,
    app_filter: Optional[str] = None,
    since_unix: Optional[float] = None,
) -> List[Tuple[Dict[str, Any], Optional[str]]]:
    rows: List[Tuple[Dict[str, Any], Optional[str]]] = []
    for src in _resolve_sources(source):
        if src == "copyclip":
            rows.extend(_copyclip_fetch(limit=limit, app_filter=app_filter, since_unix=since_unix))
        else:
            rows.extend(_octoclip_fetch(limit=limit, app_filter=app_filter, since_unix=since_unix, load_text=True))
    rows.sort(key=lambda pair: float(pair[0].get("timestamp_unix") or 0.0), reverse=True)
    return rows[:limit]


def _public_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {k: meta[k] for k in ("source", "id", "timestamp_utc", "source_app", "kind", "byte_size", "looks_secret")}


def _fetch_single(source: str, entry_id: str) -> Tuple[Dict[str, Any], Optional[str]]:
    if source == "copyclip":
        rows = _copyclip_fetch(limit=1, entry_id=entry_id)
    elif source == "octoclip":
        rows = _octoclip_fetch(limit=1, entry_id=entry_id, load_text=True)
    else:
        raise ValueError(f"unsupported source: {source!r}")
    if not rows:
        raise LookupError(f"entry not found: {source}:{entry_id}")
    return rows[0]


def _clip_argv() -> List[str]:
    override = (os.environ.get("CLIPBOARD_HISTORY_CLIP_BIN") or "").strip()
    if override:
        return [override]
    priv_clip = Path.home() / "ops/site-private-djbclark/bin/clip"
    if priv_clip.is_file() and os.access(priv_clip, os.X_OK):
        return [str(priv_clip)]
    return ["/usr/bin/pbcopy"]


def _write_atomic_0600(target: Path, data: bytes) -> None:
    if target.is_symlink():
        raise ValueError(f"refusing to overwrite symlink: {target}")
    parent = target.parent
    if parent.is_symlink():
        raise ValueError(f"refusing to write under symlink parent: {parent}")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".clip-restore-", dir=str(parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if target.is_symlink():
            raise ValueError(f"refusing to overwrite symlink: {target}")
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cmd_list(args: argparse.Namespace) -> int:
    if args.limit < 1 or args.limit > MAX_LIMIT:
        print(f"error: --limit must be between 1 and {MAX_LIMIT}", file=sys.stderr)
        return 2
    since_unix = None
    if args.since_minutes is not None:
        if args.since_minutes <= 0:
            print("error: --since-minutes must be positive", file=sys.stderr)
            return 2
        since_unix = datetime.datetime.now(datetime.timezone.utc).timestamp() - args.since_minutes * 60.0
    rows = _fetch_combined(args.source, limit=args.limit, app_filter=args.app, since_unix=since_unix)
    items = [_public_meta(meta) for meta, _ in rows]
    print(json.dumps({"count": len(items), "items": items}, indent=2))
    return 0


def _cmd_find(args: argparse.Namespace) -> int:
    if args.limit < 1 or args.limit > MAX_LIMIT:
        print(f"error: --limit must be between 1 and {MAX_LIMIT}", file=sys.stderr)
        return 2
    if args.scan_limit < 1 or args.scan_limit > MAX_SCAN_LIMIT:
        print(f"error: --scan-limit must be between 1 and {MAX_SCAN_LIMIT}", file=sys.stderr)
        return 2
    flags = re.IGNORECASE if args.ignore_case else 0
    matcher = None
    needle = None
    if args.regex is not None:
        try:
            matcher = re.compile(args.regex, flags)
        except re.error as exc:
            print(f"error: invalid regex: {exc}", file=sys.stderr)
            return 2
    else:
        needle = args.contains.lower() if args.ignore_case else args.contains

    rows = _fetch_combined(args.source, limit=args.scan_limit, app_filter=args.app)
    matched: List[Dict[str, Any]] = []
    for meta, text in rows:
        if not text:
            continue
        if matcher is not None:
            if not matcher.search(text):
                continue
        else:
            hay = text.lower() if args.ignore_case else text
            assert needle is not None
            if needle not in hay:
                continue
        matched.append(_public_meta(meta))
        if len(matched) >= args.limit:
            break
    print(json.dumps({"count": len(matched), "items": matched}, indent=2))
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    if args.max_bytes < 1 or args.max_bytes > MAX_READ_BYTES:
        print(f"error: --max-bytes must be between 1 and {MAX_READ_BYTES}", file=sys.stderr)
        return 2
    meta, text = _fetch_single(args.source, args.id)
    if text is None:
        print(f"error: entry {args.source}:{args.id} has no UTF-8 text payload", file=sys.stderr)
        return 4
    if meta["looks_secret"]:
        print(
            f"error: refused to print {args.source}:{args.id} to stdout because it looks like a secret/credential; "
            "use `restore --to-clipboard` or `restore --to-file` (0600) instead",
            file=sys.stderr,
        )
        return 3
    encoded = text.encode("utf-8")
    if len(encoded) > args.max_bytes:
        print(
            f"error: entry {args.source}:{args.id} is {len(encoded)} bytes (> --max-bytes {args.max_bytes}); "
            "use `restore --to-file` or raise --max-bytes explicitly",
            file=sys.stderr,
        )
        return 2
    sys.stdout.write(text)
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    meta, text = _fetch_single(args.source, args.id)
    if text is None:
        print(f"error: entry {args.source}:{args.id} has no UTF-8 text payload", file=sys.stderr)
        return 4
    data = text.encode("utf-8")
    if args.to_clipboard:
        env = dict(os.environ, LC_CTYPE="UTF-8")
        proc = subprocess.run(_clip_argv(), input=data, env=env, capture_output=True, timeout=15)
        if proc.returncode != 0:
            print(f"error: clipboard restore command exited {proc.returncode}", file=sys.stderr)
            return 2
        receipt = {
            "action": "restored_to_clipboard",
            **_public_meta(meta),
        }
        print(json.dumps(receipt, indent=2))
        return 0
    target = Path(args.to_file).expanduser()
    _write_atomic_0600(target, data)
    receipt = {
        "action": "restored_to_file",
        "path": str(target),
        "mode": "0600",
        **_public_meta(meta),
    }
    print(json.dumps(receipt, indent=2))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Metadata-first macOS CopyClip/OctoClip history helper.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List recent clipboard entries (metadata only; never prints text)")
    p_list.add_argument("--source", choices=("auto", "copyclip", "octoclip"), default="auto")
    p_list.add_argument("--limit", type=int, default=15)
    p_list.add_argument("--app", default=None, help="Filter by source app substring")
    p_list.add_argument("--since-minutes", type=float, default=None, help="Only entries newer than N minutes")

    p_find = sub.add_parser("find", help="Search clipboard entries in-memory (prints metadata only; never text)")
    p_find.add_argument("--source", choices=("auto", "copyclip", "octoclip"), default="auto")
    g = p_find.add_mutually_exclusive_group(required=True)
    g.add_argument("--contains", default=None, help="Substring match")
    g.add_argument("--regex", default=None, help="Regular expression match")
    p_find.add_argument("-i", "--ignore-case", action="store_true")
    p_find.add_argument("--app", default=None, help="Filter by source app substring")
    p_find.add_argument("--limit", type=int, default=10)
    p_find.add_argument("--scan-limit", type=int, default=200)

    p_get = sub.add_parser("get", help="Print ONE non-secret entry to stdout (refuses secret-looking entries)")
    p_get.add_argument("--source", choices=("copyclip", "octoclip"), required=True)
    p_get.add_argument("--id", required=True)
    p_get.add_argument("--max-bytes", type=int, default=DEFAULT_GET_MAX_BYTES)

    p_res = sub.add_parser("restore", help="Restore ONE entry to clipboard or a 0600 file without printing its value")
    p_res.add_argument("--source", choices=("copyclip", "octoclip"), required=True)
    p_res.add_argument("--id", required=True)
    dest = p_res.add_mutually_exclusive_group(required=True)
    dest.add_argument("--to-clipboard", action="store_true")
    dest.add_argument("--to-file", default=None)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "list":
            return _cmd_list(args)
        if args.cmd == "find":
            return _cmd_find(args)
        if args.cmd == "get":
            return _cmd_get(args)
        if args.cmd == "restore":
            return _cmd_restore(args)
        return 2
    except (ValueError, FileNotFoundError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
