"""Validate a project's rollout hook file (`.ade/rollout.toml`) for skills/rollout. Read-only.

It parses the file, checks it against schema 1 (docs/rollout.md) and prints the host order. It never runs a
check command, never contacts a host and never writes a file. Exit 0: valid. Exit 1: invalid (each problem
listed). Exit 2: no hook file, unreadable, not TOML, or a usage error. The core skill refuses to guess
project facts, so anything other than exit 0 stops a rollout.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

HOOK_REL = Path(".ade/rollout.toml")
SCHEMA = 1
PHASES = ("baseline", "drain", "preflight", "apply", "verify", "rollback", "post")
REQUIRED_PHASES = ("baseline", "drain", "verify", "rollback")
ROLES = ("remote", "local", "operator-mac")
ROLE_RANK = {"remote": 0, "local": 1, "operator-mac": 2}
ON_FAIL = ("hold", "rollback", "stop")
APPROVALS = ("fresh-dialog", "operator-message")
OVERRIDES = ("dialog", "operator-message", "none")
CONSOLE = ("all", "offline-hosts", "none")
KEY_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Shapes of real credentials. A hook file names sudo-secretspec keys only; a match is refused, never printed.
SECRET_SHAPES = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bops_[A-Za-z0-9]{20,}"),
)


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)


def _strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    """Every string in a parsed TOML value, with its dotted path."""
    if isinstance(value, str):
        return [(path, value)]
    if isinstance(value, dict):
        return [item for key, sub in value.items() for item in _strings(sub, f"{path}.{key}" if path else key)]
    if isinstance(value, list):
        return [item for index, sub in enumerate(value) for item in _strings(sub, f"{path}[{index}]")]
    return []


def _text(table: dict[str, Any], key: str, where: str, report: Report, *, required: bool = True) -> str | None:
    value = table.get(key)
    if value is None:
        if required:
            report.error(f"{where}: missing `{key}`")
        return None
    if not isinstance(value, str) or not value.strip():
        report.error(f"{where}: `{key}` must be a non-empty string")
        return None
    return value


def _choice(table: dict[str, Any], key: str, choices: tuple[str, ...], where: str, report: Report,
            default: Any = None) -> Any:
    value = table.get(key, default)
    if value not in choices:
        report.error(f"{where}: `{key}` must be one of {', '.join(choices)}")
        return None
    return value


def _string_list(table: dict[str, Any], key: str, where: str, report: Report) -> list[str]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        report.error(f"{where}: `{key}` must be a list of non-empty strings")
        return []
    return value


def check_hold(data: dict[str, Any], report: Report) -> None:
    hold = data.get("hold")
    if not isinstance(hold, dict):
        report.error("[hold]: missing; a rollout starts on hold and lists its lift conditions")
        return
    if not isinstance(hold.get("auto_lift"), bool):
        report.error("[hold]: `auto_lift` must be true or false")
    conditions = hold.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        report.error("[hold]: `conditions` must list at least one lift condition")
        return
    seen = set()
    for index, condition in enumerate(conditions):
        where = f"hold.conditions[{index}]"
        if not isinstance(condition, dict):
            report.error(f"{where}: must be a table")
            continue
        ident = _text(condition, "id", where, report)
        _text(condition, "describe", where, report)
        if ident in seen:
            report.error(f"{where}: duplicate id {ident!r}")
        seen.add(ident)


def check_quiet(data: dict[str, Any], report: Report) -> None:
    quiet = data.get("quiet")
    if not isinstance(quiet, dict):
        report.error("[quiet]: missing; every host needs an ade-tell-all-local quiet gate")
        return
    age = quiet.get("max_age_minutes")
    if not isinstance(age, int) or isinstance(age, bool) or not 1 <= age <= 60:
        report.error("[quiet]: `max_age_minutes` must be an integer from 1 to 60 (the receipt's time budget)")
    listing = _string_list(quiet, "listing", "[quiet]", report)
    if not listing:
        report.error("[quiet]: `listing` must give the agent-listing argv the gate uses")
    elif Path(listing[0]).name == "paseo" and "--background" not in listing:
        report.error("[quiet]: a `paseo ls` listing must pass --background, or background agents are missed")
    pass_line = _text(quiet, "pass_line", "[quiet]", report)
    override_line = _text(quiet, "override_line", "[quiet]", report)
    if pass_line and override_line and pass_line in override_line:
        report.error("[quiet]: `override_line` must not contain `pass_line`; an override is never a pass")
    _choice(quiet, "override", OVERRIDES, "[quiet]", report)
    check_quiet_allow(quiet, report)


ALLOW_FIELDS = ("id", "process", "parent", "unit", "ruling")


def check_quiet_allow(quiet: dict[str, Any], report: Report) -> None:
    """`[[quiet.allow]]`: narrow, per-project exceptions to the quiet gate, each backed by an operator ruling.

    Every field is an exact match: named hosts (never a platform or a wildcard), the exact process command,
    the exact parent in its chain, the service unit whose restart terminates it, and the conditions that must
    all hold. Anything that does not match every field still stops the host.
    """
    allows = quiet.get("allow", [])
    if not isinstance(allows, list):
        report.error("[quiet]: `allow` must be an array of tables ([[quiet.allow]])")
        return
    seen = set()
    for index, allow in enumerate(allows):
        where = f"quiet.allow[{index}]"
        if not isinstance(allow, dict):
            report.error(f"{where}: must be a table")
            continue
        values = {key: _text(allow, key, where, report) for key in ALLOW_FIELDS}
        if values["id"] in seen:
            report.error(f"{where}: duplicate id")
        seen.add(values["id"])
        if "platforms" in allow:
            report.error(f"{where}: name exact `hosts`; a platform-wide allow is a blanket exemption")
        hosts = _string_list(allow, "hosts", where, report)
        conditions = _string_list(allow, "conditions", where, report)
        if not hosts:
            report.error(f"{where}: `hosts` must name each host the ruling covers")
        if not conditions:
            report.error(f"{where}: `conditions` must list what must hold (for example idle, no agent id)")
        if allow.get("terminated_by_restart") is not True:
            report.error(f"{where}: `terminated_by_restart = true` is required; the ruling covers killing it")
        exact = [values[key] for key in ("process", "parent", "unit") if values[key]]
        for value in [*exact, *hosts]:
            if any(char in value for char in "*?[]") or value.strip().lower() in {"any", "all"}:
                report.error(f"{where}: wildcards are not allowed; every field is an exact match")
                break


def check_approvals(data: dict[str, Any], report: Report) -> str | None:
    approvals = data.get("approvals")
    if not isinstance(approvals, dict):
        report.error("[approvals]: missing")
        return None
    _choice(approvals, "apply", APPROVALS, "[approvals]", report)
    console = _choice(approvals, "console_confirmation", CONSOLE, "[approvals]", report)
    for key in _string_list(approvals, "secrets", "[approvals]", report):
        if not KEY_NAME.match(key):
            report.error("[approvals]: `secrets` lists sudo-secretspec key names only (UPPER_SNAKE_CASE)")
            break
    return console


def check_hosts(data: dict[str, Any], report: Report, console: str | None) -> list[dict[str, Any]]:
    hosts = data.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        report.error("[[hosts]]: at least one host is required")
        return []
    valid, names, orders = [], set(), set()
    for index, host in enumerate(hosts):
        where = f"hosts[{index}]"
        if not isinstance(host, dict):
            report.error(f"{where}: must be a table")
            continue
        name = _text(host, "name", where, report)
        where = f"host {name!r}" if name else where
        _text(host, "platform", where, report)
        role = _choice(host, "role", ROLES, where, report)
        order = host.get("order")
        if not isinstance(order, int) or isinstance(order, bool):
            report.error(f"{where}: `order` must be an integer")
            order = None
        if name in names:
            report.error(f"{where}: duplicate host name")
        if order in orders:
            report.error(f"{where}: duplicate order {order}")
        names.add(name)
        orders.add(order)
        skip = host.get("skip")
        if skip is not None and (not isinstance(skip, str) or not skip.strip()):
            report.error(f"{where}: `skip` must be a non-empty reason")
        offline = host.get("offline_window", False)
        if not isinstance(offline, bool):
            report.error(f"{where}: `offline_window` must be true or false")
        _text(host, "run_base", where, report, required=False)
        service = _text(host, "service", where, report, required=False)
        kill_mode = _text(host, "kill_mode", where, report, required=False)
        if service and not kill_mode and not skip:
            report.error(f"{where}: `service` needs `kill_mode`; state what a restart of the unit terminates")
        if "quiet_override" in host:
            _choice(host, "quiet_override", OVERRIDES, where, report)
        if not skip:
            _text(host, "data_root", where, report)
            _text(host, "rollback_copy", where, report)
            check_readiness(host.get("readiness"), where, report)
            if offline:
                _text(host, "offline_recovery", where, report)
                if console == "none":
                    report.error(f"{where}: an offline window needs operator console confirmation")
        if name and role and order is not None:
            valid.append({"name": name, "role": role, "order": order, "skip": skip, "offline": offline is True,
                          "platform": host.get("platform"), "service": service})
    return valid


NOT_READINESS = re.compile(r"(^|[\s;&|(])(sleep|nc|ncat|netcat)\s|lsof\s+-i|\bss\s+-[a-z]*l")


def check_readiness(readiness: Any, where: str, report: Report) -> None:
    """`readiness`: how post-install and post-rollback verification knows the service is ready.

    The service's own publication (a supervisor ready log line, a status command or endpoint that answers only
    when ready), polled up to `timeout_s`; never a listening port or a fixed sleep. Only a timeout past the
    bound is a failed check.
    """
    if not isinstance(readiness, dict):
        report.error(f"{where}: `readiness` is required: the service's own ready signal and `timeout_s`")
        return
    timeout = readiness.get("timeout_s")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 1800:
        report.error(f"{where}: readiness `timeout_s` must be an integer from 1 to 1800")
    run = _text(readiness, "run", f"{where} readiness", report, required=False)
    log = _text(readiness, "log", f"{where} readiness", report, required=False)
    pattern = _text(readiness, "log_pattern", f"{where} readiness", report, required=False)
    if bool(log) != bool(pattern):
        report.error(f"{where}: readiness `log` and `log_pattern` go together")
    if not run and not (log and pattern):
        report.error(f"{where}: readiness needs `run` (answers only when ready) or `log` + `log_pattern`")
    if run and NOT_READINESS.search(run):
        report.error(f"{where}: readiness `run` must be the service's own ready signal, not a port probe or sleep")


def check_order(data: dict[str, Any], hosts: list[dict[str, Any]], report: Report) -> list[str]:
    live = sorted((h for h in hosts if not h["skip"]), key=lambda h: h["order"])
    if sum(h["role"] == "operator-mac" for h in live) > 1:
        report.error("[[hosts]]: at most one host is the operator's own Mac (role operator-mac)")
    exception = (data.get("order") or {}).get("exception") if isinstance(data.get("order"), dict) else None
    for before, after in zip(live[:-1], live[1:], strict=True):
        if ROLE_RANK[before["role"]] > ROLE_RANK[after["role"]]:
            message = (f"host order: {before['name']} ({before['role']}) runs before {after['name']} "
                       f"({after['role']}); remote hosts first, the operator's own Mac last")
            if isinstance(exception, str) and exception.strip():
                report.warn(f"{message} (allowed by [order] exception)")
            else:
                report.error(message)
    return [h["name"] for h in live]


def _targets(check: dict[str, Any], hosts: list[dict[str, Any]], where: str, report: Report) -> list[dict[str, Any]]:
    names = check.get("hosts")
    platforms = check.get("platforms")
    if names is not None and platforms is not None:
        report.error(f"{where}: give `hosts` or `platforms`, not both")
        return []
    if names is None and platforms is None:
        report.error(f"{where}: `hosts` or `platforms` must say which hosts it covers")
        return []
    key, wanted = ("name", names) if names is not None else ("platform", platforms)
    if not isinstance(wanted, list) or not wanted or not all(isinstance(item, str) for item in wanted):
        report.error(f"{where}: `{'hosts' if key == 'name' else 'platforms'}` must be a non-empty list of strings")
        return []
    targets = [h for h in hosts if h[key] in wanted]
    for item in wanted:
        if not any(h[key] == item for h in hosts):
            report.error(f"{where}: no host has {key} {item!r}")
    return targets


def check_checks(data: dict[str, Any], hosts: list[dict[str, Any]], report: Report) -> None:
    checks = data.get("checks")
    if not isinstance(checks, list) or not checks:
        report.error("[[checks]]: at least one check is required")
        checks = []
    covered: dict[str, set[str]] = {h["name"]: set() for h in hosts}
    seen = set()
    for index, check in enumerate(checks):
        where = f"checks[{index}]"
        if not isinstance(check, dict):
            report.error(f"{where}: must be a table")
            continue
        ident = _text(check, "id", where, report)
        where = f"check {ident!r}" if ident else where
        if ident in seen:
            report.error(f"{where}: duplicate id")
        seen.add(ident)
        phase = _choice(check, "phase", PHASES, where, report)
        _choice(check, "on_fail", ON_FAIL, where, report)
        if check.get("run") is None and check.get("describe") is None:
            report.error(f"{where}: needs `run` (a command) or `describe` (a manual step)")
        for key in ("run", "describe"):
            if key in check and (not isinstance(check[key], str) or not check[key].strip()):
                report.error(f"{where}: `{key}` must be a non-empty string")
        mutates = check.get("mutates", False)
        offline_only = check.get("offline_only", False)
        if not isinstance(mutates, bool) or not isinstance(offline_only, bool):
            report.error(f"{where}: `mutates` and `offline_only` must be true or false")
        if mutates is True:
            _choice(check, "approval", APPROVALS, where, report)
            if phase in ("baseline", "drain", "verify"):
                report.error(f"{where}: a {phase} check must be read-only (mutates = false)")
        targets = _targets(check, hosts, where, report)
        if offline_only is True:
            for host in targets:
                if not host["offline"] and not host["skip"]:
                    report.error(f"{where}: offline_only, but host {host['name']!r} has no offline window")
        if phase:
            for host in targets:
                covered[host["name"]].add(phase)
    for host in hosts:
        if host["skip"]:
            continue
        missing = [phase for phase in REQUIRED_PHASES if phase not in covered[host["name"]]]
        if missing:
            report.error(f"host {host['name']!r}: no {', '.join(missing)} check; the core refuses to guess them")


def validate(data: dict[str, Any]) -> tuple[Report, list[str]]:
    report = Report()
    if data.get("schema") != SCHEMA:
        report.error(f"`schema` must be {SCHEMA}")
    for key in ("project", "repo", "runbook"):
        _text(data, key, "top level", report)
    _text(data, "lessons", "top level", report, required=False)
    run = data.get("run")
    if not isinstance(run, dict):
        report.error("[run]: missing; `base` is the private directory every run is a direct child of")
    else:
        _text(run, "base", "[run]", report)
    for path, value in _strings(data):
        if any(shape.search(value) for shape in SECRET_SHAPES):
            report.error(f"{path}: looks like a credential; a hook file names sudo-secretspec keys only")
    check_hold(data, report)
    check_quiet(data, report)
    console = check_approvals(data, report)
    hosts = check_hosts(data, report, console)
    order = check_order(data, hosts, report)
    check_checks(data, hosts, report)
    quiet = data.get("quiet")
    allows = quiet.get("allow", []) if isinstance(quiet, dict) else []
    by_name = {h["name"]: h for h in hosts}
    for index, allow in enumerate(allows if isinstance(allows, list) else []):
        if not isinstance(allow, dict) or not isinstance(allow.get("hosts"), list):
            continue
        for name in allow["hosts"]:
            if name not in by_name:
                report.error(f"quiet.allow[{index}]: no host named {name!r}")
            elif by_name[name]["service"] != allow.get("unit"):
                report.error(f"quiet.allow[{index}]: host {name!r} has no service {allow.get('unit')!r}; "
                             "an allow covers only processes a restart of that unit terminates")
    return report, order


def load(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--repo", type=Path, help="project repository root (reads .ade/rollout.toml)")
    where.add_argument("--file", type=Path, help="an explicit hook file, e.g. a draft under skills/rollout/examples")
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    path = args.file if args.file is not None else (args.repo or Path.cwd()) / HOOK_REL
    result = {"file": str(path), "ok": False, "errors": [], "warnings": [], "order": []}
    try:
        data = load(path)
    except FileNotFoundError:
        result["errors"] = [f"no hook file at {path}; the rollout core refuses to guess project facts"]
        code = 2
    except (OSError, tomllib.TOMLDecodeError) as exc:
        result["errors"] = [f"cannot read {path} as TOML: {exc.__class__.__name__}"]
        code = 2
    else:
        report, order = validate(data)
        result.update(ok=not report.errors, errors=report.errors, warnings=report.warnings, order=order)
        code = 0 if not report.errors else 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for message in result["errors"]:
            print(f"ERROR {message}", file=sys.stderr)
        for message in result["warnings"]:
            print(f"WARN {message}", file=sys.stderr)
        if code == 0:
            print(f"OK {path}: host order {' -> '.join(result['order'])}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
