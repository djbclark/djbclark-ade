"""ade_try_omarchy: read-only readiness probe for the Try Omarchy Apple Silicon Linux VM."""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

DEFAULT_APP_PATH = Path("/Applications/Try Omarchy.app")
DEFAULT_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "Try Omarchy"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 2222
DEFAULT_TIMEOUT_S = 2.0
MAX_TIMEOUT_S = 30.0
MAX_SETTINGS_BYTES = 65_536

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_TARGET_RE = re.compile(r"^[A-Za-z0-9._@:\[\]-]+$")

ProcRunner = Callable[..., subprocess.CompletedProcess[str]]


def _sanitize(text: str, limit: int = 160) -> str:
    cleaned = _CTRL_RE.sub(" ", text).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned


def is_loopback_host(host: str) -> bool:
    """True for localhost or a loopback IPv4/IPv6 literal."""
    stripped = host.strip()
    if not stripped:
        return False
    if stripped.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(stripped).is_loopback
    except ValueError:
        return False


def validate_port(port: Any) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"port must be an integer between 1 and 65535, got {port!r}")
    return port


def validate_timeout(timeout: Any) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError(f"timeout must be a number, got {timeout!r}")
    val = float(timeout)
    if not math.isfinite(val) or val <= 0.0 or val > MAX_TIMEOUT_S:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT_S}], got {timeout!r}")
    return val


def validate_ssh_target(target: str) -> str:
    stripped = target.strip()
    if not stripped or stripped.startswith("-") or not _SAFE_TARGET_RE.match(stripped):
        raise ValueError(f"unsafe ssh target {target!r}")
    return stripped


def _read_regular_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a small regular non-symlink JSON object; never raises on missing/unreadable."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"unreadable ({exc.strerror or type(exc).__name__})"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "refused non-regular file or symlink"
    if st.st_size > MAX_SETTINGS_BYTES:
        return None, f"exceeds {MAX_SETTINGS_BYTES} byte limit"
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_SETTINGS_BYTES:
            return None, f"exceeds {MAX_SETTINGS_BYTES} byte limit"
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"invalid JSON ({type(exc).__name__})"
    if not isinstance(data, dict):
        return None, "expected JSON object"
    return data, None


def _extract_ssh_forward_port(settings_obj: dict[str, Any]) -> int | None:
    """Best-effort read of an SSH port forward (guest 22) from Try Omarchy settings.json."""
    body = settings_obj.get("settings")
    if not isinstance(body, dict):
        body = settings_obj
    for key in ("portForwards", "port_forwards", "forwards"):
        items = body.get(key)
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            guest = entry.get("guestPort", entry.get("guest_port", entry.get("guest")))
            host = entry.get("hostPort", entry.get("host_port", entry.get("host")))
            enabled = entry.get("enabled", True)
            if enabled is False:
                continue
            if guest == 22 and isinstance(host, int) and not isinstance(host, bool) and 1 <= host <= 65535:
                return host
    return None


def inspect_settings(support_dir: Path = DEFAULT_SUPPORT_DIR) -> dict[str, Any]:
    """Read-only inspection of Try Omarchy's storage-location.json and settings.json."""
    info: dict[str, Any] = {
        "support_dir_present": support_dir.is_dir(),
        "storage_dir": None,
        "ssh_forward_port": None,
        "network_mode": None,
        "note": None,
    }
    if not support_dir.is_dir():
        return info

    storage_dir: Path | None = None
    loc_data, loc_err = _read_regular_json(support_dir / "storage-location.json")
    if loc_err:
        info["note"] = f"storage-location.json: {loc_err}"
    elif isinstance(loc_data, dict):
        inner = loc_data.get("settings") if isinstance(loc_data.get("settings"), dict) else loc_data
        for key in ("storageRoot", "storage_root", "path", "folder"):
            val = inner.get(key)
            if isinstance(val, str) and val.strip():
                candidate = Path(val).expanduser()
                if candidate.is_absolute():
                    storage_dir = candidate
                break

    if storage_dir is None:
        default_vm_dir = support_dir / "vm"
        storage_dir = default_vm_dir if default_vm_dir.is_dir() else support_dir

    info["storage_dir"] = str(storage_dir)
    settings_data, settings_err = _read_regular_json(storage_dir / "settings.json")
    if settings_err:
        info["note"] = f"settings.json: {settings_err}"
    elif isinstance(settings_data, dict):
        info["ssh_forward_port"] = _extract_ssh_forward_port(settings_data)
        body = settings_data.get("settings") if isinstance(settings_data.get("settings"), dict) else settings_data
        net = body.get("networkMode", body.get("network"))
        if isinstance(net, str) and net.strip():
            info["network_mode"] = _sanitize(net, 32)
    return info


def parse_ps_output(stdout: str, app_name: str = "Try Omarchy.app") -> dict[str, Any]:
    """Classify Try Omarchy launcher vs running QEMU VM processes from `ps -axo pid=,args=`."""
    vm_pids: list[int] = []
    helper_pids: list[int] = []
    app_marker = f"/{app_name}/Contents/"
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        args = parts[1].strip()
        # Require the executable path itself (start of args) to be inside the app bundle,
        # never an unrelated shell or grep command that mentions the path in its arguments.
        if app_marker not in args:
            continue
        idx = args.find(app_marker)
        prefix = args[:idx]
        if not prefix.startswith("/") or any(ch in prefix for ch in (" ", "\t", "'", '"')):
            continue
        tail = args[idx + len(app_marker) :]
        exe_rel = tail.split(None, 1)[0]
        exe_name = Path(exe_rel).name
        if "qemu-system" in exe_name:
            vm_pids.append(pid)
        elif exe_name == "omarchy-vm-helper":
            helper_pids.append(pid)
    return {
        "vm_running": bool(vm_pids),
        "launcher_running": bool(helper_pids),
        "vm_pids": vm_pids,
        "helper_pids": helper_pids,
    }


def detect_vm_processes(
    *,
    app_name: str = "Try Omarchy.app",
    platform_name: str | None = None,
    runner: ProcRunner = subprocess.run,
    ps_bin: str | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Inspect local process table without spawning shell or pgrep -f."""
    plat = (platform_name or sys.platform).lower()
    if plat != "darwin":
        return {
            "vm_running": False,
            "launcher_running": False,
            "vm_pids": [],
            "helper_pids": [],
            "note": f"not macOS ({plat})",
        }
    exe = ps_bin or shutil.which("ps") or "/bin/ps"
    try:
        res = runner(
            [exe, "-axo", "pid=,args="],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "vm_running": False,
            "launcher_running": False,
            "vm_pids": [],
            "helper_pids": [],
            "note": f"ps failed: {_sanitize(str(exc))}",
        }
    if res.returncode != 0:
        return {
            "vm_running": False,
            "launcher_running": False,
            "vm_pids": [],
            "helper_pids": [],
            "note": f"ps exited {res.returncode}",
        }
    return parse_ps_output(res.stdout, app_name=app_name)


def probe_tcp(host: str, port: int, timeout: float = DEFAULT_TIMEOUT_S) -> tuple[bool, str]:
    """Attempt a bounded TCP connect to verify the forwarded SSH port is listening."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "ok"
    except OSError as exc:
        return False, _sanitize(exc.strerror or type(exc).__name__)


def probe_ssh(
    *,
    host: str,
    port: int,
    target: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    runner: ProcRunner = subprocess.run,
    ssh_bin: str | None = None,
) -> dict[str, Any]:
    """Run non-interactive SSH readiness check (`BatchMode=yes`, `StrictHostKeyChecking=yes`)."""
    exe = ssh_bin or shutil.which("ssh")
    if not exe:
        return {"checked": True, "ok": False, "status": "ssh-missing", "detail": "ssh not found on PATH"}
    connect_timeout = max(1, int(math.ceil(timeout)))
    argv = [
        exe,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "NumberOfPasswordPrompts=0",
    ]
    if target is not None:
        safe_target = validate_ssh_target(target)
        argv.extend(["--", safe_target, "true"])
    else:
        argv.extend(["-p", str(port), "--", host, "true"])
    try:
        res = runner(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=connect_timeout + 3.0,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"checked": True, "ok": False, "status": "timeout", "detail": "ssh timed out"}
    except OSError as exc:
        return {"checked": True, "ok": False, "status": "exec-error", "detail": _sanitize(str(exc))}

    if res.returncode == 0:
        return {"checked": True, "ok": True, "status": "ok", "detail": "ssh ready"}
    err = _sanitize(res.stderr or res.stdout)
    low = err.lower()
    if "host key verification failed" in low or "remote host identification has changed" in low:
        status = "host-key-unknown"
    elif "permission denied" in low:
        status = "auth-failed"
    else:
        status = "ssh-failed"
    return {"checked": True, "ok": False, "status": status, "detail": err or f"ssh exited {res.returncode}"}


def probe_status(
    *,
    app_path: Path = DEFAULT_APP_PATH,
    support_dir: Path = DEFAULT_SUPPORT_DIR,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    allow_non_loopback: bool = False,
    ssh_check: bool = False,
    ssh_target: str | None = None,
    platform_name: str | None = None,
    runner: ProcRunner = subprocess.run,
    ps_bin: str | None = None,
    ssh_bin: str | None = None,
    tcp_probe: Callable[[str, int, float], tuple[bool, str]] = probe_tcp,
) -> dict[str, Any]:
    """Return a structured read-only readiness snapshot for Try Omarchy."""
    timeout = validate_timeout(timeout)
    if not allow_non_loopback and not is_loopback_host(host):
        raise ValueError(f"refusing non-loopback host {host!r} without --allow-non-loopback")
    if ssh_target is not None:
        ssh_target = validate_ssh_target(ssh_target)

    plat = (platform_name or sys.platform).lower()
    installed = plat == "darwin" and app_path.is_dir()
    settings = inspect_settings(support_dir) if plat == "darwin" else {
        "support_dir_present": False,
        "storage_dir": None,
        "ssh_forward_port": None,
        "network_mode": None,
        "note": None,
    }
    effective_port = validate_port(
        port if port is not None else (settings["ssh_forward_port"] or DEFAULT_PORT)
    )
    procs = detect_vm_processes(
        app_name=app_path.name,
        platform_name=plat,
        runner=runner,
        ps_bin=ps_bin,
        timeout=max(timeout, 3.0),
    )

    tcp_ok = False
    tcp_detail = "vm not running"
    if procs["vm_running"]:
        tcp_ok, tcp_detail = tcp_probe(host, effective_port, timeout)

    ssh_result: dict[str, Any] = {"checked": False, "ok": None, "status": "skipped", "detail": ""}
    if ssh_check:
        if procs["vm_running"] and tcp_ok:
            ssh_result = probe_ssh(
                host=host,
                port=effective_port,
                target=ssh_target,
                timeout=timeout,
                runner=runner,
                ssh_bin=ssh_bin,
            )
        else:
            ssh_result = {
                "checked": False,
                "ok": False,
                "status": "skipped",
                "detail": "vm or tcp port not ready",
            }

    ready = bool(procs["vm_running"] and tcp_ok and (ssh_result["ok"] is True if ssh_check else True))
    if not installed:
        reason = "Try Omarchy.app not installed"
    elif not procs["vm_running"]:
        reason = "launcher open, VM not running" if procs["launcher_running"] else "Try Omarchy VM not running"
    elif not tcp_ok:
        reason = f"VM running, SSH port {host}:{effective_port} not reachable ({tcp_detail})"
    elif ssh_check and not ssh_result["ok"]:
        reason = f"SSH check failed ({ssh_result['status']}: {ssh_result['detail']})"
    else:
        reason = f"Try Omarchy VM running and reachable on {host}:{effective_port}"

    return {
        "ready": ready,
        "reason": reason,
        "platform": plat,
        "installed": installed,
        "app_path": str(app_path),
        "vm_running": procs["vm_running"],
        "launcher_running": procs["launcher_running"],
        "vm_pids": procs["vm_pids"],
        "host": host,
        "port": effective_port,
        "tcp_reachable": tcp_ok,
        "tcp_detail": tcp_detail,
        "ssh": ssh_result,
        "settings": settings,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ade-try-omarchy-status",
        description="Read-only readiness probe for the Try Omarchy Linux VM (opportunistic testing).",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    p.add_argument("--host", default=DEFAULT_HOST, help=f"Loopback host to probe (default: {DEFAULT_HOST}).")
    p.add_argument("--port", type=int, default=None, help=f"SSH forward port (default: settings.json or {DEFAULT_PORT}).")
    p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Probe timeout in seconds (default: {DEFAULT_TIMEOUT_S}, max: {MAX_TIMEOUT_S}).",
    )
    p.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Allow probing a non-loopback host (e.g., bridged VM IP).",
    )
    p.add_argument(
        "--ssh-check",
        action="store_true",
        help="Also run non-interactive `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes ... true`.",
    )
    p.add_argument(
        "--ssh-target",
        default=None,
        help="SSH host alias or user@host for --ssh-check (e.g. `omarchy`).",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = probe_status(
            host=args.host,
            port=args.port,
            timeout=args.timeout,
            allow_non_loopback=args.allow_non_loopback,
            ssh_check=args.ssh_check,
            ssh_target=args.ssh_target,
        )
    except ValueError as exc:
        print(f"ade-try-omarchy-status: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        state = "READY" if result["ready"] else "NOT-READY"
        print(f"{state}: {result['reason']}")
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
