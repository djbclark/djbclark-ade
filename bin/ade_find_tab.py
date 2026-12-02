"""Read-only title search over Paseo snapshots and optional local projections."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path
from uuid import UUID

import ade_paseo_client as paseo

MIRROR_LIMIT = 2 * 1024 * 1024
REGISTRY_LIMIT = 8 * 1024 * 1024


def clean(value: str) -> str:
    return "".join(c for c in value if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))


def field(record: dict, *keys: str) -> str | None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def read_bounded(path: Path, limit: int) -> bytes:
    return paseo._read_bounded_regular(path, limit) or b""


def parse(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def read_mirror() -> dict[tuple[str, str], list[str]]:
    state = Path.home() / ".local/state/djbclark-ade/name-history.jsonl"
    path = Path(os.environ.get("ADE_NAME_HISTORY_FILE") or state)
    names = defaultdict(list)
    for line in read_bounded(path, MIRROR_LIMIT).splitlines():
        row = parse(line)
        server_id = field(row, "serverId")
        agent_id = field(row, "agentId")
        name = field(row, "name", "title")
        if server_id and agent_id and name:
            names[server_id, agent_id].append(name)
    return names


def read_aliases() -> dict:
    """Read the local JetStream enrollment projection without contacting NATS."""
    marker = Path(os.environ.get("ADE_COORD_ENROLLMENT_MARKER") or
                  Path.home() / ".local/state/ade-coord/enrollment.json")
    config_path = os.environ.get("ADE_COORD_CONFIG") or field(parse(read_bounded(marker, 65536)), "config")
    if not config_path:
        return {}
    config = parse(read_bounded(Path(config_path), REGISTRY_LIMIT))
    generation = field(config, "generation")
    state_dir = field(config, "state_dir")
    manifest_path = field(config, "generation_manifest")
    if not (generation and state_dir and manifest_path and
            Path(state_dir).is_absolute() and Path(manifest_path).is_absolute()):
        return {}
    manifest = parse(read_bounded(Path(manifest_path), 65536))
    if manifest.get("generation") != generation or manifest.get("reconciled") is not True:
        return {}
    registry = parse(read_bounded(Path(state_dir) / "enrolled_registry.json", REGISTRY_LIMIT))
    aliases = config.get("aliases")
    aliases = dict(aliases) if isinstance(aliases, dict) else {}
    if registry.get("version") == 1 and registry.get("generation") == generation:
        dynamic = registry.get("aliases")
        if isinstance(dynamic, dict):
            aliases = {**dynamic, **aliases}
    return aliases


def coordination_identity(agent_id: str, aliases: dict) -> tuple[str | None, str | None]:
    try:
        canonical_id = str(UUID(agent_id))
    except ValueError:
        return None, None
    subject = f"ade.v1.alias.{canonical_id}"
    role = field(aliases, canonical_id, subject)
    return (role, subject) if role else (None, None)


def history(row: dict):
    names = row.get("nameHistory")
    if isinstance(names, list):
        for entry in names:
            name = field(entry, "name", "title") if isinstance(entry, dict) else entry
            if isinstance(name, str):
                yield name


def archived(row: dict) -> bool:
    return row.get("archived") is True or bool(row.get("archivedAt")) or row.get("status") == "archived"


def matches(query: str, *, exact: bool, include_archived: bool, selected_server: str | None,
            server: str, agents: list[dict], workspaces: list[dict], mirror: dict, aliases: dict) -> list[dict]:
    windows = {
        (field(w, "serverId") or server, field(w, "id", "workspaceId")): w for w in workspaces
        if field(w, "id", "workspaceId")
    }
    results = []
    for agent in agents:
        server_id = field(agent, "serverId") or server
        agent_id = field(agent, "id", "agentId")
        is_archived = archived(agent)
        if not agent_id or (selected_server and selected_server != server_id) or (is_archived and not include_archived):
            continue
        workspace_id = field(agent, "workspaceId")
        window = windows.get((server_id, workspace_id), {})
        current = field(agent, "title", "name")
        groups = (
            ("current", (current, field(window, "title", "name"))),
            ("nameHistory", (*history(agent), *history(window))),
            ("mirror", mirror.get((server_id, agent_id), ())),
        )
        match = next(
            ((source, name) for source, names in groups for raw in names
             if raw and (name := clean(raw))
             and (name.casefold() == query if exact else query in name.casefold())),
            None,
        )
        if match is None:
            continue
        source, name = match
        role, alias = coordination_identity(agent_id, aliases)
        row = {
            "agentId": agent_id, "workspaceId": workspace_id, "serverId": server_id,
            "currentTitle": current, "matchedName": name, "matchedIn": source,
            "archived": is_archived, "cwd": field(agent, "cwd"), "roleId": role, "alias": alias,
        }
        results.append({key: clean(value) if isinstance(value, str) else value for key, value in row.items()})
    return results


def cli_json(host: str, *args: str):
    try:
        result = subprocess.run(
            ["paseo", f"--host={host}", "--json", *args],
            capture_output=True, text=True, check=False, timeout=15,
        )
    except subprocess.TimeoutExpired as exc:
        raise paseo.DaemonError(f"paseo {' '.join(args[:2])} timed out") from exc
    if result.returncode != 0:
        raise paseo.DaemonError(f"paseo {' '.join(args[:2])} exited {result.returncode}")
    return json.loads(result.stdout)


def remote_snapshots(host: str, include_archived: bool) -> tuple[str, list[dict], list[dict]]:
    status = cli_json(host, "status")
    server = field(status, "serverId") if isinstance(status, dict) else None
    agents = cli_json(host, "ls", "-g", "--background", *(("-a",) if include_archived else ()))
    workspaces = cli_json(host, "workspace", "ls", "--background")
    if not server or not isinstance(agents, list) or not isinstance(workspaces, list):
        raise paseo.DaemonError("unexpected Paseo inventory")
    # The CLI inventory omits agent history. Inspect full IDs on this same host.
    agents = [agent for agent in agents if isinstance(agent, dict)]
    workspaces = [workspace for workspace in workspaces if isinstance(workspace, dict)]
    for agent in agents:
        agent_id = field(agent, "id", "agentId")
        if agent_id:
            row = cli_json(host, "agent", "inspect", "--", agent_id)
            if isinstance(row, dict) and row.get("Id") == agent_id:
                agent.update(nameHistory=row.get("NameHistory"), archived=row.get("Archived"))
    return server, agents, workspaces


def snapshots(host: str | None, include_archived: bool) -> tuple[str, list[dict], list[dict]]:
    if host:
        url = host if "://" in host else f"http://{host}"
        if host.startswith("/"):
            url = f"unix://{host}"
        try:
            paseo.parse_daemon_url(url)
        except (paseo.DaemonError, ValueError):
            return remote_snapshots(host, include_archived)
        client = paseo.PaseoClient(url=url)
    else:
        client = paseo.PaseoClient()
    with client._ws() as ws:
        server = field(ws.server_info, "serverId")
        if not server:
            raise paseo.DaemonError("Paseo daemon did not identify its serverId")
        return server, ws.fetch_agents(include_background=True, include_archived=include_archived), ws.fetch_workspaces(
            include_background=True,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--exact", action="store_true")
    parser.add_argument("--archived", action="store_true", help="include archived tabs")
    parser.add_argument("--server", metavar="SERVER_ID", help="filter results by daemon server ID")
    parser.add_argument("--host", help="select a Paseo daemon endpoint")
    args = parser.parse_args(argv)
    query = clean(args.query).strip().casefold()
    if not query:
        parser.error("query must contain visible text")
    try:
        host = args.host
        if host is None and not os.environ.get("ADE_PASEO_URL"):
            host = os.environ.get("PASEO_HOST")
            if host and os.environ.get("PASEO_HOME"):
                raise paseo.DaemonError("PASEO_HOME and PASEO_HOST both set; select a daemon with --host")
        server, agents, workspaces = snapshots(host, args.archived)
        found = matches(
            query, exact=args.exact, include_archived=args.archived, selected_server=args.server,
            server=server, agents=agents, workspaces=workspaces, mirror=read_mirror(), aliases=read_aliases(),
        )
    except (paseo.DaemonError, OSError, ValueError, RecursionError) as exc:
        print(f"ade-find-tab: {clean(str(exc))}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(found))
    else:
        for row in found:
            print("\t".join(str(value) if value is not None else "-" for value in row.values()))
    return 0 if found else 1
