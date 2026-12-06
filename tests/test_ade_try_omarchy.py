"""Unit tests for bin/ade_try_omarchy.py and bin/ade-try-omarchy-status (no live VM launches)."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
import ade_try_omarchy as ato


def _fake_completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_parse_ps_output_distinguishes_launcher_from_qemu_vm():
    launcher_only = (
        "  123 /Applications/Try Omarchy.app/Contents/MacOS/omarchy-vm-helper\n"
        "  456 /bin/bash\n"
        "  457 zsh -c echo /Applications/Try Omarchy.app/Contents/Resources/qemu/bin/qemu-system-aarch64\n"
    )
    res = ato.parse_ps_output(launcher_only)
    assert res["launcher_running"] is True
    assert res["vm_running"] is False
    assert res["helper_pids"] == [123]
    assert res["vm_pids"] == []

    with_qemu = (
        launcher_only
        + "  789 /Applications/Try Omarchy.app/Contents/Resources/qemu/bin/qemu-system-aarch64 -accel hvf\n"
        + "  999 /opt/homebrew/bin/qemu-system-aarch64 -M virt\n"
    )
    res2 = ato.parse_ps_output(with_qemu)
    assert res2["vm_running"] is True
    assert res2["vm_pids"] == [789]
    assert res2["helper_pids"] == [123]


def test_inspect_settings_reads_storage_location_and_ssh_port(tmp_path):
    support = tmp_path / "Try Omarchy"
    vm_dir = tmp_path / "custom-vm"
    support.mkdir()
    vm_dir.mkdir()
    (support / "storage-location.json").write_text(
        json.dumps({"schemaVersion": 1, "settings": {"storageRoot": str(vm_dir)}})
    )
    (vm_dir / "settings.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "settings": {
                    "networkMode": "nat",
                    "portForwards": [
                        {"hostPort": 8080, "guestPort": 80, "enabled": True},
                        {"hostPort": 2229, "guestPort": 22, "enabled": True},
                    ],
                },
            }
        )
    )
    info = ato.inspect_settings(support)
    assert info["support_dir_present"] is True
    assert info["storage_dir"] == str(vm_dir)
    assert info["ssh_forward_port"] == 2229
    assert info["network_mode"] == "nat"
    assert info["note"] is None


def test_inspect_settings_refuses_symlinks_and_oversized_files(tmp_path):
    support = tmp_path / "Try Omarchy"
    support.mkdir()
    secret = tmp_path / "secret.json"
    secret.write_text('{"storageRoot": "/etc"}')
    (support / "storage-location.json").symlink_to(secret)
    info = ato.inspect_settings(support)
    assert "symlink" in (info["note"] or "")

    (support / "storage-location.json").unlink()
    (support / "settings.json").write_bytes(b"{" + b" " * (ato.MAX_SETTINGS_BYTES + 10) + b"}")
    info2 = ato.inspect_settings(support)
    assert "limit" in (info2["note"] or "")


def test_probe_status_ready_with_real_loopback_listener(tmp_path):
    app = tmp_path / "Try Omarchy.app"
    app.mkdir()
    support = tmp_path / "support"
    support.mkdir()

    def fake_runner(argv, **kwargs):
        assert kwargs.get("shell") is not True
        if argv[0].endswith("ps"):
            return _fake_completed(
                0,
                stdout=(
                    "101 /Applications/Try Omarchy.app/Contents/MacOS/omarchy-vm-helper\n"
                    "102 /Applications/Try Omarchy.app/Contents/Resources/qemu-system-aarch64 -accel hvf\n"
                ),
            )
        assert "BatchMode=yes" in argv
        assert "StrictHostKeyChecking=yes" in argv
        return _fake_completed(0)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        res = ato.probe_status(
            app_path=app,
            support_dir=support,
            host="127.0.0.1",
            port=port,
            timeout=1.0,
            ssh_check=True,
            ssh_target="omarchy",
            platform_name="darwin",
            runner=fake_runner,
            ps_bin="/bin/ps",
            ssh_bin="/usr/bin/ssh",
        )
        assert res["ready"] is True
        assert res["vm_running"] is True
        assert res["tcp_reachable"] is True
        assert res["ssh"]["ok"] is True


def test_probe_status_non_darwin_and_closed_port_return_not_ready(tmp_path):
    res_linux = ato.probe_status(app_path=tmp_path / "none", platform_name="linux")
    assert res_linux["ready"] is False
    assert res_linux["installed"] is False
    assert res_linux["vm_running"] is False

    app = tmp_path / "Try Omarchy.app"
    app.mkdir()
    res_closed = ato.probe_status(
        app_path=app,
        support_dir=tmp_path / "absent",
        host="127.0.0.1",
        port=2222,
        platform_name="darwin",
        runner=lambda argv, **kw: _fake_completed(
            0,
            stdout="202 /Applications/Try Omarchy.app/Contents/Resources/qemu-system-aarch64 -accel hvf\n",
        ),
        ps_bin="/bin/ps",
        tcp_probe=lambda h, p, t: (False, "Connection refused"),
    )
    assert res_closed["ready"] is False
    assert res_closed["vm_running"] is True
    assert res_closed["tcp_reachable"] is False


def test_probe_ssh_classifies_host_key_and_rejects_option_injection():
    res = ato.probe_ssh(
        host="127.0.0.1",
        port=2222,
        target="omarchy",
        runner=lambda argv, **kw: _fake_completed(255, stderr="Host key verification failed.\n"),
        ssh_bin="/usr/bin/ssh",
    )
    assert res["ok"] is False
    assert res["status"] == "host-key-unknown"

    with pytest.raises(ValueError, match="unsafe ssh target"):
        ato.validate_ssh_target("-oProxyCommand=id")

    with pytest.raises(ValueError, match="non-loopback"):
        ato.probe_status(host="192.168.1.50", platform_name="darwin")


def test_cli_wrapper_refuses_non_loopback_with_exit_2():
    r = subprocess.run(
        [sys.executable, str(REPO / "bin" / "ade-try-omarchy-status"), "--host", "10.0.0.5"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert r.returncode == 2
    assert "non-loopback" in r.stderr
