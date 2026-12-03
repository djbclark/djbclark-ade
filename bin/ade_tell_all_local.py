"""Broadcast to local Paseo agents through their leads and monitor a graceful quiesce.

Solves: stop new agent dispatches and reach safe idle points without interrupting
active work or spending model tokens on fleet monitoring.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import ade_coord
import ade_lead_of
import ade_lead_succession as succession
import ade_send_guard
from ade_paseo_client import DaemonError, PaseoClient, snapshot_to_inspect_dict
from paseo_identity import PaseoIdentityAmbiguousError, resolve_paseo_agent_id

LATEST = "latest.json"
STATE_ENV = "ADE_TELL_ALL_LOCAL_STATE"
ACTIVE = {"running", "starting", "initializing"}
LIVE = {"idle", *ACTIVE}
ANSI = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])|\x9b[0-?]*[ -/]*[@-~]")
PROVIDERS = {
    "agy", "amp", "antigravity", "claude", "codex", "cursor-agent", "gemini",
    "hermes", "kiro-cli", "omp", "opencode", "pi", "qwen",
}
PROCESS_AGENT = re.compile(r"(?:^|\s)PASEO_AGENT_ID=([a-fA-F0-9-]{36})(?=\s|$)")
QUIET = (
    "Gracefully quiesce local work. Halt new dispatches and waves now. Finish the current coherent "
    "unit cleanly and stop at a safe idle point, preserving work and handoffs. If you own the covered "
    "agents, coordinate this with them without replacing a running turn or clearing pending cards. "
    "Keep standing leads and WATCH all unarchived."
)


def clean(value, limit=240, *, multiline=False):
    if not isinstance(value, str):
        return ""
    value = ANSI.sub("", value)
    return "".join(
        char if char.isprintable() or (multiline and char == "\n") else " "
        for char in value
    ).strip()[:limit]


def excerpt(value, limit=240, depth=4):
    """Bound daemon excerpts, including nested permission and tool data."""
    if isinstance(value, (dict, list)) and depth == 0:
        return "[truncated]"
    if isinstance(value, dict):
        return {clean(key, 80): excerpt(item, limit, depth - 1)
                for key, item in list(value.items())[:20]}
    if isinstance(value, list):
        return [excerpt(item, limit, depth - 1) for item in value[:20]]
    return clean(value, limit, multiline=True) if isinstance(value, str) else value


def mapping(value):
    return value if isinstance(value, dict) else {}


def agent_id(value):
    return value.lower() if isinstance(value, str) and succession.UUID_RE.fullmatch(value) else ""


def local_row(row, server):
    return (not row.get("serverId") or row.get("serverId") == server) and row.get("isLocal") is not False


def coordination():
    """Use the generation-checked enrolled registry with the repo's existing reader."""
    try:
        return ade_coord.config() or {}
    except ade_coord.CoordinationError:
        return {}


def assignment_owners(config):
    roles = mapping(config.get("roles"))
    identity = mapping(config.get("identity"))
    owners = {}
    for worker, assignment in mapping(config.get("assignments")).items():
        assignment = mapping(assignment)
        role_id = assignment.get("recipient_role")
        if not agent_id(worker) or not isinstance(role_id, str) or assignment.get("revoked"):
            continue
        role = mapping(roles.get(role_id))
        owner = mapping(role.get("owner"))
        if role.get("state") != "active" or not all(
            identity.get(key) and owner.get(key) == identity[key] for key in ("host", "server")
        ):
            continue
        epoch = assignment.get("ownership_epoch")
        if epoch is not None and epoch != role.get("ownership_epoch"):
            continue
        if agent_id(owner.get("agent")):
            owners[worker] = agent_id(owner["agent"])
    return owners


@dataclass
class Snapshot:
    agents: dict
    windows: dict
    permissions: dict
    caller: str

    @classmethod
    def read(cls, client, server, caller):
        agents = {}
        for row in client.list_agents(include_background=True, include_archived=False):
            ident = agent_id(row.get("id"))
            if ident and local_row(row, server) and row.get("archivedAt") is None:
                agents[ident] = row
        windows = {
            row["workspaceId"]: row for row in client.list_workspaces(include_background=True)
            if isinstance(row.get("workspaceId"), str) and local_row(row, server)
        }
        return cls(agents, windows, permissions_by_agent(client, server), caller)

    def status(self, ident):
        return self.agents.get(ident, {}).get("status", "unavailable")

    def describe(self, ident):
        row = self.agents.get(ident, {})
        workspace = clean(row.get("workspaceId")) or "?"
        return {
            "id": ident, "short_id": ident[:7], "workspace_id": workspace,
            "window": clean(self.windows.get(workspace, {}).get("name")) or "?",
            "tab": clean(row.get("title") or row.get("name")) or "?",
            "status": clean(self.status(ident)),
            "provider": clean(row.get("provider")) or "?",
        }

    def inspect(self, ident):
        if ident not in self.agents:
            raise LookupError(ident)
        return snapshot_to_inspect_dict(self.agents[ident])


def permissions_by_agent(client, server):
    permissions = defaultdict(list)
    for row in client.list_pending_permissions():
        if not local_row(row, server):
            continue
        ident = agent_id(row.get("agentId"))
        if not ident:
            raise DaemonError("unattributed local Paseo permission request")
        permissions[ident].append(row)
    return permissions


def designation(agent):
    return (f'{agent["short_id"]} ({agent["id"]}), {agent["workspace_id"]}, '
            f'{agent["window"]}, {agent["tab"]}')


class Routing:
    def __init__(self, snapshot, assignments):
        self.snapshot = snapshot
        self.assignments = assignments
        self.repo_leads = {}
        self.edges = {}
        self.successors = {}

    def follow(self, candidate):
        if candidate not in self.successors:
            try:
                lead = ade_send_guard._follow(candidate, self.snapshot.inspect, None, None)
            except (ade_coord.CoordinationError, succession.SuccessionError, OSError):
                lead = None
            self.successors[candidate] = lead
        return self.successors[candidate]

    def owning_edge(self, ident):
        snapshot = self.snapshot
        row = snapshot.agents[ident]
        labels = mapping(row.get("labels"))
        for candidate in dict.fromkeys(agent_id(value) for value in (
            labels.get("ade.lead"), labels.get("paseo.parent-agent-id"), row.get("parentAgentId"),
        )):
            if not candidate or candidate == ident:
                continue
            lead = self.follow(candidate)
            if lead and lead != ident and snapshot.status(lead) in LIVE:
                return lead, "label/parent"
        lead = self.assignments.get(ident)
        if lead and lead != ident and snapshot.status(lead) in LIVE:
            return lead, "coordination"
        repo = ade_lead_of.infer_repo_from_agent(row)
        if repo:
            if repo not in self.repo_leads:
                try:
                    result = ade_lead_of.resolve_repo_lead(
                        repo, inspect=snapshot.inspect, list_agents=lambda: list(snapshot.agents.values()),
                        list_workspaces=lambda: list(snapshot.windows.values()),
                    )
                except (ade_coord.CoordinationError, succession.SuccessionError, OSError):
                    result = {}
                self.repo_leads[repo] = result.get("lead") if result.get("verified") is True else None
            lead = self.repo_leads[repo]
            if lead and lead != ident and snapshot.status(lead) in LIVE:
                return lead, "verified repo"
        successor = self.follow(ident)
        if successor and successor != ident and snapshot.status(successor) in LIVE:
            return successor, "succession"
        return ident, "direct"

    def target(self, ident):
        path = set()
        current, reason = ident, "direct"
        while current != self.snapshot.caller and current in self.snapshot.agents:
            if current in path:
                return ident, "direct (ownership cycle)"
            path.add(current)
            if current not in self.edges:
                self.edges[current] = self.owning_edge(current)
            lead, via = self.edges[current]
            if lead == current:
                break
            if current == ident:
                reason = via
            current = lead
        return current, reason


@dataclass
class Process:
    pid: int
    parent: int
    name: str


def ps_rows(*args):
    try:
        return subprocess.run(
            ["ps", *args], capture_output=True, text=True, errors="replace", timeout=3, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def process_table():
    processes = {}
    for line in ps_rows("-axww", "-o", "pid=,ppid=,comm=,args=").splitlines():
        fields = line.split(None, 3)
        if len(fields) != 4 or not all(field.isdigit() for field in fields[:2]):
            continue
        pid, parent = map(int, fields[:2])
        executable = Path(fields[2]).name
        # Some providers run through Node, Bun, or a shell wrapper.
        if executable in {"node", "bun", "bash", "zsh", "sh", "python", "python3"}:
            argv = fields[3].split()[:4]
            for arg in argv[1:]:
                name = Path(arg).name.removesuffix(".js").removesuffix(".mjs")
                if name in PROVIDERS or name in {"bgrun", "gh-pr-wait"}:
                    executable = name
                    break
                if not arg.startswith("-"):
                    break
        processes[pid] = Process(pid, parent, clean(executable, 80))
    return processes


def process_agent(pid):
    # ps environment output can contain credentials. Retain only the validated agent ID.
    match = PROCESS_AGENT.search(ps_rows("eww", "-p", str(pid), "-o", "command="))
    return agent_id(match[1]) if match else ""


def process_cwds(pids):
    if not pids:
        return {}
    try:
        result = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, pids)), "-Fn"],
            capture_output=True, text=True, errors="replace", timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    cwd, pid = {}, None
    for line in result.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid in pids:
            cwd[pid] = clean(line[1:], 512)
    return cwd


def standalone_tuis(processes, agent_for_pid):
    visible = []
    for pid, proc in processes.items():
        if proc.name not in PROVIDERS:
            continue
        ancestors = set()
        cursor = pid
        while cursor in processes and cursor not in ancestors:
            ancestors.add(cursor)
            cursor = processes[cursor].parent
        if not any(processes[parent].name in PROVIDERS for parent in ancestors - {pid}) and not agent_for_pid(pid):
            visible.append({"pid": pid, "provider": proc.name})
    return visible


def process_diagnostics(processes, ident, info, agent_for_pid):
    roots = {pid for pid in processes if agent_for_pid.get(pid) == ident}
    children = defaultdict(list)
    for proc in processes.values():
        children[proc.parent].append(proc.pid)
    found = set()
    pending = sorted(roots)
    while pending:
        pid = pending.pop()
        if pid not in found:
            found.add(pid)
            pending.extend(children[pid])
    selected = sorted(found, key=lambda pid: (
        processes[pid].name not in {"bgrun", "gh-pr-wait"}, pid,
    ))[:30]
    cwds = process_cwds(selected)
    return {
        "cwd": clean(info.get("Cwd"), 512),
        "processes": [
            {"pid": pid, "parent_pid": processes[pid].parent, "command": processes[pid].name,
             "cwd": cwds.get(pid, "?")}
            for pid in selected
        ],
    }


@contextmanager
def state_directory(directory, *, create=False):
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def open_latest(directory_fd):
    fd = os.open(LATEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("latest.json must be a regular file")
    return os.fdopen(fd, encoding="utf-8")


def check_latest(directory_fd):
    try:
        with open_latest(directory_fd):
            pass
    except FileNotFoundError:
        pass


def write_report(directory, directory_fd, report):
    check_latest(directory_fd)
    fd, path = tempfile.mkstemp(prefix=".latest-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)
            name = Path(path).name
            if not os.path.samestat(os.fstat(out.fileno()), os.stat(name, dir_fd=directory_fd, follow_symlinks=False)):
                raise OSError("report directory changed during write")
            json.dump(report, out, ensure_ascii=True, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        check_latest(directory_fd)
        os.replace(name, LATEST, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        Path(path).unlink(missing_ok=True)


@dataclass
class Delivery:
    target: str
    covered: set
    message_id: str
    status: str


def send_environment(caller):
    env = dict(os.environ)
    for key in ("PASEO_HOST", "PASEO_AGENT_ID", ade_send_guard.ALLOW_ENV, ade_send_guard.ALLOW_REPLACED_ENV):
        env.pop(key, None)
    if caller:
        env["PASEO_AGENT_ID"] = caller
    return env


def queue_message(client, target, prompt, env):
    daemon_target = client.target
    host = daemon_target.socket_path if daemon_target.kind == "unix" else daemon_target.host_header
    try:
        result = subprocess.run(
            ["paseo", "--host", host, "send", "--no-wait", "--json", "--behavior", "queue",
             target, "--prompt", prompt],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, check=False, env=env,
        )
    except subprocess.TimeoutExpired:
        return "send outcome unknown (timeout)"
    except OSError:
        return "send could not start"
    try:
        receipt = mapping(json.loads(result.stdout))
    except ValueError:
        receipt = {}
    if receipt.get("agentId") == target and receipt.get("status") in ("queued", "sent", "completed"):
        return receipt["status"]
    if not env.get("PASEO_AGENT_ID"):
        error = f'{receipt.get("message", "")}\n{result.stderr}'
        if ('"queue" needs an agent sender' in error
                or "Update the Paseo host to queue a message" in error):
            return "this Paseo version requires a local agent sender for queue delivery"
    return "send outcome unknown (unconfirmed response)"


class Monitor:
    def __init__(self, args, client, caller, *, clock=time.monotonic, sleep=time.sleep):
        self.args = args
        self.client = client
        self.caller = caller
        self.clock = clock
        self.sleep = sleep
        self.server = client.status().get("serverId")
        self.required = set()
        self.deliveries = []
        self.blocked = {}
        self.previous = {}
        self.env = send_environment(caller)

    def refresh(self):
        self.snapshot = Snapshot.read(self.client, self.server, self.caller)
        caller = self.caller
        self.running = {ident for ident in self.snapshot.agents if
                        ident != caller and self.snapshot.status(ident) in ACTIVE}
        assignments = assignment_owners(coordination())
        self.required.update(self.running)
        if self.args.quiet:
            for worker, owner in assignments.items():
                if worker != caller and self.snapshot.status(owner) in LIVE:
                    if self.snapshot.status(worker) in LIVE:
                        self.required.add(worker)
                    elif owner != caller:
                        self.required.add(owner)
        else:
            for ident in self.snapshot.agents:
                if ident != caller and self.snapshot.status(ident) in LIVE:
                    self.required.add(ident)
        routing = Routing(self.snapshot, assignments)
        self.groups = defaultdict(set)
        self.caller_owned = set()
        self.routes = {}
        for worker in sorted(self.required):
            if worker in self.snapshot.agents:
                target, reason = routing.target(worker)
                self.previous[worker] = self.snapshot.describe(worker)
                self.previous[target] = self.snapshot.describe(target)
            else:
                target, reason = self.routes_for_missing(worker)
            self.routes[worker] = {"target": target, "via": reason}
            if target == self.caller:
                self.caller_owned.add(worker)
            else:
                self.groups[target].add(worker)

    def routes_for_missing(self, worker):
        # Keep pending coverage visible even when a listed agent disappears.
        for delivery in reversed(self.deliveries):
            if worker in delivery.covered:
                return delivery.target, "previous delivery"
        return worker, "unavailable"

    def ack_text(self, message_id):
        return f"ack {self.caller or 'operator'} {message_id}"

    def check_ack(self, delivery):
        if self.snapshot.status(delivery.target) not in LIVE:
            return False
        try:
            # The recipient replies in its timeline without waking the caller.
            for entries, _, _ in self.client.iter_agent_timeline_pages(delivery.target, limit=35):
                for entry in entries:
                    item = mapping(entry.get("item", entry))
                    if item.get("type") == "assistant_message" and self.ack_text(delivery.message_id) in (
                        line.strip() for line in str(item.get("text") or "").splitlines()
                    ):
                        return True
        except DaemonError:
            pass
        return False

    def deliver(self):
        for delivery in self.deliveries:
            if delivery.status != "acknowledged" and self.check_ack(delivery):
                delivery.status = "acknowledged"

        acknowledged = self.acknowledged()
        attempted = defaultdict(set)
        for delivery in self.deliveries:
            attempted[delivery.target].update(delivery.covered)
        self.blocked = {}
        for target, workers in self.groups.items():
            waiting = workers - acknowledged - attempted[target]
            if not waiting:
                continue
            if self.snapshot.status(target) != "idle" or self.snapshot.permissions.get(target):
                self.blocked[target] = "waiting for an idle target with no pending permissions"
                continue
            try:
                decision = ade_send_guard.guard(target, env=self.env, source="tell-all-local")
                if decision.action != ade_send_guard.PASS or decision.target != target or decision.resumed:
                    self.blocked[target] = clean(decision.reason) or "send guard did not pass"
                    continue
                info = self.client.inspect_agent(target, cli_shape=False)
                if (agent_id(info.get("id")) != target or not local_row(info, self.server)
                        or info.get("archivedAt") is not None or info.get("status") != "idle"
                        or info.get("pendingPermissions") != []
                        or permissions_by_agent(self.client, self.server).get(target)):
                    self.blocked[target] = "fresh idle and permission check did not pass"
                    continue
            except (DaemonError, ade_coord.CoordinationError, succession.SuccessionError, OSError):
                self.blocked[target] = "Paseo or ownership data unavailable during final send check"
                continue
            message_id = str(uuid.uuid4())
            status = queue_message(self.client, target, self.prompt(waiting, message_id), self.env)
            self.deliveries.append(Delivery(target, waiting | {target}, message_id, status))

    def prompt(self, workers, message_id):
        body = self.args.message or QUIET
        if self.args.reason:
            body += "\nReason: " + self.args.reason
        designations = "\n".join(designation(self.previous[worker]) for worker in sorted(workers))
        ack = self.ack_text(message_id)
        reply = f"Please reply with this exact line in your final response:\n{ack}"
        return f"{body}\n\nCovered local agents (Paseo metadata):\n{designations}\n\n{reply}"

    def acknowledged(self):
        acknowledged = set()
        for delivery in self.deliveries:
            if delivery.status == "acknowledged":
                acknowledged.update(delivery.covered)
        return acknowledged

    def pending(self):
        return self.required - self.acknowledged() - self.caller_owned

    def report(self, kind, number, start, *, diagnose=False):
        processes = process_table()
        pid_agents = {}
        for pid, proc in processes.items():
            if proc.name in PROVIDERS or (diagnose and proc.name in {"bgrun", "gh-pr-wait"}):
                pid_agents[pid] = process_agent(pid)
        acknowledged = self.acknowledged() if kind != "plan" else set()
        pending = self.required - self.caller_owned if kind == "plan" else self.pending()
        payload = {
            "kind": kind, "mode": "quiet" if self.args.quiet else "broadcast",
            "elapsed_seconds": round(self.clock() - start, 2),
            "report": number, "max_reports": getattr(self.args, "max_reports", 0),
            "interval_seconds": getattr(self.args, "interval", 0),
            "running": [self.snapshot.describe(ident) for ident in sorted(self.running)],
            "local_tui_processes_without_paseo_id": standalone_tuis(processes, pid_agents.get),
            "caller_owned": [self.previous[ident] for ident in sorted(self.caller_owned)],
            "plan": [
                {"target": self.previous[target],
                 "covered": [self.previous[worker] | {"via": self.routes[worker]["via"]}
                             for worker in sorted(workers)]}
                for target, workers in sorted(self.groups.items())
            ],
            "acknowledged": sorted(acknowledged),
            "pending": sorted(pending),
            "deliveries": [
                {"target": delivery.target, "covered": sorted(delivery.covered),
                 "message_id": delivery.message_id, "status": delivery.status}
                for delivery in self.deliveries
            ],
        }
        if diagnose:
            remaining = self.running | pending
            remaining |= {self.routes[ident]["target"] for ident in pending}
            payload["diagnostics"] = [
                self.diagnose(ident, processes, pid_agents) for ident in sorted(remaining)
            ]
        return payload

    def diagnose(self, ident, processes, pid_agents):
        info, activity = {}, {}
        if ident in self.snapshot.agents:
            try:
                info = self.client.inspect_agent(ident)
            except DaemonError:
                info = {"error": "Paseo inspect unavailable"}
            try:
                activity = self.client.get_agent_activity(ident, limit=5)
            except DaemonError:
                activity = {"error": "Paseo activity unavailable"}
        target = self.routes.get(ident, {}).get("target", ident)
        return {
            "agent": self.snapshot.describe(ident), "lead": self.snapshot.describe(target),
            "blocked": self.blocked.get(target), "inspect": excerpt(info, 512),
            "activity": excerpt(activity, 4000),
            "pending_permissions": excerpt(self.snapshot.permissions.get(ident, []), 512),
            "ps": process_diagnostics(processes, ident, info, pid_agents),
        }

    def run(self, directory, directory_fd):
        start = self.clock()
        number = 0
        while True:
            self.refresh()
            self.deliver()
            complete = not self.pending() and (not self.args.quiet or not self.running)
            due = self.clock() >= start + (number + 1) * self.args.interval
            if complete or due:
                number += int(due)
                timed_out = number >= self.args.max_reports and not complete
                kind = "complete" if complete else "progress"
                report = self.report(kind, number, start, diagnose=timed_out)
                write_report(directory, directory_fd, report)
                show(report, self.args.json)
                if complete or timed_out:
                    return 2 if timed_out else 0
            next_report = start + (number + 1) * self.args.interval
            self.sleep(min(self.args.poll_seconds, max(0, next_report - self.clock())))


def show(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=True), flush=True)
        return
    if report["kind"] == "progress":
        seconds = report["report"] * report["interval_seconds"]
        elapsed = f"{seconds / 60:g}m" if seconds % 60 == 0 else f"{seconds:g}s"
        print(f'Report {report["report"]}/{report["max_reports"]} (+{elapsed})')
    print(f'{report["mode"]} {report["kind"]}: {len(report["running"])} running, '
          f'{len(report["pending"])} pending', flush=True)
    # Include designations and visibility even in human mode. Keep multiline
    # daemon excerpts escaped as data in both formats.
    print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def reports(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run", "quiet", "status"):
        command = subcommands.add_parser(name)
        command.add_argument("--json", action="store_true")
        if name != "plan":
            command.add_argument("--state-dir", type=Path, default=os.environ.get(STATE_ENV) or
                                 Path.home() / ".local/state/djbclark-ade/tell-all-local")
        if name == "status":
            continue
        command.add_argument("--dry-run", action="store_true")
        if name == "quiet":
            command.set_defaults(quiet=True, message=None)
            command.add_argument("positional_reason", nargs="?")
        else:
            mode = command.add_mutually_exclusive_group(required=name == "run")
            mode.add_argument("--quiet", action="store_true")
            mode.add_argument("--message")
        command.add_argument("--reason")
        if name != "plan":
            command.add_argument("--interval", type=positive, default=180)
            command.add_argument("--max-reports", type=reports, default=3)
            command.add_argument("--poll-seconds", type=positive, default=5)
    args = parser.parse_args(argv)
    if args.command == "status":
        return args
    positional = getattr(args, "positional_reason", None)
    if args.reason is not None and (positional is not None or not args.quiet):
        parser.error("--reason requires quiet mode and cannot be combined with a positional reason")
    args.reason = clean(args.reason or positional, 1200, multiline=True)
    if args.message is not None:
        args.message = clean(args.message, 8000, multiline=True)
        if not args.message:
            parser.error("--message must contain text")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "status":
            with state_directory(args.state_dir) as fd, open_latest(fd) as report:
                show(json.load(report), args.json)
            return 0
        client = PaseoClient(timeout=5, cache_ttl_s=0)
        caller = agent_id(resolve_paseo_agent_id())
        monitor = Monitor(args, client, caller)
        if args.command == "plan" or args.dry_run:
            monitor.refresh()
            show(monitor.report("plan", 0, monitor.clock()), args.json)
            return 0
        with state_directory(args.state_dir, create=True) as fd:
            check_latest(fd)
            return monitor.run(args.state_dir, fd)
    except (DaemonError, OSError, ValueError, PaseoIdentityAmbiguousError) as exc:
        print(f"ade-tell-all-local: {clean(str(exc), 512)}", file=sys.stderr)
        return 1
