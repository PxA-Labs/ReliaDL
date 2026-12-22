"""
An advisory lock on ``<output>.part`` that says a download is using it.

A session holds it shared for as long as it runs, including while the finished
file is being verified, when no descriptor of the writer is open any more.
``reliadl clean`` needs it exclusively before it deletes anything, so it cannot
pull the files away from under a running download. The kernel drops the lock when
the process dies, so there is never a stale one.

Windows needs no lock: it refuses to delete a file that is open.
"""

from __future__ import annotations

import errno
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from reliadl.logger import get_logger

if sys.platform != "win32":
    import fcntl

logger = get_logger("reliadl.part_lock")


class PartFileInUse(Exception):
    """A running download holds the partial file."""


@contextmanager
def hold_part_file(path: Path) -> Iterator[None]:
    """Mark ``path`` as in use by this session. Never fails: the lock is advisory."""
    if sys.platform == "win32":
        yield
        return
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY)
        # Blocks only while `clean` is deciding, which takes milliseconds.
        fcntl.flock(fd, fcntl.LOCK_SH)
    except OSError as err:  # some network filesystems have no locks
        logger.debug("part_lock.unavailable", path=str(path), error=str(err))
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def claim_part_file(path: Path) -> Iterator[None]:
    """
    Keep downloads off ``path`` while the caller deletes it; it may not exist.

    Raises:
        PartFileInUse: a running download holds it.
    """
    if sys.platform == "win32":
        yield
        return
    flags = getattr(os, "O_NOFOLLOW", 0)
    try:
        try:
            fd = os.open(path, os.O_RDWR | flags)  # NFS wants write access to lock exclusively
        except PermissionError:
            fd = os.open(path, os.O_RDONLY | flags)
    except FileNotFoundError:
        yield
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            if err.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise PartFileInUse(str(path)) from err
            # No locks on this filesystem, so no download could have taken one.
            logger.debug("part_lock.unavailable", path=str(path), error=str(err))
        yield
    finally:
        os.close(fd)
