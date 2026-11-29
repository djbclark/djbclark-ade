#!/usr/bin/env python3
"""Deterministic verifier for Tier 2 handoff pointers, sections, and transcript quotes.

Checks a Tier 2 handoff document (`HANDOFF_*.md`) without calling any LLM:
1. Frontmatter completeness and placeholder rejection.
2. Required sections present and non-empty / non-placeholder (and flags false
   empty substantive sections when a non-empty transcript dump is supplied).
3. Local markdown links, `file://` URLs, optional backticked paths, `#Lstart-Lend`
   / `:start-end` line ranges, and `[[HANDOFF_...]]` wikilinks all resolve cleanly.
4. Quoted `[ruling]` spans and quoted blockquotes appear verbatim (whitespace-
   and curly-quote-normalized) in the supplied transcript dump(s).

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
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

MAX_HANDOFF_BYTES = 4 * 1024 * 1024
MAX_TARGET_BYTES = 8 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 16 * 1024 * 1024
MIN_QUOTE_CHARS = 12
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
    r"^(?:tbd|todo|fixme|placeholder|xxx+|\.\.\.|…|<[^>\n]{1,80}>|\[(?:link|path|tbd|todo|fill[^\]]*)\])$",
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
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)\n]+)\)")
_FILE_URL_RE = re.compile(r"\bfile://[^\s<>)\"']+")
_WIKILINK_RE = re.compile(r"\[\[([^\]\n|]+)(?:\|[^\]\n]*)?\]\]")
_BACKTICK_PATH_RE = re.compile(r"`([^`\n]+)`")
_RULING_LINE_RE = re.compile(r"^\s*-\s*\[ruling\]\s+(.*)$", re.IGNORECASE)
_DOUBLE_QUOTE_RE = re.compile(r'["“]([^"”\n]{12,})["”]')
_EXPLICIT_QUOTE_BLOCK_RE = re.compile(r"^\s*>\s*(?:quote|verbatim)\s*:\s*(.+)$", re.IGNORECASE)
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_ANCHOR_LINE_RE = re.compile(r"^#L(\d+)(?:-L?(\d+))?$")
_COLON_LINE_RE = re.compile(r":(\d+)(?:-(\d+))?$")
_REMOTE_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_PATH_EXT_RE = re.compile(r"\.(?:py|md|toml|yaml|yml|json|sh|js|mjs|ts|tsx|go|rs|swift|c|h|txt|ini|cfg)$", re.IGNORECASE)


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
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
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


def _load_transcript_source(path: Path) -> Tuple[str, int]:
    """Return `(text, update_count_hint)` from a capture JSON, JSONL, or plain text dump."""
    raw = _read_regular_file(path, max_bytes=MAX_TRANSCRIPT_BYTES, label="transcript")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyInputError(f"transcript is not valid UTF-8: {path}") from exc

    stripped = text.lstrip()
    if path.suffix.lower() == ".json" or (stripped.startswith("{") and stripped.rstrip().endswith("}")):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("content"), str):
            uc = obj.get("update_count")
            count = uc if isinstance(uc, int) and not isinstance(uc, bool) and uc >= 0 else 0
            return obj["content"], count

    if path.suffix.lower() == ".jsonl":
        parts: List[str] = []
        count = 0
        for line in text.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            try:
                rec = json.loads(line_s)
            except ValueError:
                parts.append(line_s)
                continue
            count += 1
            parts.extend(_extract_json_strings(rec))
        return "\n".join(parts), count

    return text, 0


def _extract_json_strings(obj: Any, *, depth: int = 0) -> List[str]:
    if depth > 12:
        return []
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        out: List[str] = []
        for item in obj:
            out.extend(_extract_json_strings(item, depth=depth + 1))
        return out
    if isinstance(obj, dict):
        out = []
        for v in obj.values():
            out.extend(_extract_json_strings(v, depth=depth + 1))
        return out
    return []


def _parse_frontmatter(lines: Sequence[str]) -> Tuple[Dict[str, Tuple[int, str]], int]:
    """Parse leading YAML frontmatter (`---` ... `---`). Returns `(fields, body_start_idx)`."""
    if not lines or lines[0].strip() != "---":
        return {}, 0
    fields: Dict[str, Tuple[int, str]] = {}
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return fields, idx + 1
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", lines[idx])
        if m:
            key = m.group(1)
            val = m.group(2).strip().strip('"').strip("'")
            fields[key] = (idx + 1, val)
    return {}, 0


def _is_placeholder_value(val: str) -> bool:
    s = val.strip()
    if not s:
        return True
    if _PLACEHOLDER_TOKEN_RE.fullmatch(s):
        return True
    if re.fullmatch(r"0{7,40}", s):
        return True
    return False


def _strip_target_and_range(raw_target: str) -> Tuple[str, Optional[int], Optional[int], bool]:
    """Split a pointer target into `(path_str, start_line, end_line, range_syntax_error)`."""
    target = raw_target.strip()
    if target.startswith("<") and target.endswith(">") and len(target) > 2:
        # Markdown angle-bracket URL `<path with spaces>`, NOT a placeholder like `<path>`
        inner = target[1:-1]
        if "/" in inner or inner.startswith("file://"):
            target = inner
    # Optional markdown title: `path "title"`
    if " " in target and not target.startswith("file://"):
        parts = target.split(None, 1)
        if len(parts) == 2 and parts[1].startswith(('"', "'")):
            target = parts[0]

    start: Optional[int] = None
    end: Optional[int] = None

    if target.startswith("file://"):
        parsed = urlparse(target)
        path_part = unquote(parsed.path)
        frag = f"#{parsed.fragment}" if parsed.fragment else ""
        if frag:
            m = _ANCHOR_LINE_RE.fullmatch(frag)
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else start
        return path_part, start, end, False

    if "#" in target:
        path_part, frag = target.split("#", 1)
        m = _ANCHOR_LINE_RE.fullmatch(f"#{frag}")
        if m:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else start
        return unquote(path_part), start, end, False

    m_col = _COLON_LINE_RE.search(target)
    if m_col:
        path_part = target[: m_col.start()]
        start = int(m_col.group(1))
        end = int(m_col.group(2)) if m_col.group(2) else start
        return path_part, start, end, False

    return unquote(target), None, None, False


def _is_placeholder_pointer(raw_target: str) -> bool:
    t = raw_target.strip()
    if not t:
        return True
    if _PLACEHOLDER_TOKEN_RE.fullmatch(t):
        return True
    if t.startswith("<") and t.endswith(">") and "/" not in t and not t.startswith("<file://"):
        return True
    if _PLACEHOLDER_PATH_RE.search(t):
        return True
    if "<" in t and ">" in t and re.search(r"<[A-Za-z0-9_.-]+>", t):
        return True
    return False


def _resolve_local_path(
    path_str: str,
    *,
    handoff_dir: Path,
    repo_root: Optional[Path],
) -> Optional[Path]:
    if not path_str:
        return None
    expanded = os.path.expanduser(path_str)
    p = Path(expanded)
    if p.is_absolute():
        return p if p.exists() else None
    candidates: List[Path] = []
    if repo_root is not None:
        candidates.append(repo_root / p)
    candidates.append(handoff_dir / p)
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def _count_file_lines(path: Path) -> Optional[int]:
    try:
        raw = _read_regular_file(path, max_bytes=MAX_TARGET_BYTES, label="pointer target")
    except VerifyInputError:
        return None
    if not raw:
        return 0
    return len(raw.splitlines())


def _split_non_fenced_lines(lines: Sequence[str]) -> List[Tuple[int, str]]:
    """Return `(1-based-lineno, line)` for all lines outside fenced code blocks."""
    out: List[Tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, start=1):
        m = _FENCE_RE.match(line)
        if m:
            token = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = token[0]
                fence_len = len(token)
                continue
            if token[0] == fence_char and len(token) >= fence_len and line.strip() == token:
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue
        if not in_fence:
            out.append((idx, line))
    return out


def verify_handoff(
    handoff_path: Path,
    *,
    repo_root: Optional[Path] = None,
    handoff_dir: Optional[Path] = None,
    transcript_paths: Sequence[Path] = (),
    require_sections: bool = True,
    strict_paths: bool = False,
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

    # 1. Frontmatter checks
    fm, body_start = _parse_frontmatter(lines)
    if fm:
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
            resolved_tc = _resolve_local_path(raw_tc, handoff_dir=h_dir, repo_root=r_root)
            if resolved_tc is None:
                findings.append(
                    Finding("DEAD_POINTER", "error", ln, f"frontmatter transcript_capture does not exist: {raw_tc}", raw_tc)
                )
            else:
                effective_transcripts.append(resolved_tc)

    # Load transcripts
    transcript_norm_parts: List[str] = []
    total_transcript_chars = 0
    total_transcript_updates = 0
    for tp in effective_transcripts:
        t_text, t_updates = _load_transcript_source(tp)
        total_transcript_chars += len(t_text)
        total_transcript_updates += t_updates
        transcript_norm_parts.append(_normalize_quote_text(t_text))
    transcript_corpus = "\n".join(transcript_norm_parts)
    has_substantial_transcript = (
        bool(effective_transcripts)
        and (
            total_transcript_updates >= SUBSTANTIAL_TRANSCRIPT_UPDATES
            or total_transcript_chars >= SUBSTANTIAL_TRANSCRIPT_CHARS
        )
    )

    body_lines = lines[body_start:]
    # Track sections across ALL lines (including fenced code inside Quick Start!)
    sections: Dict[str, Tuple[int, List[str]]] = {}
    current_sec: Optional[str] = None
    in_fence = False
    fence_char = ""
    fence_len = 0
    for offset, line in enumerate(body_lines):
        lineno = body_start + offset + 1
        fm_m = _FENCE_RE.match(line)
        if fm_m:
            tok = fm_m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = tok[0]
                fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len and line.strip() == tok:
                in_fence = False
                fence_char = ""
                fence_len = 0
        if not in_fence:
            hm = _HEADING_RE.match(line)
            if hm:
                current_sec = hm.group(1).strip()
                sections.setdefault(current_sec, (lineno, []))
                continue
        if current_sec is not None:
            sections[current_sec][1].append(line)

    # 2. Section completeness & false-empty checks
    if require_sections:
        for req_sec in REQUIRED_SECTIONS:
            if req_sec not in sections:
                findings.append(Finding("MISSING_SECTION", "error", 1, f"missing required section: ## {req_sec}"))
                continue
            sec_ln, sec_body = sections[req_sec]
            meaningful = [
                ln.strip()
                for ln in sec_body
                if ln.strip() and not re.fullmatch(r"[-*+]\s*(?:\[[ xX]\])?", ln.strip())
            ]
            if not meaningful or all(_is_placeholder_value(x.lstrip("-*+ ").strip()) for x in meaningful):
                findings.append(
                    Finding("EMPTY_SECTION", "error", sec_ln, f"section ## {req_sec} is empty or placeholder-only")
                )

    if has_substantial_transcript:
        for sec_name, (sec_ln, sec_body) in sections.items():
            if sec_name not in SUBSTANTIVE_NON_EMPTY_WITH_TRANSCRIPT:
                continue
            meaningful = [ln.strip().lstrip("-*+ ").strip() for ln in sec_body if ln.strip()]
            if meaningful and all(_FALSE_EMPTY_BODY_RE.fullmatch(x) for x in meaningful):
                findings.append(
                    Finding(
                        "FALSE_EMPTY_SECTION",
                        "error",
                        sec_ln,
                        f"section ## {sec_name} claims empty/none despite substantial transcript "
                        f"({total_transcript_updates} updates, {total_transcript_chars} chars)",
                        meaningful[0][:120],
                    )
                )

    # 3. Scan non-fenced prose lines for pointers, wikilinks, and quotes
    prose_lines = _split_non_fenced_lines(lines)
    in_decisions = False
    checked_pointers = 0
    checked_quotes = 0
    own_stem = handoff_path.stem

    for lineno, line in prose_lines:
        if lineno <= body_start:
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            in_decisions = hm.group(1).strip().lower() == "decisions"
            continue

        # 3a. Markdown links `[label](target)`
        seen_spans: List[Tuple[int, int]] = []
        for m in _MD_LINK_RE.finditer(line):
            seen_spans.append(m.span())
            raw_target = m.group(2).strip()
            if _is_placeholder_pointer(raw_target):
                findings.append(
                    Finding("PLACEHOLDER_POINTER", "error", lineno, f"placeholder link target: {raw_target}", m.group(0)[:120])
                )
                continue
            if raw_target.startswith("#") or raw_target.startswith("mailto:") or raw_target.startswith("conversation://"):
                continue
            if _REMOTE_SCHEME_RE.match(raw_target) and not raw_target.startswith("file://"):
                continue
            checked_pointers += 1
            _check_pointer_target(
                raw_target, lineno=lineno, snippet=m.group(0)[:120], handoff_dir=h_dir, repo_root=r_root, findings=findings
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
                raw_target, lineno=lineno, snippet=raw_target[:120], handoff_dir=h_dir, repo_root=r_root, findings=findings
            )

        # 3c. Wikilinks `[[HANDOFF_...]]`
        for m in _WIKILINK_RE.finditer(line):
            stem = m.group(1).strip()
            if _is_placeholder_value(stem):
                findings.append(
                    Finding("PLACEHOLDER_POINTER", "error", lineno, f"placeholder wikilink: {m.group(0)}", m.group(0))
                )
                continue
            if stem.startswith("HANDOFF_"):
                checked_pointers += 1
                if stem != own_stem and not (h_dir / f"{stem}.md").is_file():
                    findings.append(
                        Finding(
                            "DEAD_WIKILINK",
                            "error",
                            lineno,
                            f"handoff wikilink [[{stem}]] not found in {h_dir}",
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
                    tok, lineno=lineno, snippet=tok[:120], handoff_dir=h_dir, repo_root=r_root, findings=findings
                )

        # 4. Transcript quote verification
        if effective_transcripts:
            quotes_to_check: List[str] = []
            rm = _RULING_LINE_RE.match(line)
            if rm and (in_decisions or "[ruling]" in line.lower()):
                quotes_to_check.extend(qm.group(1) for qm in _DOUBLE_QUOTE_RE.finditer(rm.group(1)))
            elif line.lstrip().startswith(">"):
                em = _EXPLICIT_QUOTE_BLOCK_RE.match(line)
                if em:
                    q_body = em.group(1).strip().strip('"“”')
                    if len(q_body) >= MIN_QUOTE_CHARS:
                        quotes_to_check.append(q_body)
                else:
                    quotes_to_check.extend(qm.group(1) for qm in _DOUBLE_QUOTE_RE.finditer(line))

            for raw_q in quotes_to_check:
                norm_q = _normalize_quote_text(raw_q)
                if len(norm_q) < MIN_QUOTE_CHARS:
                    continue
                checked_quotes += 1
                if norm_q not in transcript_corpus:
                    findings.append(
                        Finding(
                            "UNVERIFIED_QUOTE",
                            "error",
                            lineno,
                            "quoted text does not appear verbatim in supplied transcript dump(s)",
                            norm_q[:120],
                        )
                    )

    return {
        "ok": len(findings) == 0,
        "handoff": str(handoff_path),
        "repo_root": str(r_root) if r_root is not None else None,
        "handoff_dir": str(h_dir),
        "transcripts": [str(p) for p in effective_transcripts],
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
) -> None:
    path_str, start_ln, end_ln, _ = _strip_target_and_range(raw_target)
    resolved = _resolve_local_path(path_str, handoff_dir=handoff_dir, repo_root=repo_root)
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
        total = _count_file_lines(resolved)
        if total is None:
            findings.append(
                Finding(
                    "INVALID_LINE_RANGE",
                    "error",
                    lineno,
                    f"cannot verify line range on non-regular or unreadable target: {path_str}",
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
    p.add_argument("--no-require-sections", action="store_true", help="Do not enforce standard Tier 2 ## section names")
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
            require_sections=not args.no_require_sections,
            strict_paths=args.strict_paths,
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
