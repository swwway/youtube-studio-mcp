"""One edit of the channel at a time, also when every client session runs a server of its own."""
from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class Busy(Exception):
    pass


@contextmanager
def alone(path: Path, wait_s: float) -> Iterator[None]:
    """The system drops the lock together with the process, so a killed server leaves nothing locked."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Busy(f'another edit of this channel is still running after {wait_s:g} s. Nothing was done: try again') from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)
