"""Narrow local Linux fixture process lifecycle for the approval-failover canary.

This module deliberately does not implement the scenario controller. It can
start pinned, foreground fixture executables under one private /var/tmp root,
record their process handles, stop only those handles, and remove that root
after its registered loopback ports are closed. It never uses SSH, sudo,
firewall tools, Tailscale, or a service manager.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import time

import xhost_preflight as xp


FIXTURE_RE = re.compile(r"approval-failover-[0-9a-f]{12}\Z")
ROLE_IDS = frozenset(("A", "B", "C", "W"))
PORTS = range(20000, 32001)
IS_LINUX = sys.platform == "linux"


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _port_open(port: int, timeout: float = 0.2) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class LocalFixtureController:
    """Own processes and ports for a single isolated Linux fixture directory."""

    def __init__(self, fixture_id: str, root: str | os.PathLike[str]):
        if not IS_LINUX:
            raise RuntimeError("local fixture controller requires Linux")
        if not isinstance(fixture_id, str) or not FIXTURE_RE.fullmatch(fixture_id):
            raise ValueError("invalid fixture id")
        expected = Path("/var/tmp") / fixture_id
        supplied = Path(root)
        if supplied != expected:
            raise ValueError("fixture root must be the exact /var/tmp fixture path")
        self.fixture_id = fixture_id
        self.root = expected
        self.pid_dir = self.root / "pids"
        self.port_file = self.root / "ports.json"

    def prepare(self) -> None:
        """Create a new private root; refuse pre-existing paths or symlinks."""
        if self.root.exists() or self.root.is_symlink():
            raise FileExistsError("fixture root already exists")
        self.root.mkdir(mode=0o700)
        os.chmod(self.root, 0o700)
        self.pid_dir.mkdir(mode=0o700)
        self._write_ports([])

    def _assert_root(self) -> None:
        if self.root.is_symlink() or not self.root.is_dir():
            raise RuntimeError("fixture root is missing or not a directory")
        if self.root.resolve(strict=True) != self.root.parent.resolve(strict=True) / self.fixture_id:
            raise RuntimeError("fixture root path is not canonical")
        if self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise PermissionError("fixture root ownership or mode is unsafe")

    @staticmethod
    def _read_private_json(path: Path) -> dict:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077):
                raise PermissionError("private fixture record ownership or mode is unsafe")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = -1
                value = json.load(stream)
        finally:
            if fd >= 0:
                os.close(fd)
        if not isinstance(value, dict):
            raise ValueError("fixture record must be an object")
        return value

    def _write_ports(self, ports: list[int]) -> None:
        payload = json.dumps({"fixture_id": self.fixture_id, "ports": sorted(set(ports))})
        tmp = self.root / ".ports.json.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.port_file)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _read_ports(self) -> list[int]:
        self._assert_root()
        data = self._read_private_json(self.port_file)
        ports = data.get("ports") if isinstance(data, dict) else None
        if (set(data) != {"fixture_id", "ports"} or data["fixture_id"] != self.fixture_id
                or not isinstance(ports, list)
                or any(type(p) is not int or p not in PORTS for p in ports)
                or len(ports) != len(set(ports))):
            raise ValueError("fixture port registry is invalid")
        return ports

    def start(self, *, name: str, role: str, argv: list[str], executable_sha256: str,
              ports: list[int] | None = None) -> dict:
        """Start one foreground executable after checking its artifact pin.

        Arguments are passed directly (never through a shell). The caller must
        provide the fixture id in argv so the existing process ownership check
        can bind the resulting handle to this fixture.
        """
        self._assert_root()
        if (self.pid_dir.is_symlink() or not self.pid_dir.is_dir()
                or self.pid_dir.stat().st_uid != os.getuid() or self.pid_dir.stat().st_mode & 0o077):
            raise PermissionError("process record directory ownership or mode is unsafe")
        if not name.isidentifier() or not isinstance(role, str) or not role.isidentifier():
            raise ValueError("invalid process identity")
        if (self.pid_dir / f"{name}.json").exists() or (self.pid_dir / f"{name}.json").is_symlink():
            raise FileExistsError("process name already has a record")
        if (not isinstance(argv, list) or not argv or any(not isinstance(x, str) for x in argv)
                or self.fixture_id not in argv):
            raise ValueError("argv must name this fixture id")
        if (not isinstance(executable_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", executable_sha256)):
            raise ValueError("invalid executable SHA-256 pin")
        executable = Path(argv[0])
        if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("pinned executable must be an executable absolute file")
        if _digest(executable) != executable_sha256:
            raise ValueError("executable SHA-256 does not match pin")
        ports = [] if ports is None else ports
        if (not isinstance(ports, list) or any(type(p) is not int or p not in PORTS for p in ports)
                or len(ports) != len(set(ports))):
            raise ValueError("invalid fixture port list")
        registered = self._read_ports()
        if set(registered) & set(ports) or any(_port_open(port) for port in ports):
            raise RuntimeError("fixture port is already registered or has a loopback listener")

        logs = self.root / "logs"
        logs.mkdir(mode=0o700, exist_ok=True)
        log_fd = os.open(logs / f"{name}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(log_fd, "wb") as log:
                proc = subprocess.Popen(argv, cwd=self.root, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT,
                                        close_fds=True, shell=False, start_new_session=True)
            try:
                record = xp.record_process(str(self.pid_dir), self.fixture_id, role, name, proc.pid)
            except BaseException:
                # This Popen handle proves this is the process just created here.
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                raise
            if proc.poll() is not None:
                raise RuntimeError("fixture process exited during startup; retain root for inspection")
        except BaseException:
            raise
        self._write_ports(registered + ports)
        return record

    def start_roles(self, specifications: dict[str, list[dict]]) -> dict[str, list[dict]]:
        """Start explicitly pinned processes grouped by fixture role.

        Each entry has exactly ``name``, ``argv``, ``executable_sha256`` and
        optional ``ports``. A later startup failure stops earlier owned
        processes but retains the fixture directory and records for diagnosis.
        """
        if not isinstance(specifications, dict) or not specifications:
            raise ValueError("role process specifications must be a non-empty object")
        if set(specifications) - ROLE_IDS:
            raise ValueError("unknown fixture role")
        names = set()
        ports = set()
        for role, entries in specifications.items():
            if not isinstance(entries, list) or not entries:
                raise ValueError("each fixture role needs at least one process")
            for entry in entries:
                if (not isinstance(entry, dict)
                        or set(entry) not in ({"name", "argv", "executable_sha256"},
                                              {"name", "argv", "executable_sha256", "ports"})):
                    raise ValueError("invalid role process specification")
                name = entry["name"]
                if not isinstance(name, str) or not name.isidentifier() or name in names:
                    raise ValueError("role process names must be unique identifiers")
                names.add(name)
                entry_ports = entry.get("ports", [])
                if (not isinstance(entry_ports, list)
                        or any(type(p) is not int or p not in PORTS for p in entry_ports)
                        or ports.intersection(entry_ports) or len(entry_ports) != len(set(entry_ports))):
                    raise ValueError("role process ports must be unique fixture ports")
                ports.update(entry_ports)
        started: dict[str, list[dict]] = {}
        try:
            for role in ("A", "B", "C", "W"):
                for entry in specifications.get(role, []):
                    record = self.start(role=role, **entry)
                    started.setdefault(role, []).append(record)
        except Exception:
            try:
                self.stop_all()
            except Exception as cleanup_error:
                raise RuntimeError(
                    "role startup failed and owned-process rollback was incomplete; retain fixture root"
                ) from cleanup_error
            raise
        return started

    def stop_all(self, *, grace: float = 4.0) -> list[dict]:
        """Stop recorded fixture processes; any ambiguous record aborts cleanup."""
        self._assert_root()
        if (self.pid_dir.is_symlink() or not self.pid_dir.is_dir()
                or self.pid_dir.stat().st_uid != os.getuid() or self.pid_dir.stat().st_mode & 0o077):
            raise RuntimeError("process record directory is missing or unsafe")
        results = []
        for path in sorted(self.pid_dir.glob("*.json")):
            record = self._read_private_json(path)
            pid = record.get("pid") if isinstance(record, dict) else None
            if type(pid) is not int or pid <= 1:
                raise RuntimeError("invalid process record; refusing cleanup")
            started = xp._ps(pid, "lstart")
            command = xp._ps(pid, "command")
            if not started and not command:
                results.append({"name": record.get("name"), "result": "already-exited"})
                continue
            if not xp.owns(record, self.fixture_id):
                raise RuntimeError("process ownership changed; refusing further cleanup")
            state = xp.stop_owned(record, self.fixture_id, grace=grace)
            if state not in ("stopped", "killed"):
                raise RuntimeError("owned process did not stop cleanly")
            results.append({"name": record["name"], "result": state})
        return results

    def cleanup(self, *, grace: float = 4.0) -> dict:
        """Stop owned processes, verify loopback ports, then remove only this root."""
        self._assert_root()
        stopped = self.stop_all(grace=grace)
        ports = self._read_ports()
        if any(_port_open(port) for port in ports):
            raise RuntimeError("registered loopback port remains open; fixture root retained")
        # The controller never changes host services, routes, firewall, or
        # Tailscale. It cannot attest that external actors left them unchanged.
        root = self.root
        if (root.is_symlink()
                or root.resolve(strict=True) != root.parent.resolve(strict=True) / self.fixture_id):
            raise RuntimeError("fixture root changed; refusing removal")
        shutil.rmtree(root)
        return {"fixture_id": self.fixture_id, "stopped": stopped,
                "ports_closed": ports, "root_removed": not root.exists(),
                "host_baseline": "not_observed"}
