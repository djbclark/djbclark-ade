#!/usr/bin/env python3
"""Acquire an exclusive non-blocking flock on <state_dir>/daemon.lock and exec target daemon."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import stat
import sys

EXIT_LOCKED = 75


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = list(args.argv)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd or not Path(cmd[0]).is_absolute():
        sys.stderr.write("ade_coord_flock_exec: absolute command path required\n")
        return 2

    state_dir = Path(args.state_dir)
    if not state_dir.is_absolute():
        sys.stderr.write("ade_coord_flock_exec: absolute state_dir required\n")
        return 2
    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = os.lstat(state_dir)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        sys.stderr.write("ade_coord_flock_exec: state_dir untrusted\n")
        return 2
    os.chmod(state_dir, 0o700)

    lock_path = state_dir / "daemon.lock"
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    fd = os.open(lock_path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return EXIT_LOCKED
    except OSError:
        os.close(fd)
        return 1

    os.chmod(lock_path, 0o600)
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    os.set_inheritable(fd, True)
    os.execv(cmd[0], cmd)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
