"""Fence scheduler work from package replacement without locking SQLite shutdown writes."""

from contextlib import contextmanager
import fcntl
from pathlib import Path


@contextmanager
def turn_admission(home: Path, *, exclusive: bool = False):
    with (home / "turn-admission.lock").open("a") as lock:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
