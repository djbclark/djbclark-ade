#!/usr/bin/env python3
"""Deterministic verifier for Tier 2 handoff pointers, sections, and transcript quotes.

Checks a Tier 2 handoff document (`HANDOFF_*.md`) without calling any LLM:
1. Strict YAML frontmatter parsing (missing, unterminated, empty, duplicate keys,
   unbalanced quotes, placeholder values, and valid `head_sha`).
2. Required Tier 2 sections present with real non-placeholder content (shared
   CommonMark fence handling excludes empty fence blocks; transcript-backed
   heuristic flags `none`/`empty` in substantive sections when a substantial
   transcript dump is present).
3. Local Markdown links (supporting balanced parentheses and `<...>` destinations),
   local-authority `file://` URLs, optional backticked paths, `#Lstart-Lend` /
   `:start-end` line ranges (including malformed range syntax and huge numbers),
   and `[[HANDOFF_...]]` wikilinks all resolve cleanly without following symlinks
   or blocking on FIFOs (`O_NONBLOCK | O_NOFOLLOW`).
4. Speaker-attributed verification for `- [ruling] "..."` operator rulings (matching
   only `[User]` turns in Paseo captures or `role == "user"` messages in JSONL,
   with word-boundary matching; flags missing transcript or unattributed dumps)
   and verbatim verification for quoted blockquotes (`> "..."` / `> Quote: ...`).

Exit codes:
  0 — all checks passed
  1 — one or more deterministic verification findings
  2 — invalid CLI arguments or unreadable input file
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

MAX_HANDOFF_BYTES = 4 * 1024 * 1024
MAX_TARGET_BYTES = 8 * 1024 * 1024
MAX_TOTAL_TARGET_BYTES = 32 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 16 * 1024 * 1024
MAX_LINE_DIGITS = 9
MIN_QUOTE_CHARS = 12
MIN_RULING_QUOTE_CHARS = 4
SUBSTANTIAL_TRANSCRIPT_CHARS = 500
SUBSTANTIAL_TRANSCRIPT_UPDATES = 5

REQUIRED_SECTIONS = (
    "The Goal",
    "Where We Are",
    "What We Tried",
    "Key Decisions",
    "Where We're Going",
    "Quick Start",
)
SUBSTANTIVE_NON_EMPTY_WITH_TRANSCRIPT = frozenset({
    "The Goal",
    "Where We Are",
    "Evidence & Data",
})

REQUIRED_FRONTMATTER = (
    "schema_version",
    "handoff_id",
    "lineage",
    "repo",
    "branch",
    "head_sha",
    "created_at",
)

_PLACEHOLDER_TOKEN_RE = re.compile(
    r"^(?:tbd|todo|fixme|placeholder|xxx+|\.\.\.|…|\[(?:link|path|tbd|todo|fill[^\]]*)\])$",
    re.IGNORECASE,
)
_PLACEHOLDER_ANGLE_RE = re.compile(
    r"^<(?:path|file|dir|repo|branch|sha|head_sha|id|handoff_id|event_id|url|link|tbd|todo|fill[^>\n]*|your-[^>\n]*|path/to/[^>\n]*)>$",
    re.IGNORECASE,
)
_PLACEHOLDER_PATH_RE = re.compile(
    r"(?:^|/)(?:tbd|todo|fixme|placeholder|path/to|your-[a-z0-9_-]+|\.\.\.|<[^>\n]+>)(?:/|$)",
    re.IGNORECASE,
)
_FALSE_EMPTY_BODY_RE = re.compile(
    r"^(?:none|n/?a|nothing|empty|no\s+(?:changes|data|evidence|work|updates|activity|notes)\.?|-)$",
    re.IGNORECASE,
)
_FILE_URL_RE = re.compile(r"\bfile://[^\s<>)\"']+")
_WIKILINK_RE = re.compile(r"\[\[([^\]\n|]+)(?:\|[^\]\n]*)?\]\]")
_BACKTICK_PATH_RE = re.compile(r"`([^`\n]+)`")
_RULING_LINE_RE = re.compile(r"^\s*-\s*\[ruling\]\s*(.*)$", re.IGNORECASE)
_DOUBLE_QUOTE_RE = re.compile(r'["“]([^"”\n]{12,})["”]')
_EXPLICIT_QUOTE_BLOCK_RE = re.compile(r"^\s*>\s*(?:quote|verbatim)\s*:\s*(.+)$", re.IGNORECASE)
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
# CommonMark fenced code blocks allow at most 3 leading spaces.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ANCHOR_LINE_STRICT_RE = re.compile(r"^#L(\d+)(?:-L?(\d+))?$")
_ANCHOR_LINE_LIKE_RE = re.compile(r"^#L(?:\d|$|[^A-Za-z_])")
_COLON_RANGE_STRICT_RE = re.compile(r":(\d+)(?:-(\d+))?$")
_COLON_RANGE_LIKE_RE = re.compile(r":(?:\d+[^/\s]*|L\d*[^/\s]*)$")
_REMOTE_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_PATH_EXT_RE = re.compile(
    r"\.(?:py|md|toml|yaml|yml|json|sh|js|mjs|ts|tsx|go|rs|swift|c|h|txt|ini|cfg)$",
    re.IGNORECASE,
)
_PASEO_SPEAKER_RE = re.compile(r"^\[(User|Assistant|System|Tool|Reasoning|Thinking)(?:\s[^\]]*)?\]\s*(.*)$")


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    line: int
    message: str
    snippet: str = ""


class VerifyInputError(RuntimeError):
    """Raised when input files cannot be read safely."""


def _read_regular_file(path: Path, *, max_bytes: int, label: str) -> bytes:
    """Open with O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC so FIFOs and symlinks fail fast."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise VerifyInputError(f"cannot open {label} {path}: {exc.strerror or exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise VerifyInputError(f"{label} is not a regular file: {path}")
        if st.st_size > max_bytes:
            raise VerifyInputError(f"{label} exceeds {max_bytes} bytes: {path}")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise VerifyInputError(f"{label} exceeds {max_bytes} bytes: {path}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _normalize_quote_text(text: str) -> str:
    translated = (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u00a0", " ")
    )
    return re.sub(r"\s+", " ", translated).strip()


def _matches_with_word_boundaries(needle: str, haystack: str) -> bool:
    """Match `needle` inside `haystack` without cutting across alphanumeric word interiors."""
    if not needle or not haystack:
        return False
    need_left = needle[0].isalnum()
    need_right = needle[-1].isalnum()
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx < 0:
            return False
        left_ok = (not need_left) or idx == 0 or not haystack[idx - 1].isalnum()
        end = idx + len(needle)
        right_ok = (not need_right) or end == len(haystack) or not haystack[end].isalnum()
        if left_ok and right_ok:
            return True
        start = idx + 1


def _extract_paseo_speaker_turns(text: str) -> Tuple[List[str], bool]:
    """Extract `[User]` turn bodies from Paseo `get_agent_activity` text.

    Returns `(user_turns, has_speaker_labels)`.
    """
    user_chunks: List[str] = []
    cur_speaker: Optional[str] = None
    cur_lines: List[str] = []
    saw_label = False

    def flush() -> None:
        if cur_speaker == "User" and cur_lines:
            user_chunks.append("\n".join(cur_lines))

    for line in text.splitlines():
        m = _PASEO_SPEAKER_RE.match(line)
        if m:
            flush()
            saw_label = True
            cur_speaker = m.group(1)
            cur_lines = [m.group(2)] if m.group(2) else []
        elif cur_speaker is not None:
            cur_lines.append(line)
    flush()
    return user_chunks, saw_label


def _extract_message_text(rec: Dict[str, Any]) -> str:
    """Extract only message body strings (not arbitrary metadata keys) from a JSONL record."""
    parts: List[str] = []
    for key in ("content", "text", "message", "body"):
        val = rec.get(key)
        if isinstance(val, str):
            parts.append(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    for subkey in ("text", "content"):
                        sv = item.get(subkey)
                        if isinstance(sv, str):
                            parts.append(sv)
        elif isinstance(val, dict):
            for subkey in ("text", "content"):
                sv = val.get(subkey)
                if isinstance(sv, str):
                    parts.append(sv)
    return "\n".join(parts)


def _load_transcript_source(path: Path) -> Tuple[str, List[str], bool, int]:
    """Return `(full_text, operator_turns, has_speaker_attribution, update_count_hint)`."""
    raw = _read_regular_file(path, max_bytes=MAX_TRANSCRIPT_BYTES, label="transcript")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyInputError(f"transcript is not valid UTF-8: {path}") from exc

    stripped = text.lstrip()
    if path.suffix.lower() == ".json" or (stripped.startswith("{") and stripped.rstrip().endswith("}")):
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError) as exc:
            if path.suffix.lower() == ".json":
                raise VerifyInputError(f"transcript JSON is malformed or too deeply nested: {path}") from exc
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("content"), str):
            uc = obj.get("update_count")
            count = uc if isinstance(uc, int) and not isinstance(uc, bool) and uc >= 0 else 0
            body = obj["content"]
            user_turns, has_labels = _extract_paseo_speaker_turns(body)
            return body, user_turns, has_labels, count
        if path.suffix.lower() == ".json":
            raise VerifyInputError(f"JSON transcript must be an object with string 'content': {path}")

    if path.suffix.lower() == ".jsonl":
        all_parts: List[str] = []
        user_parts: List[str] = []
        has_roles = False
        count = 0
        for line in text.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            try:
                rec = json.loads(line_s)
            except (ValueError, RecursionError) as exc:
                raise VerifyInputError(f"JSONL transcript contains malformed/deep record: {path}") from exc
            if not isinstance(rec, dict):
                continue
            count += 1
            msg_text = _extract_message_text(rec)
            if msg_text:
                all_parts.append(msg_text)
            role = rec.get("role")
            if isinstance(role, str) and role.strip():
                has_roles = True
                if role.strip().lower() in {"user", "human", "operator"} and msg_text:
                    user_parts.append(msg_text)
        return "\n".join(all_parts), user_parts, has_roles, count

    user_turns, has_labels = _extract_paseo_speaker_turns(text)
    return text, user_turns, has_labels, 0


def _parse_frontmatter(
    lines: Sequence[str],
    findings: List[Finding],
    *,
    require_frontmatter: bool,
) -> Tuple[Dict[str, Tuple[int, str]], int]:
    """Parse leading YAML frontmatter strictly (`---` ... `---`)."""
    if not lines or lines[0].strip() != "---":
        if require_frontmatter:
            findings.append(Finding("MISSING_FRONTMATTER_BLOCK", "error", 1, "missing leading YAML frontmatter block"))
        return {}, 0

    end_idx: Optional[int] = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        findings.append(Finding("UNTERMINATED_FRONTMATTER", "error", 1, "unterminated YAML frontmatter block"))
        return {}, 0

    fields: Dict[str, Tuple[int, str]] = {}
    for idx in range(1, end_idx):
        raw_ln = lines[idx]
        if not raw_ln.strip() or raw_ln.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw_ln)
        if not m:
            continue
        key = m.group(1)
        raw_val = m.group(2).strip()
        lineno = idx + 1
        if key in fields:
            findings.append(Finding("DUPLICATE_FRONTMATTER_KEY", "error", lineno, f"duplicate frontmatter key: {key}", key))
            continue
        val = raw_val
        if raw_val.startswith(('"', "'")):
            q = raw_val[0]
            if len(raw_val) < 2 or not raw_val.endswith(q):
                findings.append(
                    Finding(
                        "MALFORMED_FRONTMATTER_VALUE",
                        "error",
                        lineno,
                        f"unbalanced quote in frontmatter key {key}",
                        raw_val[:80],
                    )
                )
                fields[key] = (lineno, raw_val)
                continue
            val = raw_val[1:-1]
        elif raw_val.endswith(('"', "'")) and not raw_val.startswith("["):
            findings.append(
                Finding(
                    "MALFORMED_FRONTMATTER_VALUE",
                    "error",
                    lineno,
                    f"unbalanced trailing quote in frontmatter key {key}",
                    raw_val[:80],
                )
            )
            fields[key] = (lineno, raw_val)
            continue
        fields[key] = (lineno, val)

    if not fields and require_frontmatter:
        findings.append(Finding("EMPTY_FRONTMATTER", "error", 1, "YAML frontmatter block is empty"))
    return fields, end_idx + 1


def _is_placeholder_value(val: str) -> bool:
    s = val.strip()
    if not s:
        return True
    if _PLACEHOLDER_TOKEN_RE.fullmatch(s) or _PLACEHOLDER_ANGLE_RE.fullmatch(s):
        return True
    if s.startswith("<") and s.endswith(">") and "/" not in s and "." not in s:
        return True
    if re.fullmatch(r"0{7,40}", s):
        return True
    return False


def _parse_bounded_int(digits: str) -> Optional[int]:
    if not digits or not digits.isdigit() or len(digits) > MAX_LINE_DIGITS:
        return None
    return int(digits)


def _strip_target_and_range(raw_target: str) -> Tuple[str, Optional[int], Optional[int], Optional[str]]:
    """Split a pointer target into `(path_str, start_line, end_line, error_reason)`."""
    target = raw_target.strip()
    if target.startswith("<") and target.endswith(">") and len(target) > 2:
        target = target[1:-1].strip()
    # Optional markdown title: `path "title"` (only if not angle-bracketed)
    if not raw_target.strip().startswith("<") and " " in target and not target.startswith("file://"):
        parts = target.split(None, 1)
        if len(parts) == 2 and parts[1].startswith(('"', "'")):
            target = parts[0]

    start: Optional[int] = None
    end: Optional[int] = None

    if target.startswith("file://"):
        parsed = urlparse(target)
        if parsed.netloc not in ("", "localhost"):
            return target, None, None, f"nonlocal file URI authority: {parsed.netloc!r}"
        path_part = unquote(parsed.path)
        frag = f"#{parsed.fragment}" if parsed.fragment else ""
        if frag:
            if _ANCHOR_LINE_STRICT_RE.fullmatch(frag):
                m = _ANCHOR_LINE_STRICT_RE.fullmatch(frag)
                assert m is not None
                start = _parse_bounded_int(m.group(1))
                end = _parse_bounded_int(m.group(2)) if m.group(2) else start
                if start is None or end is None:
                    return path_part, None, None, f"line number out of range in {frag}"
                return path_part, start, end, None
            if _ANCHOR_LINE_LIKE_RE.match(frag):
                return path_part, None, None, f"malformed line reference fragment: {frag}"
        # Also support colon range on file:// path (e.g. file:///path/to/a.py:10-20)
        return _split_colon_range(path_part)

    if "#" in target:
        raw_path, frag_body = target.split("#", 1)
        path_part = unquote(raw_path)
        frag = f"#{frag_body}"
        m = _ANCHOR_LINE_STRICT_RE.fullmatch(frag)
        if m:
            start = _parse_bounded_int(m.group(1))
            end = _parse_bounded_int(m.group(2)) if m.group(2) else start
            if start is None or end is None:
                return path_part, None, None, f"line number out of range in {frag}"
            return path_part, start, end, None
        if _ANCHOR_LINE_LIKE_RE.match(frag):
            return path_part, None, None, f"malformed line reference fragment: {frag}"
        return path_part, None, None, None

    return _split_colon_range(unquote(target))


def _split_colon_range(path_part: str) -> Tuple[str, Optional[int], Optional[int], Optional[str]]:
    m_strict = _COLON_RANGE_STRICT_RE.search(path_part)
    if m_strict:
        base = path_part[: m_strict.start()]
        start = _parse_bounded_int(m_strict.group(1))
        end = _parse_bounded_int(m_strict.group(2)) if m_strict.group(2) else start
        if start is None or end is None:
            return base, None, None, f"line number out of range in {m_strict.group(0)}"
        return base, start, end, None
    m_like = _COLON_RANGE_LIKE_RE.search(path_part)
    if m_like:
        return path_part[: m_like.start()], None, None, f"malformed colon line reference: {m_like.group(0)}"
    return path_part, None, None, None


def _is_placeholder_pointer(raw_target: str) -> bool:
    t = raw_target.strip()
    if not t:
        return True
    if _PLACEHOLDER_TOKEN_RE.fullmatch(t) or _PLACEHOLDER_ANGLE_RE.fullmatch(t):
        return True
    # Valid Markdown angle destination `<notes.md>` or `<docs/a b.md>` is NOT a placeholder
    if t.startswith("<") and t.endswith(">") and len(t) > 2:
        inner = t[1:-1].strip()
        if not inner:
            return True
        if _PLACEHOLDER_TOKEN_RE.fullmatch(inner) or _PLACEHOLDER_PATH_RE.search(inner):
            return True
        if "/" not in inner and "." not in inner and not inner.startswith("file://"):
            return True
        return False
    if _PLACEHOLDER_PATH_RE.search(t):
        return True
    if "<" in t and ">" in t and re.search(r"<[A-Za-z0-9_.-]+>", t):
        return True
    return False


def _iter_markdown_links(line: str) -> List[Tuple[int, int, str, str]]:
    """Parse `[label](destination)` with balanced parentheses and `<...>` destinations."""
    out: List[Tuple[int, int, str, str]] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "[" and (i == 0 or line[i - 1] not in ("!", "\\")):
            close_b = line.find("]", i + 1)
            if close_b != -1 and close_b + 1 < n and line[close_b + 1] == "(":
                label = line[i + 1 : close_b]
                j = close_b + 2
                if j < n and line[j] == "<":
                    close_a = line.find(">", j + 1)
                    if close_a != -1:
                        k = close_a + 1
                        while k < n and line[k] == " ":
                            k += 1
                        if k < n and line[k] == ")":
                            dest = line[j : close_a + 1]
                            out.append((i, k + 1, label, dest))
                            i = k + 1
                            continue
                depth = 0
                k = j
                found_end = -1
                while k < n:
                    ch = line[k]
                    if ch == "\\":
                        k += 2
                        continue
                    if ch == "(":
                        depth += 1
                    elif ch == ")":
                        if depth == 0:
                            found_end = k
                            break
                        depth -= 1
                    k += 1
                if found_end != -1:
                    dest = line[j:found_end].strip()
                    out.append((i, found_end + 1, label, dest))
                    i = found_end + 1
                    continue
        i += 1
    return out


def _resolve_local_path(
    path_str: str,
    *,
    handoff_dir: Path,
    repo_root: Optional[Path],
) -> Tuple[Optional[Path], Optional[str]]:
    """Resolve `path_str` and validate final component is a regular file or dir (not symlink/special).

    Precedence:
    - Absolute / `~/...`: checked directly.
    - Explicit `./...` or `../...`: document-relative (`handoff_dir`) first, then `repo_root`.
    - Bare relative (`src/app.py`): `repo_root` first when given, then `handoff_dir`.
    """
    if not path_str:
        return None, "empty path"
    expanded = os.path.expanduser(path_str)
    p = Path(expanded)
    candidates: List[Path] = []
    if p.is_absolute():
        candidates.append(p)
    elif path_str.startswith(("./", "../")):
        candidates.append(handoff_dir / p)
        if repo_root is not None:
            candidates.append(repo_root / p)
    else:
        if repo_root is not None:
            candidates.append(repo_root / p)
        candidates.append(handoff_dir / p)

    for cand in candidates:
        try:
            st = os.lstat(os.fspath(cand))
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            return cand, "symlink pointer targets are not allowed"
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            return cand, "special/non-regular pointer target is not allowed"
        return cand, None
    return None, None


def _classify_lines(lines: Sequence[str]) -> List[Tuple[int, str, str]]:
    """Classify each 1-based line as `'prose'`, `'fence_delim'`, or `'code'` using CommonMark fences."""
    out: List[Tuple[int, str, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, start=1):
        m = _FENCE_OPEN_RE.match(line)
        if m:
            tok = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
                out.append((idx, line, "fence_delim"))
                continue
            rest = line[m.end() :].strip()
            if tok[0] == fence_char and len(tok) >= fence_len and rest == "":
                in_fence = False
                fence_char = ""
                fence_len = 0
                out.append((idx, line, "fence_delim"))
                continue
        out.append((idx, line, "code" if in_fence else "prose"))
    return out


def _extract_ruling_quote(rest: str) -> Optional[str]:
    """Extract the quoted span from `- [ruling] ...`, handling internal quotes before `(name, date)`."""
    s = rest.strip()
    if not s:
        return None
    # Strip optional trailing attribution `(djbclark, 2026-11-28)`
    s_no_attr = re.sub(r"\s*\([^()\n]{4,60}\)\.?\s*$", "", s).strip()
    if len(s_no_attr) >= 2 and s_no_attr[0] in ('"', "\u201c") and s_no_attr[-1] in ('"', "\u201d"):
        return s_no_attr[1:-1]
    # Fallback: span between first opening quote and last closing quote
    first_q = min((i for i in (s_no_attr.find('"'), s_no_attr.find("\u201c")) if i >= 0), default=-1)
    last_q = max(s_no_attr.rfind('"'), s_no_attr.rfind("\u201d"))
    if first_q >= 0 and last_q > first_q:
        return s_no_attr[first_q + 1 : last_q]
    return None


def verify_handoff(
    handoff_path: Path,
    *,
    repo_root: Optional[Path] = None,
    handoff_dir: Optional[Path] = None,
    transcript_paths: Sequence[Path] = (),
    require_frontmatter: bool = True,
    require_sections: bool = True,
    strict_paths: bool = False,
    allow_unverified_rulings: bool = False,
) -> Dict[str, Any]:
    """Run all deterministic checks on `handoff_path` and return a structured report."""
    raw = _read_regular_file(handoff_path, max_bytes=MAX_HANDOFF_BYTES, label="handoff")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyInputError(f"handoff is not valid UTF-8: {handoff_path}") from exc

    lines = text.splitlines()
    findings: List[Finding] = []
    h_dir = handoff_dir.expanduser().resolve() if handoff_dir is not None else handoff_path.expanduser().resolve().parent
    r_root = repo_root.expanduser().resolve() if repo_root is not None else None

    # 1. Strict frontmatter checks
    fm, body_start = _parse_frontmatter(lines, findings, require_frontmatter=require_frontmatter)
    if require_frontmatter or fm:
        for req in REQUIRED_FRONTMATTER:
            if req not in fm:
                findings.append(Finding("MISSING_FRONTMATTER", "error", 1, f"missing frontmatter key: {req}"))
            else:
                ln, val = fm[req]
                if _is_placeholder_value(val):
                    findings.append(
                        Finding("PLACEHOLDER_FRONTMATTER", "error", ln, f"placeholder/empty frontmatter value for {req}", val)
                    )
        if "head_sha" in fm:
            ln, sha = fm["head_sha"]
            if sha and not _is_placeholder_value(sha) and not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                findings.append(
                    Finding("INVALID_HEAD_SHA", "error", ln, f"frontmatter head_sha is not a git SHA: {sha!r}", sha)
                )

    # Auto-pick transcript from frontmatter if not explicitly passed
    effective_transcripts: List[Path] = [Path(p).expanduser() for p in transcript_paths]
    if not effective_transcripts and "transcript_capture" in fm:
        ln, raw_tc = fm["transcript_capture"]
        if _is_placeholder_value(raw_tc):
            findings.append(
                Finding("PLACEHOLDER_POINTER", "error", ln, "placeholder transcript_capture in frontmatter", raw_tc)
            )
        else:
            resolved_tc, tc_err = _resolve_local_path(raw_tc, handoff_dir=h_dir, repo_root=r_root)
            if tc_err:
                findings.append(Finding("UNSAFE_POINTER", "error", ln, f"transcript_capture: {tc_err}", raw_tc))
            elif resolved_tc is None:
                findings.append(
                    Finding("DEAD_POINTER", "error", ln, f"frontmatter transcript_capture does not exist: {raw_tc}", raw_tc)
                )
            else:
                effective_transcripts.append(resolved_tc)

    # Load transcripts with speaker attribution tracking
    full_norm_parts: List[str] = []
    operator_norm_parts: List[str] = []
    has_speaker_attribution = False
    total_transcript_chars = 0
    total_transcript_updates = 0
    for tp in effective_transcripts:
        t_full, t_user_turns, t_has_attr, t_updates = _load_transcript_source(tp)
        total_transcript_chars += len(t_full)
        total_transcript_updates += t_updates
        full_norm_parts.append(_normalize_quote_text(t_full))
        if t_has_attr:
            has_speaker_attribution = True
            operator_norm_parts.extend(_normalize_quote_text(u) for u in t_user_turns if u.strip())

    full_corpus = "\n".join(full_norm_parts)
    operator_corpus = "\n".join(operator_norm_parts)
    has_substantial_transcript = bool(effective_transcripts) and (
        total_transcript_updates >= SUBSTANTIAL_TRANSCRIPT_UPDATES
        or total_transcript_chars >= SUBSTANTIAL_TRANSCRIPT_CHARS
    )

    # 2. Shared CommonMark fence classification across body lines
    classified_all = _classify_lines(lines)
    body_classified = [row for row in classified_all if row[0] > body_start]

    sections: Dict[str, Tuple[int, List[Tuple[int, str, str]]]] = {}
    current_sec: Optional[str] = None
    for lineno, line, kind in body_classified:
        if kind == "prose":
            hm = _HEADING_RE.match(line)
            if hm:
                current_sec = hm.group(1).strip()
                sections.setdefault(current_sec, (lineno, []))
                continue
        if current_sec is not None:
            sections[current_sec][1].append((lineno, line, kind))

    # Section completeness & heuristic false-empty check (excluding fence delimiters!)
    if require_sections:
        for req_sec in REQUIRED_SECTIONS:
            if req_sec not in sections:
                findings.append(Finding("MISSING_SECTION", "error", 1, f"missing required section: ## {req_sec}"))
                continue
            sec_ln, sec_rows = sections[req_sec]
            meaningful = [
                ln.strip()
                for _, ln, kind in sec_rows
                if kind != "fence_delim"
                and ln.strip()
                and not re.fullmatch(r"[-*+]\s*(?:\[[ xX]\])?", ln.strip())
            ]
            if not meaningful or all(_is_placeholder_value(x.lstrip("-*+ ").strip()) for x in meaningful):
                findings.append(
                    Finding("EMPTY_SECTION", "error", sec_ln, f"section ## {req_sec} is empty or placeholder-only")
                )

    if has_substantial_transcript:
        for sec_name, (sec_ln, sec_rows) in sections.items():
            if sec_name not in SUBSTANTIVE_NON_EMPTY_WITH_TRANSCRIPT:
                continue
            prose_only = [ln.strip().lstrip("-*+ ").strip() for _, ln, kind in sec_rows if kind == "prose" and ln.strip()]
            code_only = [ln.strip() for _, ln, kind in sec_rows if kind == "code" and ln.strip()]
            if prose_only and not code_only and all(_FALSE_EMPTY_BODY_RE.fullmatch(x) for x in prose_only):
                findings.append(
                    Finding(
                        "FALSE_EMPTY_SECTION",
                        "error",
                        sec_ln,
                        f"section ## {sec_name} claims empty/none despite substantial transcript "
                        f"({total_transcript_updates} updates, {total_transcript_chars} chars)",
                        prose_only[0][:120],
                    )
                )

    # 3. Scan prose lines for pointers, wikilinks, and quotes
    in_decisions = False
    checked_pointers = 0
    checked_quotes = 0
    own_stem = handoff_path.stem
    line_count_cache: Dict[Path, Optional[int]] = {}
    read_budget = {"used": 0}

    def count_lines_cached(path: Path) -> Optional[int]:
        if path in line_count_cache:
            return line_count_cache[path]
        remaining = MAX_TOTAL_TARGET_BYTES - read_budget["used"]
        if remaining <= 0:
            line_count_cache[path] = None
            return None
        try:
            data = _read_regular_file(path, max_bytes=min(MAX_TARGET_BYTES, remaining), label="pointer target")
        except VerifyInputError:
            line_count_cache[path] = None
            return None
        read_budget["used"] += len(data)
        cnt = 0 if not data else len(data.splitlines())
        line_count_cache[path] = cnt
        return cnt

    for lineno, line, kind in body_classified:
        if kind != "prose":
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            in_decisions = hm.group(1).strip().lower() == "decisions"
            continue

        # 3a. Markdown links `[label](target)`
        seen_spans: List[Tuple[int, int]] = []
        for s_idx, e_idx, _label, raw_target in _iter_markdown_links(line):
            seen_spans.append((s_idx, e_idx))
            snippet = line[s_idx:e_idx][:120]
            if _is_placeholder_pointer(raw_target):
                findings.append(
                    Finding("PLACEHOLDER_POINTER", "error", lineno, f"placeholder link target: {raw_target}", snippet)
                )
                continue
            unwrapped = raw_target[1:-1].strip() if raw_target.startswith("<") and raw_target.endswith(">") else raw_target
            if unwrapped.startswith("#") or unwrapped.startswith("mailto:") or unwrapped.startswith("conversation://"):
                continue
            if _REMOTE_SCHEME_RE.match(unwrapped) and not unwrapped.startswith("file://"):
                continue
            checked_pointers += 1
            _check_pointer_target(
                raw_target,
                lineno=lineno,
                snippet=snippet,
                handoff_dir=h_dir,
                repo_root=r_root,
                findings=findings,
                count_lines_fn=count_lines_cached,
            )

        # 3b. Bare `file://` URLs not already inside a markdown link
        for m in _FILE_URL_RE.finditer(line):
            if any(s <= m.start() and m.end() <= e for s, e in seen_spans):
                continue
            raw_target = m.group(0).rstrip(".,;:")
            if _is_placeholder_pointer(raw_target):
                findings.append(
                    Finding("PLACEHOLDER_POINTER", "error", lineno, f"placeholder file URL: {raw_target}", raw_target[:120])
                )
                continue
            checked_pointers += 1
            _check_pointer_target(
                raw_target,
                lineno=lineno,
                snippet=raw_target[:120],
                handoff_dir=h_dir,
                repo_root=r_root,
                findings=findings,
                count_lines_fn=count_lines_cached,
            )

        # 3c. Wikilinks `[[HANDOFF_...]]` (reject symlinks via lstat)
        for m in _WIKILINK_RE.finditer(line):
            stem = m.group(1).strip()
            if _is_placeholder_value(stem):
                findings.append(
                    Finding("PLACEHOLDER_POINTER", "error", lineno, f"placeholder wikilink: {m.group(0)}", m.group(0))
                )
                continue
            if stem.startswith("HANDOFF_"):
                checked_pointers += 1
                if stem != own_stem:
                    wiki_target = h_dir / f"{stem}.md"
                    try:
                        wst = os.lstat(os.fspath(wiki_target))
                    except OSError:
                        findings.append(
                            Finding(
                                "DEAD_WIKILINK",
                                "error",
                                lineno,
                                f"handoff wikilink [[{stem}]] not found in {h_dir}",
                                m.group(0),
                            )
                        )
                    else:
                        if stat.S_ISLNK(wst.st_mode) or not stat.S_ISREG(wst.st_mode):
                            findings.append(
                                Finding(
                                    "UNSAFE_POINTER",
                                    "error",
                                    lineno,
                                    f"handoff wikilink [[{stem}]] points to symlink or non-regular file",
                                    m.group(0),
                                )
                            )

        # 3d. Optional `--strict-paths` check on backticked file paths
        if strict_paths:
            for m in _BACKTICK_PATH_RE.finditer(line):
                tok = m.group(1).strip()
                if " " in tok or tok.startswith("-") or _REMOTE_SCHEME_RE.match(tok):
                    continue
                if "/" not in tok:
                    continue
                path_part, _, _, _ = _strip_target_and_range(tok)
                if not _PATH_EXT_RE.search(path_part):
                    continue
                if _is_placeholder_pointer(tok):
                    findings.append(
                        Finding("PLACEHOLDER_POINTER", "error", lineno, f"placeholder path: {tok}", tok[:120])
                    )
                    continue
                checked_pointers += 1
                _check_pointer_target(
                    tok,
                    lineno=lineno,
                    snippet=tok[:120],
                    handoff_dir=h_dir,
                    repo_root=r_root,
                    findings=findings,
                    count_lines_fn=count_lines_cached,
                )

        # 4. Operator ruling & transcript quote verification
        rm = _RULING_LINE_RE.match(line)
        if rm and (in_decisions or "[ruling]" in line.lower()):
            raw_ruling_q = _extract_ruling_quote(rm.group(1))
            if raw_ruling_q is None or len(_normalize_quote_text(raw_ruling_q)) < MIN_RULING_QUOTE_CHARS:
                findings.append(
                    Finding(
                        "MALFORMED_RULING_QUOTE",
                        "error",
                        lineno,
                        "[ruling] entry must contain a quoted operator excerpt (>= 4 chars)",
                        line.strip()[:120],
                    )
                )
            else:
                norm_q = _normalize_quote_text(raw_ruling_q)
                checked_quotes += 1
                if not effective_transcripts:
                    if not allow_unverified_rulings:
                        findings.append(
                            Finding(
                                "UNVERIFIED_RULING_NO_TRANSCRIPT",
                                "error",
                                lineno,
                                "handoff contains [ruling] quote but no --transcript dump was provided to verify it",
                                norm_q[:120],
                            )
                        )
                elif not has_speaker_attribution:
                    findings.append(
                        Finding(
                            "UNVERIFIED_ATTRIBUTION",
                            "error",
                            lineno,
                            "supplied transcript lacks speaker attribution ([User]/role=user) to verify operator [ruling]",
                            norm_q[:120],
                        )
                    )
                elif not _matches_with_word_boundaries(norm_q, operator_corpus):
                    findings.append(
                        Finding(
                            "UNVERIFIED_QUOTE",
                            "error",
                            lineno,
                            "[ruling] quote does not appear verbatim in operator/user turns of transcript dump(s)",
                            norm_q[:120],
                        )
                    )
        elif effective_transcripts and line.lstrip().startswith(">"):
            block_quotes: List[str] = []
            em = _EXPLICIT_QUOTE_BLOCK_RE.match(line)
            if em:
                q_body = em.group(1).strip().strip('"“”')
                if len(q_body) >= MIN_QUOTE_CHARS:
                    block_quotes.append(q_body)
            else:
                block_quotes.extend(qm.group(1) for qm in _DOUBLE_QUOTE_RE.finditer(line))
            for raw_q in block_quotes:
                norm_q = _normalize_quote_text(raw_q)
                if len(norm_q) < MIN_QUOTE_CHARS:
                    continue
                checked_quotes += 1
                if not _matches_with_word_boundaries(norm_q, full_corpus):
                    findings.append(
                        Finding(
                            "UNVERIFIED_QUOTE",
                            "error",
                            lineno,
                            "quoted blockquote does not appear verbatim in supplied transcript dump(s)",
                            norm_q[:120],
                        )
                    )

    return {
        "ok": len(findings) == 0,
        "handoff": str(handoff_path),
        "repo_root": str(r_root) if r_root is not None else None,
        "handoff_dir": str(h_dir),
        "transcripts": [str(p) for p in effective_transcripts],
        "has_speaker_attribution": has_speaker_attribution,
        "checks": {
            "frontmatter_keys": len(fm),
            "sections_found": len(sections),
            "pointers_checked": checked_pointers,
            "quotes_checked": checked_quotes,
        },
        "findings": [asdict(f) for f in findings],
    }


def _check_pointer_target(
    raw_target: str,
    *,
    lineno: int,
    snippet: str,
    handoff_dir: Path,
    repo_root: Optional[Path],
    findings: List[Finding],
    count_lines_fn: Any,
) -> None:
    path_str, start_ln, end_ln, syntax_err = _strip_target_and_range(raw_target)
    if syntax_err is not None:
        code = "INVALID_FILE_URI" if "URI authority" in syntax_err else "INVALID_LINE_RANGE"
        findings.append(Finding(code, "error", lineno, syntax_err, snippet))
        return
    resolved, unsafe_err = _resolve_local_path(path_str, handoff_dir=handoff_dir, repo_root=repo_root)
    if unsafe_err is not None:
        findings.append(Finding("UNSAFE_POINTER", "error", lineno, f"{unsafe_err}: {path_str}", snippet))
        return
    if resolved is None:
        findings.append(
            Finding("DEAD_POINTER", "error", lineno, f"local pointer target does not exist: {path_str}", snippet)
        )
        return
    if start_ln is not None:
        end_eff = start_ln if end_ln is None else end_ln
        if start_ln < 1 or end_eff < start_ln:
            findings.append(
                Finding(
                    "INVALID_LINE_RANGE",
                    "error",
                    lineno,
                    f"invalid line range {start_ln}-{end_eff} for {path_str}",
                    snippet,
                )
            )
            return
        if resolved.is_dir():
            findings.append(
                Finding(
                    "INVALID_LINE_RANGE",
                    "error",
                    lineno,
                    f"line range specified on directory target: {path_str}",
                    snippet,
                )
            )
            return
        total = count_lines_fn(resolved)
        if total is None:
            findings.append(
                Finding(
                    "INVALID_LINE_RANGE",
                    "error",
                    lineno,
                    f"cannot verify line range on non-regular, unreadable, or over-budget target: {path_str}",
                    snippet,
                )
            )
            return
        if end_eff > total:
            findings.append(
                Finding(
                    "INVALID_LINE_RANGE",
                    "error",
                    lineno,
                    f"line range {start_ln}-{end_eff} exceeds file length ({total} lines): {path_str}",
                    snippet,
                )
            )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ade-handoff-verify",
        description="Deterministically verify Tier 2 handoff pointers, sections, and transcript quotes.",
    )
    p.add_argument("handoff", type=Path, help="Path to the Tier 2 handoff markdown file")
    p.add_argument("--repo-root", type=Path, default=None, help="Repository root for resolving relative links")
    p.add_argument("--handoff-dir", type=Path, default=None, help="Directory for resolving [[HANDOFF_...]] wikilinks")
    p.add_argument(
        "--transcript",
        type=Path,
        action="append",
        default=[],
        help="Captured transcript file (ade-transcript-capture JSON, JSONL, or text); repeatable",
    )
    p.add_argument("--no-require-frontmatter", action="store_true", help="Do not require Tier 2 YAML frontmatter")
    p.add_argument("--no-require-sections", action="store_true", help="Do not enforce standard Tier 2 ## section names")
    p.add_argument(
        "--allow-unverified-rulings",
        action="store_true",
        help="Allow [ruling] quotes to pass without a --transcript dump (not recommended for Step 5)",
    )
    p.add_argument("--strict-paths", action="store_true", help="Also verify backticked path-like tokens")
    p.add_argument("--json", action="store_true", help="Emit structured JSON report")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        report = verify_handoff(
            args.handoff,
            repo_root=args.repo_root,
            handoff_dir=args.handoff_dir,
            transcript_paths=args.transcript,
            require_frontmatter=not args.no_require_frontmatter,
            require_sections=not args.no_require_sections,
            strict_paths=args.strict_paths,
            allow_unverified_rulings=args.allow_unverified_rulings,
        )
    except (VerifyInputError, OSError, ValueError) as exc:
        print(f"ade-handoff-verify: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        chk = report["checks"]
        status = "OK" if report["ok"] else f"FAIL ({len(report['findings'])} finding(s))"
        print(
            f"ade-handoff-verify: {status} — {report['handoff']} "
            f"(sections={chk['sections_found']}, pointers={chk['pointers_checked']}, quotes={chk['quotes_checked']})"
        )
        for f in report["findings"]:
            snip = f" [{f['snippet']}]" if f["snippet"] else ""
            print(f"  L{f['line']} {f['code']}: {f['message']}{snip}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
