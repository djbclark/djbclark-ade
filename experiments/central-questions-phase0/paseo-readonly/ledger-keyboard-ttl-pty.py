"""Delayed real-entry regression for the synthetic ledger terminal editor (Unix)."""
from concurrent.futures import ThreadPoolExecutor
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

CLI = Path(__file__).with_name("ledger-keyboard-cli.mts")
NOTICE = b"Unfinished draft discarded."
UNKNOWN = b"Questions: unknown. This is not an empty queue."
PROMPT = b"Action: "
DRAFT_PROMPT = b"Fictional draft (/cancel to cancel): "
STALE = b"discard this fictional partial"


class Reader:
    def __init__(self, fd):
        self.fd = fd
        self.buffer = b""

    def through(self, marker, timeout=3):
        deadline = time.monotonic() + timeout
        while marker not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                raise AssertionError(f"Missing {marker!r}: {self.buffer!r}")
            try:
                chunk = os.read(self.fd, 8192)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                chunk = b""
            assert chunk, (marker, self.buffer)
            self.buffer += chunk
        end = self.buffer.index(marker) + len(marker)
        observed, self.buffer = self.buffer[:end], self.buffer[end:]
        return observed


def pty_case(recheck):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 108, 0, 0))
    try:
        child = subprocess.Popen(["node", str(CLI)], stdin=slave, stdout=slave, stderr=slave)
    finally:
        os.close(slave)
    screen = Reader(master)
    send = lambda data: os.write(master, data)
    try:
        assert b"Question 1 of 2" in screen.through(PROMPT)
        if recheck:
            send(b"d\r")
            screen.through(DRAFT_PROMPT)
            send(b"previous local draft\r")
            assert b'"previous local draft"' in screen.through(PROMPT)

        send(b"d\r")
        screen.through(DRAFT_PROMPT)
        send(STALE)
        screen.through(STALE)
        send(b"\x1b[D" * 4)
        expired = screen.through(PROMPT, 8)
        assert UNKNOWN in expired and NOTICE in expired
        assert STALE not in expired.split(UNKNOWN, 1)[1]
        assert DRAFT_PROMPT not in expired.split(UNKNOWN, 1)[1]

        if recheck:
            # Stale Enter after the cancellation is harmless; the old draft
            # cannot be yanked into the new command reader's input.
            send(b"\x19\r")
            blank = screen.through(PROMPT)
            assert UNKNOWN in blank and STALE not in blank and b"Draft kept" not in blank
            send(b"r\r")
            ready = screen.through(PROMPT)
            assert b"Question 1 of 2" in ready and b'"previous local draft"' in ready
            assert STALE not in ready
        send(b"q\r")  # on the other run this is the very first key after expiry
        assert STALE not in screen.through(b"Scratch ledger inbox closed.")
        assert child.wait(timeout=3) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(master)


def pipe_case():
    with subprocess.Popen(
        ["node", str(CLI), "--plain"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        screen = Reader(child.stdout.fileno())

        def send(data):
            child.stdin.write(data)
            child.stdin.flush()

        try:
            screen.through(b"q Quit")
            send(b"d\n")
            screen.through(b"One fictional line only.")
            send(STALE)  # no newline; held in the old readline input buffer
            expired = screen.through(NOTICE, 8)
            assert UNKNOWN in expired
            send(b"r\n")
            checked = screen.through(b"Draft (local only): empty")
            assert b"Question 1 of 2" in checked and STALE not in checked
            send(b"q\n")
            assert child.wait(timeout=3) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


if __name__ == "__main__":
    with ThreadPoolExecutor(max_workers=3) as executor:
        a, b, c = executor.submit(pty_case, True), executor.submit(pty_case, False), executor.submit(pipe_case)
        for fixture in (a, b, c):
            fixture.result()
    print("PASS expired editor returns to commands; stale terminal/pipe input discarded; first recheck and quit work")
