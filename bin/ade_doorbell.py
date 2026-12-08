"""Persist local peer requests before asking Paseo to wake the recipient."""
from __future__ import annotations

import argparse
import errno
import json
import os
import shlex
import stat
import sys
import tempfile
import uuid
from pathlib import Path

import ade_coord
import ade_paseo_client as paseo_client
import ade_send_guard
from ade_request_archive import ArchiveRequestError, write_atomic_json

PROTECTED_FORK = "djbclark fork 12"


class DoorbellError(RuntimeError):
    """A request could not be created, submitted or acknowledged safely."""


def agent_id(raw: str | None) -> str:
    try:
        if raw and str(uuid.UUID(raw)) == raw:
            return raw
    except ValueError:
        pass
    raise DoorbellError("expected a full canonical UUID")


def private_dir(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise DoorbellError(f"directory must be private and owned by the current user: {path}")


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_record(path: Path) -> dict:
    if path.is_symlink():
        raise DoorbellError(f"refusing symlink: {path}")
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise DoorbellError(f"unrecognized request or receipt: {path}")
    return record


def trusted_ancestors(path: Path) -> None:
    for parent in reversed(path.parents):
        if not parent.exists():
            continue
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.getuid()}
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise DoorbellError(f"state directory has an untrusted ancestor: {parent}")


def local_ws() -> paseo_client.WsClient:
    target = paseo_client.discover_daemon_target()
    if target.mcp_only:
        raise DoorbellError("the local Paseo WebSocket is required")
    return paseo_client.WsClient(target.ws_url, timeout=10, auth=paseo_client.read_local_auth())


def inspect_live(ws: paseo_client.WsClient, ident: str) -> dict:
    info = ws.fetch_agent(ident)
    if info.get("id") != ident or info.get("archivedAt") is not None:
        raise DoorbellError(f"cannot verify unarchived Paseo agent {ident}")
    return info


def supported_daemon(ws: paseo_client.WsClient) -> bool:
    info = ws.server_info
    features = info.get("features")
    # Fork 12 already refuses archived peer admission and persists unarchive:false.
    # Later builds can prove that contract directly without a version allowlist.
    return isinstance(features, dict) and features.get("agentMessageQueue") is True and (
        features.get("nonResurrectingPeerMessages") is True or info.get("forkBuild") == PROTECTED_FORK
    )


def send_request(base: Path, ws: paseo_client.WsClient, sender: str, requested: str, prompt: str, ident: str) -> dict:
    if not prompt.strip():
        raise DoorbellError("prompt is empty")
    inspect_live(ws, sender)
    if ade_coord.role_for(sender) or ade_coord.role_for(requested):
        raise DoorbellError("use the coordination inbox for enrolled roles")

    trusted_ancestors(base)
    missing = [path for path in (base, *base.parents) if not path.exists()]
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    trusted_ancestors(base)
    private_dir(base)
    for path in missing:
        sync_dir(path.parent)
    folder = base / ident
    request_path, receipt_path, ack_path = (
        folder / name for name in ("request.json", "receipt.json", "ack.json")
    )
    common = {"schema_version": 1, "id": ident, "sender": sender, "requested_target": requested}

    def recorded() -> dict:
        private_dir(folder)
        request = read_record(request_path)
        if any(request.get(key) != val for key, val in common.items()) or request.get("prompt") != prompt:
            raise DoorbellError("request UUID already belongs to different content")
        return read_record(receipt_path)

    if os.path.lexists(folder):
        return recorded()

    if not supported_daemon(ws):
        raise DoorbellError("the local Paseo daemon cannot guarantee a wake will not revive an archived agent")
    env = {**os.environ, "ADE_PASEO_URL": ws.target.ws_url}
    decision = ade_send_guard.guard(requested, env=env, source="ade-send")
    if decision.action == ade_send_guard.REFUSE or decision.replaced_by or decision.resumed:
        raise DoorbellError("recipient is unavailable; resolve it before enqueueing")
    target = agent_id(decision.target)
    if target == sender:
        raise DoorbellError("a doorbell must target another agent")
    if ade_coord.role_for(target):
        raise DoorbellError("use the coordination inbox for the current enrolled recipient")
    if inspect_live(ws, target).get("pendingPermissions") != []:
        raise DoorbellError("recipient has a pending card or unavailable permission state")

    receipt = {
        **common, "target": target, "request_path": str(request_path), "receipt_path": str(receipt_path),
        "ack_path": str(ack_path), "submission": "unknown",
    }
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=base) as pending:
        staged = Path(pending)
        write_atomic_json(staged / request_path.name, {**common, "target": target, "prompt": prompt, "ack_path": str(ack_path)})
        write_atomic_json(staged / receipt_path.name, receipt)
        try:
            staged.rename(folder)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            return recorded()
        sync_dir(base)

    ack_command = shlex.join(["ade-send", "--state-dir", str(base), "ack", ident])
    wake = (f"ADE request {ident} from {sender}. Read {json.dumps(str(request_path))}. "
            f"After reading, record the acknowledgment with `{ack_command}`.")
    try:
        reply, _ = ws.rpc({
            "type": "send_agent_message_request", "agentId": target, "sourceAgentId": sender,
            "messageId": ident, "activeTurnBehavior": "queue", "text": wake,
        }, expected_type="send_agent_message_response", timeout=30)
    except (OSError, paseo_client.DaemonError):
        return receipt
    if (reply.get("accepted") is True and reply.get("agentId") == target
            and reply.get("deliveryStatus") == "queued" and reply.get("messageId") == ident):
        receipt.update(submission="accepted", paseo_status="queued")
        write_atomic_json(receipt_path, receipt)
    return receipt


def acknowledge(base: Path, ws: paseo_client.WsClient, sender: str, ident: str) -> dict:
    inspect_live(ws, sender)
    folder = base / ident
    trusted_ancestors(base)
    private_dir(base)
    private_dir(folder)
    request = read_record(folder / "request.json")
    if request.get("id") != ident or request.get("target") != sender:
        raise DoorbellError("only the named recipient can acknowledge a request")
    ack = {"schema_version": 1, "id": ident, "agent_id": sender, "status": "acknowledged"}
    write_atomic_json(folder / "ack.json", ack)
    return ack


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path,
                        default=Path.home() / ".local/state/djbclark-ade/doorbell")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send", help="persist a request and queue a Paseo wake")
    send.add_argument("target")
    send.add_argument("--id", help="stable request UUID for safely repeating this invocation")
    source = send.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt")
    source.add_argument("--prompt-file", type=Path)
    ack = commands.add_parser("ack", help="record that the named recipient read a request")
    ack.add_argument("id")
    args = parser.parse_args(argv)
    try:
        caller = agent_id(os.environ.get("PASEO_AGENT_ID"))
        base = args.state_dir.expanduser().resolve()
        ident = agent_id(args.id) if args.id else str(uuid.uuid4())
        with local_ws() as ws:
            if args.command == "ack":
                result = acknowledge(base, ws, caller, ident)
            else:
                prompt = args.prompt if args.prompt is not None else args.prompt_file.read_text(encoding="utf-8")
                result = send_request(base, ws, caller, agent_id(args.target), prompt, ident)
    except (DoorbellError, OSError, ValueError, ArchiveRequestError, ade_coord.CoordinationError,
            paseo_client.DaemonError) as exc:
        print(f"ade-send: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 4 if result.get("submission") == "unknown" else 0
