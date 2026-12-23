"""
Looking at files without taking "may not look" for "not there".

``Path.exists``, ``is_file`` and friends raise PermissionError on a path that may
not be looked at up to Python 3.13 and answer False from 3.14. Taken for
"missing", that hides a saved session or lets it be overwritten.
"""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Optional

from reliadl.exceptions import StorageError


def stat_if_present(path: Path, *, follow_symlinks: bool = True) -> Optional[os.stat_result]:
    """
    ``os.stat``, or None if there is nothing under that name.

    Raises:
        StorageError: whether there is something cannot be told.
    """
    try:
        return os.stat(path) if follow_symlinks else os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as err:
        raise StorageError(f"Cannot look at {path}: {err}", path=str(path), cause=err) from err


def exists(path: Path) -> bool:
    return stat_if_present(path) is not None


def is_file(path: Path) -> bool:
    found = stat_if_present(path)
    return found is not None and stat.S_ISREG(found.st_mode)


def is_dir(path: Path) -> bool:
    found = stat_if_present(path)
    return found is not None and stat.S_ISDIR(found.st_mode)


def resume_command(state_path: Path) -> str:
    """The command that resumes ``state_path``, quoted so that it can be pasted."""
    # cmd.exe takes single quotes literally, so shlex does not work there.
    quote = (lambda arg: subprocess.list2cmdline([arg])) if os.name == "nt" else shlex.quote
    return f"reliadl resume --state-file {quote(str(state_path))}"
