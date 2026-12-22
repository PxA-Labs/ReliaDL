"""
One session per download target.

``download``, ``resume`` and ``clean`` each take this lock before they touch
anything of a target's, and keep it until the file has its final name and the
state is gone. A second one fails at once.

The lock is on a file of its own, ``.ReliaDL/<name>.lock`` beside the output,
because ``<output>.part`` is unlinked, recreated and renamed while a session
runs, and a lock on it would stay with a file that no longer has that name. The
lock file is only removed by whoever holds it, so after locking it is enough to
check that the path still names the locked file. The kernel drops the lock when a
process dies: a lock file left by a crash blocks nothing and is taken over.

The directory is fixed rather than the configured state directory, so that every
session for one target meets at the same file. Where locks are not supported (some
network filesystems), or the file cannot be created, sessions run unlocked; a
second one in the same process is still refused.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from reliadl.exceptions import StorageError, TargetBusyError
from reliadl.logger import get_logger

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = get_logger("reliadl.session_lock")

LOCK_DIRECTORY = ".ReliaDL"
_ATTEMPTS = 100

# Lock paths this process holds. Where flock is emulated with per-process record
# locks (NFS), the kernel would grant a second one, and closing its descriptor
# would drop the first.
_held: set[str] = set()
_held_guard = threading.Lock()


@dataclass
class TargetLock:
    path: Path
    leftover: bool = False  # the file was there before: its session did not finish
    keep: bool = False  # set to leave the file behind on release


def lock_path(target: Path) -> Path:
    # Resolved, so that every spelling of a target meets at one file.
    target = target.resolve()
    return target.parent / LOCK_DIRECTORY / f"{target.name}.lock"


def _busy(target: Path) -> TargetBusyError:
    return TargetBusyError(
        f"Another ReliaDL download, resume or clean is using {target}; nothing was changed. "
        "Wait for it to finish, or stop it",
        path=str(target),
    )


def _open(path: Path) -> tuple[int, bool]:
    """Open the lock file, and say whether it existed."""
    if os.path.islink(path):
        raise StorageError(f"{path} is a symlink; remove it", path=str(path))
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        return os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644), False
    except FileExistsError:
        pass
    try:
        return os.open(path, flags), True
    except PermissionError:  # another user's; a local flock needs no write access
        return os.open(path, flags & ~os.O_RDWR), True


def _lock(fd: int) -> bool:
    """Lock without waiting. False if someone else holds it."""
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        if err.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
            return False
        logger.debug("session_lock.unsupported", error=str(err))
    return True


def _still_named(fd: int, path: Path) -> bool:
    """False once the path has been unlinked or replaced under the descriptor."""
    if sys.platform == "win32":
        return True  # an open file cannot be removed there
    try:
        named = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    opened = os.fstat(fd)
    return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)


def _acquire(path: Path, target: Path, made: list[Path]) -> tuple[Optional[int], bool]:
    """A locked descriptor, or None where there can be no lock file."""
    for _ in range(_ATTEMPTS):
        try:
            missing = [p for p in path.parents if not p.exists()]
            path.parent.mkdir(parents=True, exist_ok=True)
            made.extend(p for p in missing if p not in made)
            fd, existed = _open(path)
        except FileNotFoundError:
            continue  # a finishing session removed the directory under us
        except OSError as err:
            logger.debug("session_lock.unavailable", path=str(path), error=str(err))
            return None, False
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise StorageError(f"{path} is not a regular file; remove it", path=str(path))
            if not _lock(fd):
                raise _busy(target)
            if _still_named(fd, path):
                return fd, existed
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)  # its holder removed it between our open and our lock
    raise _busy(target)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError as err:  # on Windows: someone else has it open, so it is theirs
        logger.debug("session_lock.not_removed", path=str(path), error=str(err))


def _release(fd: Optional[int], lock: TargetLock, made: list[Path]) -> None:
    if fd is not None:
        if sys.platform == "win32":
            os.close(fd)
            if not lock.keep:
                _remove(lock.path)
        else:
            # Removed while still locked, so that whoever opened it meanwhile
            # finds the path changed once it gets the lock.
            if not lock.keep and _still_named(fd, lock.path):
                _remove(lock.path)
            os.close(fd)
    # The state directory, and directories made only to hold the lock. rmdir
    # leaves any that are in use.
    for directory in dict.fromkeys([lock.path.parent, *made]):
        try:
            directory.rmdir()
        except OSError:
            pass


@contextmanager
def lock_target(target: Path) -> Iterator[TargetLock]:
    """
    Hold the one session allowed for ``target``.

    Raises:
        TargetBusyError: another session holds it.
        StorageError: something other than a regular file is at the lock path.
    """
    target = target.resolve()
    path = lock_path(target)
    key = os.path.normcase(str(path))
    with _held_guard:
        if key in _held:
            raise _busy(target)
        _held.add(key)
    try:
        made: list[Path] = []
        fd, leftover = _acquire(path, target, made)
        lock = TargetLock(path, leftover=leftover)
        try:
            yield lock
        finally:
            _release(fd, lock, made)
    finally:
        with _held_guard:
            _held.discard(key)
