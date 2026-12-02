#!/usr/bin/env -S python3 -I
"""ade_repo_preflight: read-only repo maintenance and security-posture checks (Issue #1152, docs/repo-preflight.md).

Used by `bin/ade-repo-preflight`. Two sources, either or both: a local checkout (`repo_dir`, offline) and the GitHub
API (`github`, through an injectable runner). READ-ONLY by construction: GitHub is reached only with `gh api <path>`
(`review_bots.make_gh` refuses any non-GET), git only with `ls-files` and `remote get-url`, and nothing is written,
pushed or configured. Everything read from a repository or from GitHub is untrusted data: it is matched, cleaned and
truncated before it is echoed, and never followed or executed. Stdlib only.

Severities: high | medium | low | info, plus `unknown` (a requested check could not be performed: never a pass).
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))   # `python -I` does not put the script's folder on the path
try:
    import review_bots as rb
finally:
    sys.path.pop(0)

TOOL = "ade-repo-preflight"
SEVERITIES = ("high", "medium", "low", "info", "unknown")
RANK = {"info": 0, "low": 1, "medium": 2, "high": 3}
PERMISSIONS = ("pull", "triage", "push", "maintain", "admin")
FILE_MAX = 1024 * 1024
TEXT_MAX = 160
MAX_FILES = 5000            # local files scanned
MAX_ITEMS = 30              # environments / workflow files fetched from GitHub (rule 26: budget API use)
TOOL_TIMEOUT = 120

SECURITY_PATHS = ("SECURITY.md", ".github/SECURITY.md", "docs/SECURITY.md")
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
WORKFLOW_DIR = ".github/workflows"
TEMPLATE_DIR = ".github/ISSUE_TEMPLATE"
RELEASE_RE = re.compile(r"(?i)(?<![A-Za-z])(?:release|publish|deploy|sign|dist|package)s?(?![A-Za-z])")

SHA40_PIN = re.compile(r"@[0-9a-f]{40}$")
DOCKER_PIN = re.compile(r"@sha256:[0-9a-f]{64}$")
KEY_RE = re.compile(r"""^(?P<lead>\s*(?:-\s+)*)(?P<q>["']?)(?P<key>[A-Za-z_][\w.-]*)(?P=q)\s*:(?:\s+(?P<value>.*))?$""")
FLOW_USES_RE = re.compile(r"""[{,]\s*["']?uses["']?\s*:\s*["']?([^\s"',}]+)""")
FLOW_RUN_RE = re.compile(r"""[{,]\s*["']?run["']?\s*:""")
EXPR_RE = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
UNTRUSTED_EXPR_RE = re.compile(
    r"""(?<![\w.-])(?:inputs\s*(?:\.|\[)"""
    r"""|github\s*(?:\.\s*(?:event|head_ref)(?![\w-])|\[\s*['"](?:event|head_ref)['"]\s*\]))"""
)
# Numeric/boolean/fixed-enum event metadata fields that cannot carry shell-injection payloads.
# Deliberately excludes `github.event.action` because `repository_dispatch` populates it with caller-supplied `event_type`.
SAFE_EVENT_EXPR_RE = re.compile(
    r"""^\s*github\.event\.(?:number|(?:pull_request|issue)\.(?:number|id|draft|merged|state)|(?:workflow_run|repository|release)\.id)\s*$"""
)
PIP_RE = re.compile(r"(?<![\w-])(?:pip3?|pip\s*3\.\d+)\s+(?:(?:--?[\w-]+(?:=\S+)?)\s+)*install(?![\w-])")
APT_RE = re.compile(r"(?<![\w-])apt(?:-get)?\s+(?:-\S+\s+)*install\s+(?P<args>[^;&|]*)")
HOSTED_RE = re.compile(r"\b(?:ubuntu|macos|windows)-(?:latest|\d)")
PVR_LINK_RE = re.compile(
    r"(?:github\.com/(?P<repo>[\w.-]+/[\w.-]+)/)?(?:\.\./)*/?security/advisories/new", re.IGNORECASE
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
FORK_EXCLUDED_RE = re.compile(
    r"(?i)\bforks?\b[^.\n]{0,80}\b(?:not (?:supported|covered|accepted|in scope)|out[ -]of[ -]scope|excluded|unsupported)"
    r"|\b(?:do not|don't|cannot|can't) (?:accept|handle|triage)[^.\n]{0,60}\bforks?\b"
)
DISPATCH_DOC_RE = re.compile(r"\bgh\s+workflow\s+run\s+[\"']?([\w./-]+\.ya?ml)")

# adb subcommands that act on ONE device (server-level ones such as `devices`, `connect`, `kill-server` need no target)
ADB_DEVICE_COMMANDS = (
    "attach|backup|bugreport|detach|disable-verity|emu|enable-verity|exec-in|exec-out|forward|get-devpath|get-serialno|"
    "get-state|install|install-multi-package|install-multiple|jdwp|logcat|pull|push|reboot|remount|restore|reverse|"
    "root|shell|sideload|sync|tcpip|uninstall|unroot|usb|wait-for-[\\w-]+"
)
ADB_SHELL_RE = re.compile(
    rf"""(?:^|[\s;&|(`{{/@])(?:adb|["']?\$\{{?ADB\}}?["']?)\s+(?P<opts>(?:-[HPL]\s+\S+\s+|-[ade]\s+)*)(?P<cmd>{ADB_DEVICE_COMMANDS})(?![\w-])"""
)
ADB_ARGV_RE = re.compile(rf"""[\[(]\s*["']adb["']\s*,\s*["'](?P<cmd>{ADB_DEVICE_COMMANDS})["']""")
ADB_RESOLVED_RE = re.compile(r"\bANDROID_SERIAL\b[\"'\]]*\s*(?::=|\?=|=(?!=)|:(?=\s)|:\?)")
SERIAL_RE = re.compile(r"^(?!-)[A-Za-z0-9._:()\[\]% -]{1,200}$")
ADB_CONFIG_FILE = ".adb-serial"


@dataclass(frozen=True)
class Finding:
    check: str
    severity: str
    message: str
    path: str | None = None
    line: int | None = None


class AdbTargetError(Exception):
    """No single, usable ADB target could be resolved (fail closed: never fall back to bare `adb`)."""


def safe(value: Any, limit: int = TEXT_MAX) -> str:
    """Untrusted text for output: control and format characters removed, whitespace collapsed, truncated."""
    return " ".join(rb.clean(str(value).replace("\n", " ").replace("\t", " ")).split())[:limit]


# ---------------------------------------------------------------- sources

def _git(repo_dir: Path, *args: str) -> str | None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        p = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(repo_dir), *args],
            check=False, capture_output=True, text=True, errors="replace", timeout=TOOL_TIMEOUT, env=env,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def slug_of_url(url: str | None) -> str | None:
    m = re.search(r"github\.com[:/]+([\w.-]+/[\w.-]+?)(?:\.git)?/?\s*$", url or "")
    return m.group(1) if m else None


class LocalTree:
    """Files of a local checkout. A path that resolves outside the checkout (symlink) is never read."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _inside(self, rel: str) -> Path | None:
        p = (self.root / rel).resolve()
        return p if p.is_relative_to(self.root) else None

    def read(self, rel: str) -> str | None:
        p = self._inside(rel)
        try:
            if p is None or not p.is_file() or p.stat().st_size > FILE_MAX:
                return None
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def list_dir(self, rel: str) -> list[str]:
        p = self._inside(rel)
        if p is None or not p.is_dir():
            return []
        return sorted(f"{rel}/{c.name}" for c in p.iterdir() if c.is_file())

    def files(self) -> list[str]:
        """Tracked and untracked-but-not-ignored files; a plain walk when the directory is not a git checkout."""
        out = _git(self.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if out is not None:
            return sorted({f for f in out.split("\0") if f})[:MAX_FILES]
        found: list[str] = []
        for base, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in {".git", "node_modules", ".venv", "target", "build"})
            found.extend(str((Path(base) / n).relative_to(self.root)) for n in sorted(names))
            if len(found) >= MAX_FILES:
                break
        return found[:MAX_FILES]


class Api:
    """GET-only GitHub reads. `get` returns (document, None) or (None, error text); an empty body (HTTP 204) is {}."""

    def __init__(self, gh: rb.GhRunner, repo: str) -> None:
        self.gh, self.repo = gh, repo

    def get(self, suffix: str = "", *, repo: str | None = None) -> tuple[Any, str | None]:
        path = f"repos/{repo or self.repo}{suffix}"
        try:
            out = self.gh("api", path)
            return (json.loads(out) if out.strip() else {}), None
        except rb.GhError as e:
            return None, safe(e, 300)
        except ValueError:
            return None, f"unparsable answer for {path}"

    def read(self, rel: str, *, repo: str | None = None) -> tuple[str | None, str | None]:
        """A file on the default branch: (text, None), (None, None) when absent, (None, error) otherwise."""
        doc, err = self.get(f"/contents/{quote(rel)}", repo=repo)
        if err:
            return None, (None if "HTTP 404" in err else err)
        if not isinstance(doc, dict) or doc.get("encoding") != "base64" or (doc.get("size") or 0) > FILE_MAX:
            return None, f"{rel}: not a readable base64 file"
        try:
            return base64.b64decode(doc.get("content") or "").decode("utf-8", "replace"), None
        except (binascii.Error, ValueError):
            return None, f"{rel}: undecodable content"


class GithubTree:
    """The few files the checks need, read from the default branch when no local checkout was given."""

    def __init__(self, api: Api, report: "Report") -> None:
        self.api, self.report = api, report

    def read(self, rel: str) -> str | None:
        text, err = self.api.read(rel)
        if err:
            self.report.add("github-read", "unknown", f"could not read {safe(rel)}: {err}")
        return text

    def list_dir(self, rel: str) -> list[str]:
        doc, err = self.api.get(f"/contents/{quote(rel)}")
        if err:
            if "HTTP 404" not in err:
                self.report.add("github-read", "unknown", f"could not list {rel}: {err}")
            return []
        names = [d.get("name") for d in doc if isinstance(d, dict) and d.get("type") == "file"] \
            if isinstance(doc, list) else []
        if len(names) > MAX_ITEMS:
            self.report.add("github-read", "unknown", f"{rel}: only the first {MAX_ITEMS} of {len(names)} files read")
        return sorted(f"{rel}/{n}" for n in names[:MAX_ITEMS] if isinstance(n, str) and "/" not in n)


class Report:
    def __init__(self) -> None:
        self.findings: list[Finding] = []
        self.facts: dict[str, Any] = {}

    def add(self, check: str, severity: str, message: str, path: str | None = None, line: int | None = None) -> None:
        self.findings.append(Finding(check, severity, message, safe(path) if path else None, line))

    def document(self, repo_dir: str | None, github: str | None) -> dict[str, Any]:
        order = {"high": 0, "medium": 1, "unknown": 2, "low": 3, "info": 4}
        found = sorted(self.findings, key=lambda f: (order[f.severity], f.check, f.path or "", f.line or 0))
        return {
            "tool": TOOL, "repo_dir": repo_dir, "github": github, "facts": self.facts,
            "findings": [asdict(f) for f in found],
            "summary": {s: sum(1 for f in found if f.severity == s) for s in SEVERITIES},
        }


# ---------------------------------------------------------------- GitHub: permissions, PVR, governance

def check_permissions(report: Report, meta: dict[str, Any], require: str | None) -> dict[str, bool]:
    raw = meta.get("permissions")
    if not isinstance(raw, dict):
        report.add("permissions", "unknown", "GitHub returned no `permissions` object (unauthenticated read?)")
        report.facts["permissions"] = None
        return {}
    perms = {k: raw.get(k) is True for k in PERMISSIONS}
    report.facts["permissions"] = perms
    if require and not perms[require]:
        report.add("permissions", "high", f"required `{require}` permission is not held on this repository")
    if not perms["push"]:
        report.add("permissions", "info", "no push permission: org membership does not imply write access")
    return perms


def check_pvr(report: Report, api: Api, meta: dict[str, Any]) -> bool | None:
    doc, err = api.get("/private-vulnerability-reporting")
    enabled = doc.get("enabled") if isinstance(doc, dict) else None
    if not isinstance(enabled, bool):
        if meta.get("private") is True:
            report.add("pvr", "info", "private repository: private vulnerability reporting applies to public ones")
        else:
            report.add("pvr", "unknown", f"could not read private vulnerability reporting: {err or 'unusable answer'}")
        enabled = None
    elif not enabled:
        report.add("pvr", "low", "private vulnerability reporting is disabled")
    report.facts["private_vulnerability_reporting"] = enabled
    return enabled


def check_dependabot(report: Report, api: Api, perms: Mapping[str, bool]) -> None:
    _, err = api.get("/vulnerability-alerts")
    if err is None:
        report.facts["dependabot_alerts"] = True
    elif "HTTP 404" in err and perms.get("admin"):
        report.facts["dependabot_alerts"] = False
        report.add("dependabot", "medium", "Dependabot alerts are disabled")
    else:
        report.facts["dependabot_alerts"] = None
        report.add("dependabot", "unknown", f"Dependabot alert status unreadable (needs admin): {err}")


def check_branch(report: Report, api: Api, meta: dict[str, Any], has_codeowners: bool) -> None:
    branch = meta.get("default_branch")
    if not isinstance(branch, str) or not branch:
        report.add("branch-protection", "unknown", "no default branch reported")
        return
    ref = quote(branch, safe="")
    rules, rules_err = api.get(f"/rules/branches/{ref}")
    info, info_err = api.get(f"/branches/{ref}")
    rules = [r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else None
    protected = info.get("protected") if isinstance(info, dict) else None
    reviews, code_owner = 0, False
    for r in rules or []:
        if r.get("type") == "pull_request":
            p = r.get("parameters") or {}
            reviews = max(reviews, int(p.get("required_approving_review_count") or 0))
            code_owner = code_owner or p.get("require_code_owner_review") is True
    classic_readable = False
    if protected is True:
        classic, err = api.get(f"/branches/{ref}/protection")
        if isinstance(classic, dict) and err is None:
            classic_readable = True
            p = classic.get("required_pull_request_reviews") or {}
            reviews = max(reviews, int(p.get("required_approving_review_count") or 0))
            code_owner = code_owner or p.get("require_code_owner_reviews") is True
        else:
            classic_readable = "HTTP 404" in (err or "")      # protected by a ruleset only
    report.facts["default_branch"] = {
        "name": safe(branch), "protected": protected, "rules": None if rules is None else len(rules),
        "required_reviews": reviews, "code_owner_review": code_owner,
    }
    if rules is None or protected is None:
        report.add("branch-protection", "unknown", f"rules unreadable: {rules_err or info_err or 'unusable answer'}")
    if rules == [] and protected is False:
        report.add("branch-protection", "medium", f"default branch {safe(branch)} has no ruleset and no protection")
    elif reviews == 0 and not code_owner and rules is not None:
        if protected is True and not classic_readable:
            report.add("review-rules", "unknown", "classic branch protection unreadable (needs admin): review rule unknown")
        else:
            report.add("review-rules", "low", "no required approving or code-owner review on the default branch")
    if code_owner and not has_codeowners:
        report.add("codeowners", "medium", "code-owner review is required but no CODEOWNERS file exists")


def check_environments(report: Report, api: Api) -> None:
    doc, err = api.get("/environments?per_page=100")
    envs = doc.get("environments") if isinstance(doc, dict) else None
    if not isinstance(envs, list):
        report.add("environments", "unknown", f"environments unreadable: {err or 'unusable answer'}")
        return
    if len(envs) > MAX_ITEMS:
        report.add("environments", "unknown", f"only the first {MAX_ITEMS} of {len(envs)} environments read")
    rows = []
    for env in envs[:MAX_ITEMS]:
        if not isinstance(env, dict) or not isinstance(env.get("name"), str):
            continue
        name = env["name"]
        reviewed = any(
            isinstance(r, dict) and r.get("type") == "required_reviewers" and r.get("reviewers")
            for r in env.get("protection_rules") or []
        )
        secrets, err = api.get(f"/environments/{quote(name, safe='')}/secrets")
        count = secrets.get("total_count") if isinstance(secrets, dict) else None
        rows.append({"name": safe(name), "secrets": count, "required_reviewers": reviewed})
        if reviewed:
            continue
        if not isinstance(count, int):
            report.add("environments", "unknown", f"environment {safe(name)}: no required reviewers; secrets unreadable: {err}")
        elif count:
            report.add("environments", "high" if RELEASE_RE.search(name) or "prod" in name.lower() else "medium",
                       f"environment {safe(name)} holds {count} secret(s) with no required reviewers")
    report.facts["environments"] = rows


def check_releases(report: Report, api: Api) -> None:
    doc, err = api.get(f"/releases?per_page={MAX_ITEMS}")
    if not isinstance(doc, list):
        report.add("releases", "unknown", f"releases unreadable: {err or 'unusable answer'}")
        return
    published = [r for r in doc if isinstance(r, dict) and not r.get("draft") and isinstance(r.get("tag_name"), str)]
    if not published:
        if len(doc) >= MAX_ITEMS:
            report.add("releases", "unknown", f"first {MAX_ITEMS} releases are all drafts; published release status unknown")
            return
        report.facts["latest_release"] = None
        report.add("releases", "info", "no published release")
        return
    latest = published[0]
    tag = latest["tag_name"]
    fact: dict[str, Any] = {
        "tag": safe(tag), "published_at": safe(latest.get("published_at")), "immutable": latest.get("immutable"),
        "tag_verified": None,
    }
    report.facts["latest_release"] = fact
    if latest.get("immutable") is False:
        report.add("releases", "low", f"release {safe(tag)} is not immutable")
    ref, err = api.get(f"/git/ref/tags/{quote(tag, safe='/')}")
    obj = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(obj, dict):
        report.add("signed-tags", "unknown", f"tag {safe(tag)} unreadable: {err or 'unusable answer'}")
        return
    if obj.get("type") != "tag":
        fact["tag_verified"] = False
        report.add("signed-tags", "medium", f"latest release tag {safe(tag)} is lightweight (unsigned)")
        return
    sha = obj.get("sha")
    tag_doc, err = api.get(f"/git/tags/{quote(str(sha), safe='')}")
    verification = tag_doc.get("verification") if isinstance(tag_doc, dict) else None
    if not isinstance(verification, dict):
        report.add("signed-tags", "unknown", f"tag {safe(tag)} signature unreadable: {err or 'unusable answer'}")
        return
    fact["tag_verified"] = verification.get("verified") is True
    if not fact["tag_verified"]:
        report.add("signed-tags", "medium",
                   f"latest release tag {safe(tag)} is not verified ({safe(verification.get('reason'), 40)})")


# ---------------------------------------------------------------- SECURITY.md

def check_security_policy(
    report: Report, tree: Any, api: Api | None, *, own: str | None, parent: str | None, pvr: bool | None
) -> None:
    policies = {p: t for p in SECURITY_PATHS if (t := tree.read(p)) is not None}
    report.facts["security_policy"] = sorted(policies)
    if not policies:
        report.add("security-policy", "low", "no SECURITY.md")
    documents = dict(policies)
    for rel in [*tree.list_dir(TEMPLATE_DIR), ".github/ISSUE_TEMPLATE.md"]:
        if rel.endswith((".md", ".yml", ".yaml")) and (text := tree.read(rel)) is not None:
            documents[rel] = text
    for rel, text in documents.items():
        for number, line in enumerate(text.splitlines(), 1):
            for m in PVR_LINK_RE.finditer(line):
                target = m.group("repo")
                if target and own and target.lower() != own.lower():
                    report.add("pvr-link", "medium", f"vulnerability reports are sent to another repository: {safe(target)}",
                               rel, number)
                elif pvr is False:
                    report.add("pvr-link", "high",
                               "links /security/advisories/new while private vulnerability reporting is disabled", rel, number)
                elif pvr is None:
                    report.add("pvr-link", "info" if api is None else "unknown",
                               "links /security/advisories/new; reporting status not verified (use --github)", rel, number)
    if not parent:
        return
    upstream_owner = parent.split("/")[0].lower()
    for rel, text in policies.items():
        if FORK_EXCLUDED_RE.search(text):
            report.add("fork-security-policy", "medium", "this fork's security policy says forks are excluded", rel)
        if own and upstream_owner != own.split("/")[0].lower() and re.search(
            rf"(?i)github\.com/{re.escape(upstream_owner)}/", text
        ):
            report.add("fork-security-policy", "medium",
                       f"this fork's security policy points to upstream ({safe(parent)})", rel)
        upstream_text, upstream_err = api.read(rel, repo=parent) if api else (None, None)
        if upstream_err:
            report.add("fork-security-policy", "unknown",
                       f"could not read upstream {safe(parent)}/{safe(rel)}: {upstream_err}", rel)
        elif upstream_text is not None and upstream_text.split() == text.split():
            report.add("fork-security-policy", "medium",
                       f"this fork's security policy is copied unchanged from {safe(parent)}", rel)
        elif EMAIL_RE.search(text):
            report.add("fork-security-policy", "low",
                       "this fork's security policy names a mailbox: confirm it accepts reports for this fork", rel)


# ---------------------------------------------------------------- GitHub Actions workflows

def _strip_comment(value: str) -> str:
    return re.sub(r"(?:^|\s)#.*$", "", value).strip()


def parse_workflow(text: str) -> dict[str, Any]:
    """An indentation-aware line scan (no YAML library): every key outside `run:`/`script:` values, each `run:` and
    `script:` value whole (including next-line plain scalars), and flow-style `uses:`/`run:` markers."""
    keys: list[tuple[int, int, str, str]] = []     # (line, column, key, value)
    runs: list[tuple[int, str]] = []               # (first line, text)
    scripts: list[tuple[int, str]] = []            # (first line, github-script text)
    flow_uses: list[tuple[int, str]] = []
    flow_runs: list[int] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.lstrip().startswith("#"):
            continue
        m = KEY_RE.match(line)
        if not m:
            flow_uses.extend((i, u) for u in FLOW_USES_RE.findall(line))
            if FLOW_RUN_RE.search(line):
                flow_runs.append(i)
            continue
        column, key, value = len(m.group("lead")), m.group("key"), (m.group("value") or "").strip()
        keys.append((i, column, key, _strip_comment(value)))
        block = value[:1] in ("|", ">")
        if key in ("run", "script") or block:
            body, first = ([] if (block or not value) else [value]), (i + 1 if (block or not value) else i)
            if block or value or (i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > column)):
                while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > column):
                    body.append(lines[i].strip())
                    i += 1
            if key == "run" and body:
                runs.append((first, "\n".join(body)))
            elif key == "script" and body:
                scripts.append((first, "\n".join(body)))
        else:
            clean_val = _strip_comment(value)
            flow_uses.extend((i, u) for u in FLOW_USES_RE.findall(clean_val))
            if FLOW_RUN_RE.search(clean_val):
                flow_runs.append(i)
    return {"keys": keys, "runs": runs, "scripts": scripts, "flow_uses": flow_uses, "flow_runs": flow_runs}


def _shell_commands(run: str) -> list[tuple[int, str]]:
    """(line offset, command) with backslash continuations joined, comments dropped, split on `;`, `&&` and `||`."""
    out: list[tuple[int, str]] = []
    buffer, start = "", 0
    for offset, line in enumerate(run.split("\n")):
        if not buffer:
            start = offset
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        whole = _strip_comment(buffer + line)
        buffer = ""
        out.extend((start, part.strip()) for part in re.split(r"&&|\|\||;", whole) if part.strip())
    if buffer.strip():
        out.append((start, buffer.strip()))
    return out


def check_uses(report: Report, rel: str, line: int, ref: str, own: str | None) -> None:
    ref = ref.strip().strip("'\"")
    if not ref or ref.startswith("./"):
        return
    if ref.startswith("docker://"):
        if not DOCKER_PIN.search(ref):
            report.add("action-pin", "medium", f"container action not pinned by digest: {safe(ref)}", rel, line)
        return
    name, _, version = ref.partition("@")
    if own and name.lower().startswith(f"{own.lower()}/.github/"):
        return                                     # same-repository reusable workflow or action
    if SHA40_PIN.search(ref):
        return
    if name.split("/")[0].lower() in ("actions", "github"):
        severity = "low"
    else:
        severity = "high" if version in ("", "main", "master", "HEAD") else "medium"
    report.add("action-pin", severity, f"action not pinned to a full commit SHA: {safe(ref)}", rel, line)


def check_workflow(report: Report, rel: str, text: str, own: str | None) -> None:
    parsed = parse_workflow(text)
    keys = parsed["keys"]
    if not any(column == 0 and key == "permissions" for _, column, key, _ in keys):
        report.add("workflow-permissions", "medium", "no explicit top-level `permissions:` block", rel, 1)
    for line, _column, key, value in keys:
        bare = value.strip("'\"")
        if key == "permissions" and bare == "write-all":
            report.add("workflow-permissions", "high", "`permissions: write-all` grants every scope", rel, line)
        elif key == "uses":
            check_uses(report, rel, line, value, own)
    for line, ref in parsed["flow_uses"]:
        check_uses(report, rel, line, ref, own)
    for line in parsed["flow_runs"]:
        report.add("workflows", "unknown", "flow-style `run:` mapping cannot be statically scanned", rel, line)
    hosted = bool(HOSTED_RE.search(text))
    for kind, blocks in (("run", parsed["runs"]), ("script", parsed["scripts"])):
        for first, body in blocks:
            for m in EXPR_RE.finditer(body):
                expr = m.group(1)
                if UNTRUSTED_EXPR_RE.search(expr) and not SAFE_EVENT_EXPR_RE.match(expr):
                    report.add("script-injection", "high",
                               f"untrusted expression in `{kind}:` (pass it through `env:`): ${{{{ {safe(expr, 80)} }}}}",
                               rel, first + body.count("\n", 0, m.start()))
    for first, run in parsed["runs"]:
        for offset, command in _shell_commands(run):
            if PIP_RE.search(command) and "--require-hashes" not in command:
                report.add("pip-hashes", "medium" if RELEASE_RE.search(rel + text[:300]) else "low",
                           "`pip install` without `--require-hashes` (compile with `uv pip compile --generate-hashes`; "
                           "install with `--require-hashes --no-deps`)", rel, first + offset)
            apt = APT_RE.search(command)
            if hosted and apt and re.search(r"(?<!\S)[a-z0-9][\w.+-]*=\S+", apt.group("args")):
                report.add("apt-pin", "low", "pinned apt version on a GitHub-hosted runner: do not pin; log the installed "
                           "version with `dpkg-query -W`", rel, first + offset)


def check_workflows(report: Report, tree: Any, own: str | None) -> dict[str, str]:
    workflows: dict[str, str] = {}
    for rel in tree.list_dir(WORKFLOW_DIR):
        if rel.endswith((".yml", ".yaml")):
            text = tree.read(rel)
            if text is None:
                report.add("workflows", "unknown", "workflow file unreadable, oversized or outside the checkout", rel)
                continue
            workflows[rel] = text
            check_workflow(report, rel, text, own)
    report.facts["workflows"] = sorted(workflows)
    return workflows


def _has_dispatch(text: str) -> bool:
    """True iff the workflow's top-level `on:` trigger enables `workflow_dispatch` (ignores comments and `run:` text)."""
    keys = parse_workflow(text)["keys"]
    in_on = False
    for _line, col, key, value in keys:
        if col == 0:
            in_on = key == "on"
            if in_on and re.search(r"\bworkflow_dispatch\b", value):
                return True
        elif in_on and key == "workflow_dispatch":
            return True
    # Also handle YAML list form under top-level `on:` (e.g. `on:\n  - workflow_dispatch`).
    lines = text.splitlines()
    in_on_block = False
    for raw in lines:
        if raw.lstrip().startswith("#") or not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0:
            m = KEY_RE.match(raw)
            in_on_block = bool(m and m.group("key") == "on")
        elif in_on_block and re.match(r"^\s*-\s+[\"']?workflow_dispatch[\"']?(?:\s*#.*)?$", raw):
            return True
    return False


def check_release_docs(report: Report, tree: LocalTree, files: list[str], workflows: Mapping[str, str]) -> None:
    by_name = {Path(p).name: t for p, t in workflows.items()}
    for rel in files:
        if not rel.lower().endswith(".md") or rel.startswith(("docs/history/", "changelog.d/", "node_modules/")):
            continue
        text = tree.read(rel)
        for number, line in enumerate((text or "").splitlines(), 1):
            for m in DISPATCH_DOC_RE.finditer(line):
                if re.search(r"(?:^|\s)(?:-R|--repo)[\s=]", line):
                    continue                       # another repository's workflow
                name = Path(m.group(1)).name
                if name not in by_name:
                    report.add("release-doc-drift", "low", f"doc runs a workflow that does not exist: {safe(name)}", rel, number)
                elif not _has_dispatch(by_name[name]):
                    report.add("release-doc-drift", "low",
                               f"doc runs {safe(name)}, which has no `workflow_dispatch` trigger", rel, number)


def check_dispatch_runs(report: Report, api: Api, workflows: Mapping[str, str]) -> None:
    wanted = [r for r, t in sorted(workflows.items()) if RELEASE_RE.search(Path(r).stem) and _has_dispatch(t)]
    for rel in wanted[:MAX_ITEMS]:
        name = Path(rel).name
        doc, err = api.get(f"/actions/workflows/{quote(name, safe='')}/runs?event=workflow_dispatch&status=success&per_page=1")
        count = doc.get("total_count") if isinstance(doc, dict) else None
        if not isinstance(count, int):
            report.add("release-doc-drift", "unknown", f"runs unreadable: {err or 'unusable answer'}", rel)
        elif count == 0:
            report.add("release-doc-drift", "low",
                       "manually dispatched release workflow has no successful run: its documented steps are unproven", rel)


# https://docs.zizmor.sh/usage/#exit-codes: 0 and 11-14 mean the audit ran (10 before v1.14.0); 1-3 mean it did not.
ZIZMOR_AUDITED = frozenset({0, 10, 11, 12, 13, 14})


def check_zizmor(
    report: Report, workflows: Mapping[str, str], root: Path | None, run: bool,
    which: Callable[[str], str | None], runner: Callable[..., Any],
) -> None:
    binary = which("zizmor")
    configured = any(re.search(r"(?m)^[^#\n]*\bzizmor\b", t) for t in workflows.values())
    report.facts["zizmor"] = {"available": bool(binary), "configured_in_ci": configured, "ran": False}
    if workflows and not configured:
        report.add("zizmor", "low", "no workflow runs `zizmor` (GitHub Actions static analysis)")
    if not run:
        return
    if root is None:
        report.add("zizmor", "unknown", "--run-zizmor needs --repo-dir")
        return
    if not binary:
        report.add("zizmor", "unknown", "--run-zizmor requested but `zizmor` is not installed")
        return
    if not workflows:
        return
    try:
        p = runner([binary, "--offline", "--format", "json", str(root)], check=False, capture_output=True, text=True,
                   timeout=TOOL_TIMEOUT, stdin=subprocess.DEVNULL)
        if p.returncode not in ZIZMOR_AUDITED:
            report.add("zizmor", "unknown", f"zizmor did not complete the audit (exit {int(p.returncode)})")
            return
        doc = json.loads(p.stdout)
        if not isinstance(doc, list):
            raise ValueError("not a list")
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        report.add("zizmor", "unknown", f"zizmor produced no usable result ({type(e).__name__})")
        return
    report.facts["zizmor"]["ran"] = True
    for item in doc:
        if not isinstance(item, dict) or item.get("ignored") is True:
            continue
        level = str((item.get("determinations") or {}).get("severity", "")).lower()
        report.add("zizmor", level if level in ("high", "medium", "low") else "info",
                   f"{safe(item.get('ident'), 60)}: {safe(item.get('desc'))}")


# ---------------------------------------------------------------- ADB target disambiguation

def _adb_scannable_path(rel: str) -> bool | None:
    """Path-only pre-filter: True (definitely scannable), False (never scannable), None (extensionless: check `#!`)."""
    path = Path(rel)
    if path.parts[0] in ("docs", "tests", "test", "graft", "node_modules", "changelog.d"):
        return False
    if path.name.lower() in ("justfile", "makefile") or path.suffix in (".sh", ".bash", ".zsh", ".just", ".mk", ".py"):
        return True
    return None if not path.suffix else False


def _adb_scannable(rel: str, text: str) -> bool:
    dec = _adb_scannable_path(rel)
    return dec if dec is not None else text.startswith("#!")


def scan_adb(text: str, python: bool = False) -> list[tuple[int, str]]:
    """(line, subcommand) of every device command run through `adb` with no explicit target. A file that assigns or
    requires ANDROID_SERIAL (outside `#` comments) resolves its target; `adb -s S` / `adb -t ID` never match."""
    non_comments = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    if ADB_RESOLVED_RE.search(non_comments):
        return []
    found: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#") or re.match(r"@?(?:echo|printf)\b", stripped):
            continue
        found.extend((number, m.group("cmd")) for m in ADB_ARGV_RE.finditer(line))
        if not python:
            found.extend((number, m.group("cmd")) for m in ADB_SHELL_RE.finditer(line))
    return found


def _workflow_top_env_has_serial(text: str) -> bool:
    """True only when top-level workflow `env:` (indent 0) defines ANDROID_SERIAL (inherited by all jobs)."""
    in_env = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            m = KEY_RE.match(raw)
            if m and m.group("key") == "env":
                val = (m.group("value") or "").strip()
                if val and ADB_RESOLVED_RE.search(val):
                    return True
                in_env = not val or val.startswith("#")
            else:
                in_env = False
        elif in_env and ADB_RESOLVED_RE.search(raw):
            return True
    return False


def check_adb(report: Report, tree: LocalTree, files: list[str], workflows: Mapping[str, str] | None = None) -> None:
    for rel in files:
        dec = _adb_scannable_path(rel)
        if dec is False:
            continue
        text = tree.read(rel)
        if text is None or ("adb" not in text.lower()) or (dec is None and not text.startswith("#!")):
            continue
        python = rel.endswith(".py") or "python" in text.split("\n", 1)[0]
        for number, command in scan_adb(text, python):
            report.add("adb-target", "medium",
                       f"bare `adb {command}`: resolve a serial first (`-s`, ANDROID_SERIAL, `{TOOL} --adb-target`)",
                       rel, number)
    for rel, text in (workflows or {}).items():
        if "adb" not in text.lower():
            continue
        if _workflow_top_env_has_serial(text):
            continue
        for first, run in parse_workflow(text)["runs"]:
            for offset, command in scan_adb(run, python=False):
                report.add("adb-target", "medium",
                           f"bare `adb {command}`: resolve a serial first (`-s`, ANDROID_SERIAL, `{TOOL} --adb-target`)",
                           rel, first + offset - 1)


def parse_adb_devices(output: str) -> list[tuple[str, str]]:
    """(serial, state) rows of `adb devices` (tab separated); daemon chatter and the header are ignored."""
    rows: list[tuple[str, str]] = []
    for line in output.splitlines():
        if "\t" in line and not line.startswith(("*", "List of devices")):
            serial, state = line.split("\t", 1)
            rows.append((serial.strip(), (state.split() or [""])[0]))
    return rows


def resolve_adb_serial(
    devices_output: str, *, explicit: str | None = None, env: Mapping[str, str] | None = None,
    config_text: str | None = None,
) -> tuple[str, str]:
    """(serial, source). Order: explicit serial, ANDROID_SERIAL, the project's `.adb-serial`, else the ONLY listed
    device. A named target must be listed and in state `device`. With nothing named, two or more entries (offline
    Tailscale / TCP endpoints count) are refused: never a silent pick."""
    rows = parse_adb_devices(devices_output)
    states = dict(rows)
    configured = next(
        (s.strip() for s in (config_text or "").splitlines() if s.strip() and not s.strip().startswith("#")), None
    )
    if explicit is not None and explicit == "":
        raise AdbTargetError("--serial: empty device serial")
    for value, source in ((explicit, "--serial"), ((env or {}).get("ANDROID_SERIAL"), "ANDROID_SERIAL"),
                          (configured, ADB_CONFIG_FILE)):
        if value is None or value == "":
            continue
        if not SERIAL_RE.fullmatch(value):
            raise AdbTargetError(f"{source}: not a valid device serial")
        if value not in states:
            raise AdbTargetError(f"{source}: {safe(value)} is not listed by `adb devices`")
        if states[value] != "device":
            raise AdbTargetError(f"{source}: {safe(value)} is {safe(states[value], 30)}, not ready")
        return value, source
    listed = ", ".join(f"{safe(s)} ({safe(st, 30)})" for s, st in rows[:10]) or "none"
    if len(rows) != 1:
        raise AdbTargetError(f"{len(rows)} devices listed [{listed}]: name one with --serial, ANDROID_SERIAL "
                             f"or {ADB_CONFIG_FILE}")
    serial, state = rows[0]
    if state != "device" or not SERIAL_RE.fullmatch(serial):
        raise AdbTargetError(f"the only listed device is not ready [{listed}]")
    return serial, "only device"


# ---------------------------------------------------------------- run

def run_preflight(
    repo_dir: Path | str | None = None,
    github: str | None = None,
    *,
    gh: rb.GhRunner | None = None,
    require_permission: str | None = None,
    run_zizmor: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """All checks that the given sources allow; returns the JSON document. Raises ValueError on unusable arguments."""
    if repo_dir is None and github is None:
        raise ValueError("give --repo-dir PATH, --github OWNER/REPO or both")
    if github is not None and not rb.REPO_RE.fullmatch(github):
        raise ValueError("--github must be OWNER/REPO")
    if require_permission is not None and (require_permission not in PERMISSIONS or github is None):
        raise ValueError(f"--require-permission takes {'|'.join(PERMISSIONS)} and needs --github")
    local = None
    if repo_dir is not None:
        root = Path(repo_dir)
        if not root.is_dir():
            raise ValueError(f"--repo-dir is not a directory: {safe(repo_dir)}")
        local = LocalTree(root)

    report = Report()
    api = Api(gh or rb.make_gh(), github) if github else None
    meta: dict[str, Any] | None = None
    own, parent = github, None
    if api:
        doc, err = api.get()
        if isinstance(doc, dict) and doc.get("full_name"):
            meta = doc
        else:
            report.add("github", "unknown", f"repository unreadable: no GitHub check ran: {err or 'unusable answer'}")
    if local:
        own = own or slug_of_url(_git(local.root, "remote", "get-url", "origin"))
        upstream = slug_of_url(_git(local.root, "remote", "get-url", "upstream"))
        if upstream and own and upstream.lower() != own.lower():
            parent = upstream
    if meta and meta.get("fork") is True:
        parent = (meta.get("parent") or {}).get("full_name") or parent
    if parent and not rb.REPO_RE.fullmatch(parent):
        parent = None
    report.facts["fork_of"] = parent

    tree: Any = local if local else (GithubTree(api, report) if api and meta else None)
    workflows: dict[str, str] = {}
    has_codeowners = False
    pvr = check_pvr(report, api, meta) if api and meta else None
    if tree is not None:
        has_codeowners = any(tree.read(p) is not None for p in CODEOWNERS_PATHS)
        report.facts["codeowners"] = has_codeowners
        if not has_codeowners:
            report.add("codeowners", "low", "no CODEOWNERS file")
        check_security_policy(report, tree, api if meta else None, own=own, parent=parent, pvr=pvr)
        workflows = check_workflows(report, tree, own)
        check_zizmor(report, workflows, local.root if local else None, run_zizmor, which, runner)
    if local:
        files = local.files()
        if len(files) >= MAX_FILES:
            report.add("scan", "unknown", f"only the first {MAX_FILES} files were scanned")
        check_release_docs(report, local, files, workflows)
        check_adb(report, local, files, workflows)
    if api and meta:
        perms = check_permissions(report, meta, require_permission)
        check_dependabot(report, api, perms)
        check_branch(report, api, meta, has_codeowners)
        check_environments(report, api)
        check_releases(report, api)
        check_dispatch_runs(report, api, workflows)
    return report.document(str(local.root) if local else None, github)


def exit_code(document: Mapping[str, Any], fail_on: str = "medium") -> int:
    """1 when a finding is at or above `fail_on`; else 3 when a check could not be performed; else 0."""
    found = document["findings"]
    if fail_on != "never" and any(RANK.get(f["severity"], -1) >= RANK[fail_on] for f in found):
        return 1
    return 3 if any(f["severity"] == "unknown" for f in found) else 0


def format_text(document: Mapping[str, Any]) -> str:
    s = document["summary"]
    sources = " ".join(x for x in (document["github"], safe(document["repo_dir"] or "", 300)) if x)
    lines = [f"{TOOL}: {sources}: " + ", ".join(f"{s[k]} {k}" for k in SEVERITIES)]
    facts = document["facts"]
    if facts.get("permissions") is not None:
        held = [k for k, v in facts["permissions"].items() if v]
        lines.append(f"  permissions: {', '.join(held) or 'none'}")
    if facts.get("fork_of"):
        lines.append(f"  fork of: {safe(facts['fork_of'])}")
    if "zizmor" in facts:
        z = facts["zizmor"]
        lines.append("  zizmor: " + ", ".join(f"{k.replace('_', ' ')}={'yes' if v else 'no'}" for k, v in z.items()))
    for f in document["findings"]:
        where = f" {f['path']}{':' + str(f['line']) if f['line'] else ''}" if f["path"] else ""
        lines.append(f"  [{f['severity']}] {f['check']}{where}: {f['message']}")
    return "\n".join(lines) + "\n"
