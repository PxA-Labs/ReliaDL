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
session for one target meets at the same file.

A releasing session removes the directory again, so another one that is acquiring
can have it vanish at any step, and systems report that in different ways (ENOENT,
EEXIST, EINVAL on macOS, EACCES on Windows). Every error is therefore retried for
a bounded time. Only if it persists, and means that locks are not supported or the
directory cannot be written, does a session run unlocked, with a warning; anything
else is raised. A second session in the same process is refused regardless.
"""

from __future__ import annotations

import asyncio
import errno
import os
import random
import stat
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Generator, Iterator, Optional

from reliadl.exceptions import StorageError, TargetBusyError
from reliadl.logger import get_logger

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = get_logger("reliadl.session_lock")

LOCK_DIRECTORY = ".ReliaDL"
# How long an error is retried before it is believed.
_PATIENCE_SECONDS = 1.0
_MAX_DELAY_SECONDS = 0.05

# Errors that will not change by trying again.
_NO_LOCKS = {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
# Persistent errors from the lock call that mean the filesystem cannot lock.
_CANNOT_LOCK = _NO_LOCKS | {errno.ENOLCK, errno.EBADF, errno.EINVAL}
# Persistent errors from creating the lock file that mean it cannot be written.
_UNWRITABLE = {errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOSPC, errno.EDQUOT}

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


def _not_regular(path: Path) -> StorageError:
    return StorageError(f"{path} is not a regular file; remove it", path=str(path))


def blocked_directory(directory: Path) -> Optional[StorageError]:
    """The error if the state directory's name is taken, or leads somewhere we may not look."""
    if not os.path.lexists(directory):
        return None
    # os.stat, because is_dir() raises or answers False depending on the version.
    try:
        if stat.S_ISDIR(os.stat(directory).st_mode):
            return None
    except (FileNotFoundError, NotADirectoryError):
        pass  # a dangling link
    except OSError as err:
        return StorageError(f"Cannot open {directory}: {err}", path=str(directory), cause=err)
    return StorageError(f"{directory} is not a directory; remove it", path=str(directory))


def _open(path: Path) -> tuple[int, bool]:
    """Open the lock file, and say whether it existed."""
    if os.path.islink(path):
        raise StorageError(f"{path} is a symlink; remove it", path=str(path))
    if os.path.isdir(path):
        raise _not_regular(path)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        return os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600), False
    except FileExistsError:
        pass
    try:
        return os.open(path, flags), True
    except OSError as err:  # another user's, or a read-only disk: flock can do without
        if err.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        return os.open(path, flags & ~os.O_RDWR), True


def _lock(fd: int) -> bool:
    """Lock without waiting. False if someone else holds it; raises if it cannot tell."""
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        # msvcrt reports a held lock as EACCES or EDEADLK.
        if err.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
            return False
        raise
    return True


def _still_named(fd: int, path: Path) -> bool:
    """False once the path has been unlinked or replaced under the descriptor."""
    if sys.platform == "win32":
        return True  # an open file cannot be removed there
    try:
        named = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    opened = os.fstat(fd)
    return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)


def _certainly_missing(path: Path) -> bool:
    """False also if we may not look, as in another user's private directory."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _unlocked(event: str, path: Path, err: OSError) -> None:
    logger.warning(
        event,
        path=str(path),
        error=str(err),
        effect="not locked: do not run a second download, resume or clean for this file",
    )


class _Claim:
    """One attempt to hold a target's lock, and what has to be undone afterwards."""

    def __init__(self, target: Path, path: Path) -> None:
        self.target = target
        self.lock = TargetLock(path)
        self.fd: Optional[int] = None
        self.made: list[Path] = []  # directories created to hold the lock file
        self._created = False  # the lock file, by an attempt of this claim

    def _make_directory(self) -> None:
        directory = self.lock.path.parent
        missing = [p for p in self.lock.path.parents if not p.exists()]
        directory.mkdir(parents=True, exist_ok=True)
        self.made.extend(p for p in missing if p not in self.made)

    def _attempt(self, final: bool) -> bool:
        """One try. False to try again; errors are for the caller to judge."""
        self._make_directory()
        fd, existed = _open(self.lock.path)
        self._created = self._created or not existed
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _not_regular(self.lock.path)
            try:
                locked = _lock(fd)
            except OSError as err:
                if not (err.errno in _NO_LOCKS or final and err.errno in _CANNOT_LOCK):
                    raise
                _unlocked("session_lock.unsupported", self.lock.path, err)
                locked = True
            # A holder that is leaving may have removed the file we opened.
            if _still_named(fd, self.lock.path):
                if not locked:
                    raise _busy(self.target)
                self.fd, self.lock.leftover = fd, not self._created
                return True
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        return False

    def acquire(self) -> Generator[float, None, None]:
        """
        Take the lock, yielding how long to wait before each further attempt.

        The caller does the waiting, so that an event loop is never blocked.
        """
        deadline = time.monotonic() + _PATIENCE_SECONDS
        delay = 0.001
        while True:
            final = time.monotonic() >= deadline
            last: Optional[OSError] = None
            try:
                if self._attempt(final):
                    return
            except OSError as err:
                last = err
            if final:
                break
            yield delay * random.uniform(0.5, 1.0)
            delay = min(delay * 2, _MAX_DELAY_SECONDS)
        self._give_up(last)

    def _give_up(self, last: Optional[OSError]) -> None:
        """Return to run unlocked, or raise: whichever the last error calls for."""
        path = self.lock.path
        if last is None:  # replaced every time: others are busy with this target
            raise _busy(self.target)
        blocked = blocked_directory(path.parent)
        if blocked:
            raise blocked
        if last.errno in _UNWRITABLE and _certainly_missing(path):
            _unlocked("session_lock.unavailable", path, last)
            return
        raise StorageError(f"Could not lock {path}: {last}", path=str(path), cause=last) from last


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError as err:  # on Windows: someone else has it open, so it is theirs
        logger.debug("session_lock.not_removed", path=str(path), error=str(err))


def _release(claim: _Claim) -> None:
    fd, lock = claim.fd, claim.lock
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
    for directory in dict.fromkeys([lock.path.parent, *claim.made]):
        try:
            directory.rmdir()
        except OSError:
            pass  # not empty, or already gone


@contextmanager
def _claimed(target: Path) -> Iterator[_Claim]:
    target = target.resolve()
    path = lock_path(target)
    key = os.path.normcase(str(path))
    with _held_guard:
        if key in _held:
            raise _busy(target)
        _held.add(key)
    try:
        claim = _Claim(target, path)
        try:
            yield claim
        finally:
            _release(claim)
    finally:
        with _held_guard:
            _held.discard(key)


@contextmanager
def lock_target(target: Path) -> Iterator[TargetLock]:
    """
    Hold the one session allowed for ``target``.

    Raises:
        TargetBusyError: another session holds it.
        StorageError: the lock cannot be taken for a reason that is not safe to ignore.
    """
    with _claimed(target) as claim:
        for delay in claim.acquire():
            time.sleep(delay)
        yield claim.lock


@asynccontextmanager
async def lock_target_async(target: Path) -> AsyncIterator[TargetLock]:
    """:func:`lock_target` for an event loop: it waits between attempts without blocking."""
    with _claimed(target) as claim:
        for delay in claim.acquire():
            await asyncio.sleep(delay)
        yield claim.lock
