#!/usr/bin/env python3
"""Starter template for deterministic, operator-runnable Python scripts (skills/operator-script).

Copy this file into your repository, rename it, and customize:
  1. SCRIPT_NAME, DEFAULT_REASON, and your preflight checks (`preflight_checks`).
  2. The deterministic work step (`execute`).
  3. The post-flight measurement step (`measure`) — always measure real runtime properties
     (expiry, file mode, live probe) rather than assuming exit 0 implies durability.

Secret invariant: secrets move `vault -> process memory -> vault` via `sudo-secretspec get`
(captured stdout, never echoed) and `sudo-secretspec set` (stdin only, never argv/file/log).

Exit codes:
  0  ok (preflight, execute, and post-flight measurement passed)
  2  usage or invalid input argument/file
  3  preflight failed (named cause + exact fix line printed)
  4  operator cancelled, denied, or timed out
  5  external operation or protocol exchange failed
  6  storing credential or persisting state failed
  7  post-flight verification / measurement failed
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, NoReturn, Sequence

try:
    import tomllib  # Python 3.11+ stdlib
except ModuleNotFoundError:  # pragma: no cover - Python 3.9/3.10 fallback
    tomllib = None  # type: ignore[assignment]

SCRIPT_NAME = "operator-script-template"
DEFAULT_REASON = f"{SCRIPT_NAME}: operator-run workflow"
DEFAULT_TIMEOUT_SEC = 45

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_PREFLIGHT = 3
EXIT_CANCELLED = 4
EXIT_OPERATION = 5
EXIT_STORE = 6
EXIT_VERIFY = 7

_SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class StepError(RuntimeError):
    """Structured failure with a deterministic exit code and optional operator fix hint."""

    def __init__(self, code: int, message: str, *, fix: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


@dataclass(frozen=True)
class Measurement:
    """One verified post-flight fact (non-secret) and optional operator warning."""

    label: str
    value: str
    warning: str | None = None


def say(msg: str) -> None:
    print(msg, flush=True)


def die(code: int, msg: str, *, fix: str | None = None) -> NoReturn:
    print(f"{SCRIPT_NAME}: {msg}", file=sys.stderr, flush=True)
    if fix:
        print(f"  fix: {fix}", file=sys.stderr, flush=True)
    sys.exit(code)


def sha8(value: str) -> str:
    """Return a short non-secret SHA-256 fingerprint prefix (8 lowercase hex chars)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def _validate_secret_name(name: str) -> str:
    if not isinstance(name, str) or not _SECRET_NAME_RE.fullmatch(name):
        raise StepError(EXIT_USAGE, f"invalid secret name (expected [A-Z][A-Z0-9_]{{1,127}}, got len={len(name) if isinstance(name, str) else 'non-str'})")
    return name


def validate_agent_id(agent_id: str) -> str:
    """Accept only canonical lowercase/standard UUID strings; reject options and whitespace."""
    if not isinstance(agent_id, str) or agent_id != agent_id.strip() or agent_id.startswith("-"):
        raise StepError(EXIT_USAGE, f"invalid Paseo agent id: {agent_id!r}")
    try:
        parsed = uuid.UUID(agent_id)
    except ValueError as exc:
        raise StepError(EXIT_USAGE, f"invalid Paseo agent id (not a UUID): {agent_id!r}") from exc
    if str(parsed) != agent_id.lower():
        raise StepError(EXIT_USAGE, f"non-canonical Paseo agent id: {agent_id!r}")
    return str(parsed)


def ss_cmd(override: str | None = None) -> str:
    """Resolve the trusted sudo-secretspec binary (caller PATH / override is trusted input)."""
    candidates = (
        [override]
        if override
        else [
            shutil.which("sudo-secretspec"),
            "/usr/local/bin/sudo-secretspec",
            "/opt/homebrew/bin/sudo-secretspec",
            "/run/current-system/sw/bin/sudo-secretspec",
        ]
    )
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise StepError(
        EXIT_PREFLIGHT,
        "sudo-secretspec executable not found",
        fix="install sudo-secretspec or pass --secretspec-bin PATH",
    )


def _strip_single_trailing_newline(raw: bytes) -> bytes:
    """Strip at most one broker framing LF, preserving payload CR and whitespace."""
    if raw.endswith(b"\n"):
        return raw[:-1]
    return raw


def ss_get(
    name: str,
    reason: str,
    *,
    secretspec_bin: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> str:
    """Read one declared UTF-8 secret into memory (stdin /dev/null, stderr discarded, never echoed).

    `reason` and `secretspec_bin` are trusted non-secret inputs. Raises detached categorical
    StepError (no chained exception) so captured broker bytes never leak through __cause__/__context__.
    """
    _validate_secret_name(name)
    exe = ss_cmd(secretspec_bin)
    err_kind: str | None = None
    res: subprocess.CompletedProcess[bytes] | None = None
    try:
        res = subprocess.run(
            [exe, "get", name, "--reason", reason],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        err_kind = type(exc).__name__
    if err_kind is not None or res is None:
        raise StepError(
            EXIT_PREFLIGHT,
            f"failed to read {name} via sudo-secretspec ({err_kind or 'unknown'})",
            fix=f"verify sudo-secretspec health and that {name} is declared/set",
        )
    if res.returncode != 0:
        raise StepError(
            EXIT_PREFLIGHT,
            f"sudo-secretspec get {name} exited {res.returncode}",
            fix=f"declare and set {name} via sudo-secretspec add/set before re-running",
        )
    raw = _strip_single_trailing_newline(res.stdout or b"")
    decode_failed = False
    val = ""
    try:
        val = raw.decode("utf-8")
    except UnicodeDecodeError:
        decode_failed = True
    if decode_failed:
        raise StepError(
            EXIT_PREFLIGHT,
            f"{name} returned non-UTF-8 bytes from sudo-secretspec",
            fix=f"verify {name} is stored as valid UTF-8 text",
        )
    if not val:
        raise StepError(
            EXIT_PREFLIGHT,
            f"{name} is declared but empty in sudo-secretspec",
            fix=f"populate {name} via sudo-secretspec set {name} --reason ...",
        )
    return val


def _parse_declared_names_fallback(toml_text: str, profile: str) -> frozenset[str]:
    """Minimal profile-scoped TOML key extractor for Python 3.9/3.10 (when tomllib is absent)."""
    profile_header = f"profiles.{profile}"
    prefix = f"{profile_header}."
    in_profile = False
    multiline_delim: str | None = None
    found: set[str] = set()
    for raw_line in toml_text.splitlines():
        if multiline_delim is not None:
            if multiline_delim in raw_line and raw_line.count(multiline_delim) % 2 == 1:
                multiline_delim = None
            continue
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and not line.startswith("[["):
            section = line.split("#", 1)[0].strip()
            if not section.endswith("]"):
                raise ValueError("unclosed TOML table header")
            inner = section[1:-1].strip()
            in_profile = inner == profile_header
            if inner.startswith(prefix):
                sub = inner[len(prefix):]
                if _SECRET_NAME_RE.fullmatch(sub):
                    found.add(sub)
            continue
        if in_profile:
            m = re.match(r"^([A-Z][A-Z0-9_]*)\s*=", line)
            if m:
                found.add(m.group(1))
        for delim in ('"""', "'''"):
            if delim in line and line.count(delim) % 2 == 1:
                multiline_delim = delim
                break
    if multiline_delim is not None:
        raise ValueError("unterminated multiline TOML string")
    return frozenset(found)


def _parse_declared_names(toml_text: str, profile: str) -> frozenset[str]:
    """Extract exact declared secret names for `profile` from `export-declarations` TOML."""
    if tomllib is not None:
        doc = tomllib.loads(toml_text)
        profiles = doc.get("profiles")
        if not isinstance(profiles, dict):
            return frozenset()
        prof_table = profiles.get(profile)
        if not isinstance(prof_table, dict):
            return frozenset()
        return frozenset(k for k in prof_table.keys() if isinstance(k, str) and _SECRET_NAME_RE.fullmatch(k))
    return _parse_declared_names_fallback(toml_text, profile)


def ss_declared_names(
    reason: str,
    *,
    profile: str = "default",
    secretspec_bin: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> frozenset[str]:
    """Return the exact set of declared secret names for `profile` via `export-declarations` (names only).

    Match a declaration, never an error-message phrase: friendly prose changes across CLI
    versions, whereas `export-declarations` is structured data.
    """
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", profile):
        raise StepError(EXIT_USAGE, "invalid sudo-secretspec profile name")
    exe = ss_cmd(secretspec_bin)
    err_kind: str | None = None
    res: subprocess.CompletedProcess[bytes] | None = None
    try:
        res = subprocess.run(
            [exe, "export-declarations", "--reason", reason],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        err_kind = type(exc).__name__
    if err_kind is not None or res is None:
        raise StepError(
            EXIT_PREFLIGHT,
            f"failed to read vault declarations via sudo-secretspec ({err_kind or 'unknown'})",
            fix="verify sudo-secretspec health and broker connectivity",
        )
    if res.returncode != 0:
        raise StepError(
            EXIT_PREFLIGHT,
            f"sudo-secretspec export-declarations exited {res.returncode}",
            fix="verify sudo-secretspec health and declarations store",
        )
    parse_err: str | None = None
    names: frozenset[str] = frozenset()
    try:
        text = (res.stdout or b"").decode("utf-8")
        names = _parse_declared_names(text, profile)
    except (UnicodeDecodeError, ValueError) as exc:
        parse_err = type(exc).__name__
    if parse_err is not None:
        raise StepError(
            EXIT_PREFLIGHT,
            f"sudo-secretspec export-declarations returned unreadable TOML ({parse_err})",
            fix="verify sudo-secretspec declarations manifest syntax",
        )
    return names


def ss_assert_declared(
    name: str,
    reason: str,
    *,
    profile: str = "default",
    secretspec_bin: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> None:
    """Fail preflight (EXIT_PREFLIGHT) if `name` is not an exact declared entry in `profile`.

    Call this for every write target BEFORE spending any one-shot human interaction (e.g. an
    OAuth consent code). Exact set membership avoids both error-phrase drift and substring
    false positives (`MY_NAME` vs `MY_NAME_SUFFIX`).
    """
    _validate_secret_name(name)
    declared = ss_declared_names(reason, profile=profile, secretspec_bin=secretspec_bin, timeout=timeout)
    if name not in declared:
        raise StepError(
            EXIT_PREFLIGHT,
            f"{name} is not declared in sudo-secretspec profile {profile!r}",
            fix=f'sudo-secretspec add {name} --optional --description "..." --reason "..."',
        )


def ss_set(
    name: str,
    value: str,
    reason: str,
    *,
    secretspec_bin: str | None = None,
    dry_run: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> None:
    """Store one UTF-8 secret via stdin only (never argv, never temp file, never echoed).

    Rejects values with leading/trailing whitespace or embedded NULs because sudo-secretspec's
    piped `set` trims outer whitespace and would otherwise store an altered credential.
    """
    _validate_secret_name(name)
    if not isinstance(value, str) or not value:
        raise StepError(EXIT_STORE, f"refusing to store empty value for {name}")
    if value != value.strip() or "\x00" in value:
        raise StepError(
            EXIT_USAGE,
            f"refusing to store {name}: leading/trailing whitespace or NUL would not round-trip via piped sudo-secretspec set",
        )
    if dry_run:
        say(f"  [dry-run] vault: would store {name} ({len(value)} chars, sha8 {sha8(value)})")
        return
    exe = ss_cmd(secretspec_bin)
    err_kind: str | None = None
    res: subprocess.CompletedProcess[bytes] | None = None
    try:
        res = subprocess.run(
            [exe, "set", name, "--reason", reason],
            input=value.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        err_kind = type(exc).__name__
    if err_kind is not None or res is None:
        raise StepError(
            EXIT_STORE,
            f"storing {name} via sudo-secretspec failed ({err_kind or 'unknown'})",
        )
    if res.returncode != 0:
        raise StepError(
            EXIT_STORE,
            f"sudo-secretspec set {name} exited {res.returncode}",
            fix=f"ensure {name} is declared (`sudo-secretspec add {name} --optional ...`) and retry",
        )
    say(f"  vault: stored {name} ({len(value)} chars, sha8 {sha8(value)})")


def atomic_write_private(target: Path, content: str, *, mode: int = 0o600, dry_run: bool = False) -> None:
    """Atomically stage, fchmod(private mode), fsync, and replace a private file (trusted parent dir)."""
    if not isinstance(mode, int) or mode <= 0 or (mode & ~0o700) != 0:
        raise StepError(EXIT_USAGE, f"atomic_write_private requires an owner-only mode (<=0o700), got {oct(mode) if isinstance(mode, int) else mode!r}")
    enc_err: str | None = None
    encoded = b""
    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        enc_err = f"{type(exc).__name__}: {exc}"
    if enc_err is not None:
        raise StepError(EXIT_STORE, f"atomic write to {target} failed ({enc_err})")
    if dry_run:
        say(f"  [dry-run] would write {target} ({len(encoded)} bytes, mode {oct(mode)})")
        return
    fd = -1
    tmp_name: str | None = None
    replaced = False
    err_msg: str | None = None
    try:
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        replaced = True
    except OSError as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None and not replaced:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    if err_msg is not None:
        raise StepError(EXIT_STORE, f"atomic write to {target} failed ({err_msg})")


def notify_agent(
    agent_id: str | None,
    message: str,
    *,
    paseo_bin: str | None = None,
    dry_run: bool = False,
    timeout: int = 15,
) -> bool:
    """Send a boring non-secret summary (state, lengths, sha8 only) to the owning Paseo agent."""
    if not agent_id:
        return False
    canonical_id = validate_agent_id(agent_id)
    clean_msg = _CTRL_RE.sub(" ", message).strip()
    if not clean_msg or clean_msg.startswith("-"):
        clean_msg = f"{SCRIPT_NAME}: {clean_msg}"
    if dry_run:
        say(f"  [dry-run] notify {canonical_id}: {clean_msg}")
        return True
    exe = paseo_bin or shutil.which("paseo") or "/opt/homebrew/bin/paseo"
    if not (exe and os.path.isfile(exe) and os.access(exe, os.X_OK)):
        say(f"  warning: paseo CLI not found ({exe}); skipped notification to {canonical_id}")
        return False
    try:
        res = subprocess.run(
            [exe, "send", "--json", "--no-wait", "--", canonical_id, clean_msg],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        say(f"  warning: paseo send to {canonical_id} timed out or failed")
        return False
    # Paseo returns 0 (delivered) or 5 (accepted and queued for delivery).
    if res.returncode not in (0, 5):
        say(f"  warning: paseo send to {canonical_id} exited {res.returncode}")
        return False
    say(f"  notify: queued summary to {canonical_id}")
    return True


def run_preflight(checks: Sequence[tuple[str, Callable[[], None]]]) -> None:
    """Run named preflight checks in order; fail closed with EXIT_PREFLIGHT on the first error."""
    say("[1/3] Preflight")
    if sys.version_info < (3, 9):
        raise StepError(EXIT_PREFLIGHT, f"requires Python 3.9+, found {sys.version.split()[0]}")
    for label, fn in checks:
        fn()
        say(f"  ok: {label}")


def report_measurements(measurements: Sequence[Measurement]) -> None:
    """Print every measured post-flight property and surface warnings loudly."""
    say("[3/3] Post-flight measurement")
    for item in measurements:
        say(f"  measured {item.label}: {item.value}")
        if item.warning:
            say(f"  WARNING ({item.label}): {item.warning}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=SCRIPT_NAME,
        description="Deterministic operator-runnable script template (skills/operator-script).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview side effects without mutating state.")
    parser.add_argument(
        "--notify-agent",
        default=None,
        help="Optional Paseo agent UUID to notify with a non-secret summary on completion.",
    )
    parser.add_argument("--secretspec-bin", default=None, help="Override path to sudo-secretspec binary.")
    parser.add_argument("--paseo-bin", default=None, help="Override path to paseo CLI binary.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.notify_agent is not None:
            validate_agent_id(args.notify_agent)

        # 1. Preflight — replace with your script's concrete prerequisite checks.
        run_preflight(
            [
                ("python-version", lambda: None),
            ]
        )

        # 2. Execute — replace with your idempotent workflow steps.
        say("[2/3] Execute")
        if args.dry_run:
            say("  [dry-run] no-op template execution")
        else:
            say("  ok: template step complete")

        # 3. Measure — never assume exit 0 proves durability; report observed facts.
        measurements = [
            Measurement(label="mode", value="dry-run" if args.dry_run else "live"),
        ]
        report_measurements(measurements)

        summary = f"{SCRIPT_NAME}: ok ({', '.join(f'{m.label}={m.value}' for m in measurements)})"
        notify_agent(args.notify_agent, summary, paseo_bin=args.paseo_bin, dry_run=args.dry_run)
        say(f"VERDICT: {summary}")
        return EXIT_OK
    except StepError as exc:
        die(exc.code, str(exc), fix=exc.fix)
    except KeyboardInterrupt:
        die(EXIT_CANCELLED, "cancelled by operator (SIGINT)")


if __name__ == "__main__":
    raise SystemExit(main())
