"""Optional actual terminal smoke (Linux/macOS, Node with native TypeScript stripping)."""
import errno
import fcntl
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import termios
import time


def main():
    cli = Path(__file__).with_name("operator-inbox-cli.mts")
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 112, 0, 0))
    try:
        child = subprocess.Popen(["node", str(cli)], stdin=slave, stdout=slave, stderr=slave)
    finally:
        os.close(slave)
    buffer = b""

    def through(marker, timeout=2):
        nonlocal buffer
        deadline = time.monotonic() + timeout
        while marker not in buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                raise AssertionError(f"Did not see {marker!r}: {buffer!r}")
            try:
                chunk = os.read(master, 8192)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                chunk = b""
            assert chunk, (marker, buffer)
            buffer += chunk
        end = buffer.index(marker) + len(marker)
        observed, buffer = buffer[:end], buffer[end:]
        return observed

    def send(text):
        os.write(master, text)

    draft_prompt = b"Fictional draft (blank clears, /cancel cancels): "
    stale = b"partial fictional entry"
    try:
        assert b"Question 1 of 2" in through(b"Action: ")
        send(b"d\r")
        through(draft_prompt)
        send(stale)
        through(stale)
        send(b"\x1b[D" * 5)  # leave cursor mid-line, not at the end when authority expires
        screen = through(draft_prompt, 8)
        current = screen.split(b"Questions: unknown. This is not an empty queue.", 1)
        assert len(current) == 2 and stale not in current[-1], screen
        assert b"Fictional draft" in current[-1]  # keep input mode until Enter; never treat it as a command
        send(b"\r")
        assert b"Draft not saved" in through(b"Action: ")
        send(b"r\r")
        assert b"Draft (local only): empty" in through(b"Action: ")
        send(b"d\r")
        through(draft_prompt)
        send(b"sample kept draft\r")
        assert b'Draft (local only): "sample kept draft"' in through(b"Action: ")
        send(b"n\r")
        assert b"Question 2 of 2" in through(b"Action: ")
        send(b"p\r")
        assert b'Draft (local only): "sample kept draft"' in through(b"Action: ")
        send(b"x\r")
        assert b"Questions: unknown" in through(b"Action: ")
        send(b"q\r")
        assert b"sample kept draft" not in through(b"Scratch inbox closed.")
        assert child.wait(timeout=3) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(master)
    print("PASS local PTY: expiry clears a partially entered line; keyboard, draft and revoke work")


if __name__ == "__main__":
    main()
