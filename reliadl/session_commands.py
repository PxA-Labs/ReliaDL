"""
Saved download sessions: reading them, summarising them and removing them.

``status`` and ``inspect-state`` only ever read. ``clean`` is the one command that
deletes, and it chooses what to delete from the target's name alone: a state file
is read to check that the session belongs to that target, never to learn a path.
"""

from __future__ import annotations

import argparse
import os
import shlex
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from reliadl.config import format_size
from reliadl.download_engine import PART_SUFFIX
from reliadl.exceptions import ReliaDLError, StateCorruptedError, StateNotFoundError, TargetBusyError
from reliadl.fs import is_dir, is_file
from reliadl.logger import redact_credentials
from reliadl.models import DownloadState
from reliadl.session_lock import blocked_directory, lock_target
from reliadl.state_manager import StateManager

# What a damaged or foreign file raises while being parsed or summarised.
MALFORMED = (AttributeError, KeyError, TypeError, ValueError)


def load_state_readonly(state_path: Path) -> tuple[DownloadState, bool]:
    """Read a saved session, or its backup, leaving both as they are."""
    return StateManager().load_readonly(state_path)


def state_report(state_path: Path, state: DownloadState, recovered: bool) -> dict[str, Any]:
    """
    Build the JSON-serializable report for a state file.

    ``DownloadState`` does not validate field types, so the conversions here
    double as the check that a parseable file is actually usable.
    """
    file_size = int(state.file_size)
    if file_size < 0:
        raise ValueError(f"file_size is negative: {file_size}")
    statistics = state.statistics
    bytes_total = int(statistics.bytes_total) if statistics is not None else 0
    completed = state.completed_chunks

    return {
        "state_file": str(state_path),
        "version": state.version,
        "download_id": state.download_id,
        "url": state.url,
        "target_path": state.target_path,
        "output_path": state.output_path,
        "status": state.status.value,
        "file_size": file_size,
        "bytes_total": bytes_total if bytes_total > 0 else file_size,
        # Counted from chunk status, which is what a resume goes by.
        "bytes_downloaded": sum(c.size for c in completed),
        "total_chunks": state.total_chunks,
        "completed_chunks": len(completed),
        "pending_chunks": len(state.pending_chunks),
        "failed_chunks": len(state.failed_chunks),
        "abandoned_chunks": len(state.abandoned_chunks),
        "retry_count": sum(int(c.retries) for c in state.chunks),
        "failures": [
            {"chunk_index": c.index, "message": c.error} for c in state.chunks if c.error
        ],
        "created_at": state.created_at.isoformat(sep=" "),
        "updated_at": state.updated_at.isoformat(sep=" "),
        "recovered_from_backup": recovered,
    }


@dataclass(frozen=True)
class SessionPaths:
    """Where the engine keeps the files of one target's session."""

    target: Path
    state: Path
    backup: Path
    part: Path


def session_paths(target: Path, manager: StateManager) -> SessionPaths:
    # Resolved, as the engine resolves its output, so the recorded paths compare.
    target = target.resolve()
    state = manager.get_state_path(target)
    return SessionPaths(
        target=target,
        state=state,
        backup=state.with_name(f"{state.name}.bak"),
        part=target.with_name(target.name + PART_SUFFIX),
    )


# ── status ─────────────────────────────────────────────────────────────────


def _summary(state_path: Path) -> dict[str, Any]:
    state, recovered = load_state_readonly(state_path)
    data = state_report(state_path, state, recovered)
    size = data["file_size"]
    data["percent"] = 100.0 * data["bytes_downloaded"] / size if size else 0.0
    data["saved"] = state.updated_at.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    return data


def _status_of_target(target: Path, manager: StateManager) -> int:
    paths = session_paths(target, manager)
    blocked = blocked_directory(paths.state.parent)
    if blocked:
        print(f"[ERROR] {blocked.message}")
        return 1
    if not is_file(paths.state) and not is_file(paths.backup):
        print(f"No saved session for {paths.target}")
        if is_file(paths.part):
            print(f"{paths.part} exists, but no state file ties it to a session.")
        return 1
    try:
        data = _summary(paths.state)
    except (ReliaDLError, *MALFORMED) as err:
        print(f"[ERROR] Saved session of {paths.target} is unreadable: {err}")
        return 1
    if Path(data["target_path"]) != paths.target:
        print(f"[ERROR] {paths.state} records a session for {data['target_path']}, not {paths.target}")
        return 1
    print(f"Target     : {paths.target}")
    print(f"Status     : {data['status']} (as last saved)")
    print(
        f"Progress   : {data['percent']:.1f}%  {format_size(data['bytes_downloaded'])} of "
        f"{format_size(data['file_size'])}, {data['completed_chunks']}/{data['total_chunks']} chunks"
    )
    print(f"Last saved : {data['saved']}")
    print(f"Source     : {redact_credentials(data['url'])}")
    if data["recovered_from_backup"]:
        print("Note       : the state file is unusable; this is its backup (nothing modified)")
    print(f"Resume     : reliadl resume --state-file {shlex.quote(str(paths.state))}")
    return 0


def _status_of_directory(directory: Path, manager: StateManager) -> int:
    state_dir = directory.resolve() / manager.default_state_dir
    blocked = blocked_directory(state_dir)
    if blocked:
        print(f"[ERROR] {blocked.message}")
        return 1
    # scandir, because glob finds nothing in a directory that may not be read.
    try:
        with os.scandir(state_dir) as entries:
            names = {
                entry.name.removesuffix(".bak")
                for entry in entries
                if entry.name.endswith((".state", ".state.bak"))
            }
    except (FileNotFoundError, NotADirectoryError):
        names = set()
    if not names:
        print(f"No saved sessions in {directory.resolve()}")
        return 0
    failed = 0
    for name in sorted(names):
        target = name.removesuffix(".state")
        try:
            data = _summary(state_dir / name)
        except (ReliaDLError, *MALFORMED) as err:
            failed += 1
            print(f"{target}  unreadable: {err}")
            continue
        print(
            f"{target}  {data['status']}  {data['percent']:.1f}% "
            f"({data['completed_chunks']}/{data['total_chunks']} chunks)  saved {data['saved']}"
            + ("  [from backup]" if data["recovered_from_backup"] else "")
        )
    return 1 if failed else 0


def run_status(args: argparse.Namespace) -> int:
    """Summarise the saved session of a target, or those found in a directory."""
    path = Path(args.path)
    manager = StateManager()
    try:
        if is_dir(path):
            return _status_of_directory(path, manager)
        return _status_of_target(path, manager)
    except (ReliaDLError, OSError) as err:
        print(f"[ERROR] {err}")
        return 1


# ── clean ──────────────────────────────────────────────────────────────────


class _Refused(Exception):
    """The files cannot safely be attributed to the target, or are in use."""


def _is_present(path: Path) -> bool:
    """True for a regular file; refuses links and anything else under that name."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(mode):
        raise _Refused(f"{path} is a symlink; ReliaDL does not create those and will not follow it")
    if not stat.S_ISREG(mode):
        raise _Refused(f"{path} is not a regular file")
    return True


def _recorded(path: Path) -> Optional[DownloadState]:
    """The session stored in exactly this file, or None if it cannot be read."""
    try:
        state = StateManager().load(path, auto_recover=False)
        Path(state.target_path), Path(state.output_path or "")  # reject non-paths
    except (StateNotFoundError, StateCorruptedError, *MALFORMED):
        return None
    return state


def _belongs(state: DownloadState, paths: SessionPaths) -> bool:
    return Path(state.target_path) == paths.target and Path(state.output_path or "") == paths.part


def _present(paths: SessionPaths) -> tuple[bool, bool, bool]:
    """Which of the part, state and backup files exist, refusing anything odd."""
    return _is_present(paths.part), _is_present(paths.state), _is_present(paths.backup)


def _plan_removal(paths: SessionPaths) -> tuple[list[Path], list[str]]:
    """
    Decide what belongs to the target.

    Returns:
        The files to delete, the state file last so that a failure leaves the
        rest still attributable; and notes about files being kept.
    """
    has_part, has_state, has_backup = _present(paths)
    if not has_state and not has_backup:
        if has_part:
            raise _Refused(f"{paths.part} exists, but no state file ties it to a ReliaDL session")
        return [], []

    primary = _recorded(paths.state) if has_state else None
    backup = _recorded(paths.backup) if has_backup else None
    owner, source = (primary, paths.state) if primary is not None else (backup, paths.backup)
    if owner is None:
        raise _Refused(
            f"the saved session in {paths.state.parent} is unreadable, so it cannot be tied to "
            f"{paths.target}; check it with 'reliadl inspect-state'"
        )
    if not _belongs(owner, paths):
        raise _Refused(
            f"{source} records a session for {owner.target_path} with partial file "
            f"{owner.output_path}, not for {paths.target}"
        )

    remove = [paths.part] if has_part else []
    notes = []
    if has_backup:
        if backup is not None and not _belongs(backup, paths):
            notes.append(f"Keeping {paths.backup}: it records another session, for {backup.target_path}")
        else:
            remove.append(paths.backup)
    if has_state:
        remove.append(paths.state)
    return remove, notes


def _delete(files: list[Path]) -> int:
    for position, path in enumerate(files):
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as err:
            print(f"[ERROR] Could not remove: {path} ({err})")
            for rest in files[position + 1:]:
                print(f"Still present: {rest}")
            if sys.platform == "win32":
                print("A file that is open in a running download cannot be removed.")
            return 1
        print(f"Removed: {path}")
    return 0


def _clean_locked(paths: SessionPaths, *, remove: bool) -> int:
    """List or delete the target's files while no session can be using them."""
    state_dir = paths.state.parent
    had_state_dir = state_dir.is_dir()
    with lock_target(paths.target) as lock:
        # A lock file left by a session that did not finish goes too, on --yes.
        lock.keep = lock.leftover
        files, notes = _plan_removal(paths)
        for note in notes:
            print(note)
        if not remove:
            for path in files + ([lock.path] if lock.leftover else []):
                print(f"Would remove: {path}")
            if files or lock.leftover:
                print("Dry run: nothing was removed. Run again with --yes to delete these files.")
                print(f"{state_dir} is removed too if that leaves it empty.")
            else:
                print(f"No saved session for {paths.target}; nothing to remove.")
            return 0
        lock.keep = False
        status = _delete(files)
        if status:
            return status
    if lock.leftover and not lock.path.exists():
        print(f"Removed: {lock.path}")
    elif not files:
        print(f"No saved session for {paths.target}; nothing to remove.")
    try:
        state_dir.rmdir()
    except OSError:
        pass  # other sessions are still in it, or it is already gone
    if had_state_dir and files and not state_dir.exists():
        print(f"Removed empty directory: {state_dir}")
    return 0


def clean_session(target: Path, *, remove: bool, manager: Optional[StateManager] = None) -> int:
    """List, or with ``remove`` delete, the files of one target's saved session."""
    manager = manager or StateManager()
    try:
        if target.is_symlink():
            raise _Refused(f"{target} is a symlink; name the file it points to")
        if target.is_dir():
            raise _Refused(f"{target} is a directory; name the download's output file")
        paths = session_paths(target, manager)
        if paths.state.parent.is_symlink():
            raise _Refused(f"the state directory {paths.state.parent} is a symlink")
        blocked = blocked_directory(paths.state.parent)
        if blocked:
            raise _Refused(blocked.message)
        _present(paths)  # odd files are reported before anything is created to lock
        return _clean_locked(paths, remove=remove)
    except TargetBusyError:
        print(f"[ERROR] A download is running on {target} (or another clean is). Nothing was removed.")
    except _Refused as err:
        print(f"[ERROR] {err}. Nothing was removed.")
    except (ReliaDLError, OSError) as err:  # e.g. a state file that cannot be read
        print(f"[ERROR] {err}. Nothing was removed.")
    return 1


def run_clean(args: argparse.Namespace) -> int:
    return clean_session(Path(args.target), remove=args.yes)
