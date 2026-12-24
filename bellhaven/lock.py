"""One copy at a time. The operating system drops the lock if the program crashes, so nothing has to be cleaned up."""

from pathlib import Path
from typing import IO

try:
    import fcntl
except ImportError:  # Windows
    import msvcrt

    def _take(file: IO) -> None:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
else:

    def _take(file: IO) -> None:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def hold(path: str | Path) -> IO | None:
    """Lock a file for as long as the returned handle stays open. None if another program already holds it."""
    file = open(path, "a+")  # noqa: SIM115 - stays open for as long as the lock is needed
    try:
        _take(file)
    except OSError:
        file.close()
        return None
    return file
