"""
Crash-resilient atomic state persistence manager for ReliaDL.
Implements write-flush-fsync-replace protocol, permission enforcement (0600),
automated backup rotation, corrupted state recovery, and on-disk chunk reconciliation.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import Optional, Union

from reliadl.exceptions import (
    StateCorruptedError,
    StateNotFoundError,
    StorageError,
)
from reliadl.fs import exists, is_file
from reliadl.logger import get_logger
from reliadl.models import (
    ChunkState,
    ChunkStatus,
    DownloadState,
)

logger = get_logger(__name__)

# Owner read/write only (POSIX 0600)
STATE_FILE_PERMISSIONS = 0o600
CHUNK_FILE_PERMISSIONS = 0o600


class StateManager:
    """
    Manages atomic persistence and crash recovery of download session states.

    Uses write-fsync-replace protocol to guarantee state file integrity across crashes.
    """

    def __init__(
        self,
        default_state_dir: str = ".ReliaDL",
        backup_enabled: bool = True,
    ) -> None:
        self.default_state_dir = default_state_dir
        self.backup_enabled = backup_enabled

    def get_state_path(
        self,
        target_path: Union[str, Path],
        state_dir: Optional[Union[str, Path]] = None,
    ) -> Path:
        """
        Compute standardized state file path for a target download destination.
        Example: /downloads/data.iso -> /downloads/.ReliaDL/data.iso.state
        """
        target = Path(target_path).resolve()
        parent_dir = target.parent
        s_dir = Path(state_dir) if state_dir else parent_dir / self.default_state_dir
        return s_dir / f"{target.name}.state"

    def get_chunk_dir(
        self,
        target_path: Union[str, Path],
        state_dir: Optional[Union[str, Path]] = None,
    ) -> Path:
        """
        Compute directory path for staged download chunks.
        Example: /downloads/data.iso -> /downloads/.ReliaDL/data.iso.chunks/
        """
        target = Path(target_path).resolve()
        parent_dir = target.parent
        s_dir = Path(state_dir) if state_dir else parent_dir / self.default_state_dir
        return s_dir / f"{target.name}.chunks"

    def save(
        self,
        state: DownloadState,
        state_path: Optional[Union[str, Path]] = None,
        *,
        rotate_backup: bool = True,
    ) -> Path:
        """
        Atomically persist DownloadState to disk using write-fsync-replace protocol.

        Protocol:
        1. Write state JSON to temporary file (.state.tmp.<pid>)
        2. Flush python buffer and execute os.fsync(fd) to commit physical disk blocks
        3. Enforce 0600 permissions
        4. If the existing state file is readable, copy it to .state.bak
           (skipped when ``rotate_backup`` is False)
        5. Atomically replace temp file into target .state path
        6. fsync parent directory to guarantee metadata persistence
        """
        if state_path is None:
            state_path = self.get_state_path(state.target_path)
        path = Path(state_path).resolve()

        # Ensure destination directory exists
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass

        # Update timestamp before serializing
        state.update_timestamp()
        json_data = state.to_json(indent=2)

        # The temp name must be unique per *writer*, not merely per process. Keying
        # it on the PID alone is safe only while every caller runs on one thread of
        # one event loop with no await inside this method; the moment a caller
        # offloads save() to a thread pool -- which is the correct fix for the
        # per-chunk fsync stall in the download engine -- two writers would share
        # one temp path and clobber each other between write and os.replace.
        tmp_path = path.parent / f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
        bak_path = path.parent / f"{path.name}.bak"

        # 1. Write to temp file with fsync
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(json_data)
                f.flush()
                os.fsync(f.fileno())

            # 2. Enforce mode 0600
            try:
                os.chmod(tmp_path, STATE_FILE_PERMISSIONS)
            except OSError as exc:
                # Not fatal -- Windows and some filesystems do not honour POSIX
                # modes -- but the 0600 guarantee documented in SECURITY.md does
                # not hold when this fails, so it must not vanish silently.
                logger.debug("state.chmod_failed", path=str(tmp_path), error=str(exc))

            # 3. Back up the state about to be replaced
            rotated = (
                rotate_backup
                and self.backup_enabled
                and is_file(path)
                and self._rotate_backup(path, bak_path)
            )

            # 4. Atomically replace temp file into target path
            try:
                os.replace(tmp_path, path)
            except OSError:
                # Fall back to write-in-place if cross-device or atomic replace
                # fails. That truncates the primary first, so only when doing so
                # cannot cost the last good copy.
                if not (rotated or self._safe_to_truncate(path, bak_path)):
                    raise
                # The backup's name must be on disk before the only other copy goes.
                if not self._fsync_directory(path.parent):
                    raise
                with open(path, "w", encoding="utf-8") as f:
                    f.write(json_data)
                    f.flush()
                    os.fsync(f.fileno())

            # 5. Enforce 0600 on final destination
            try:
                os.chmod(path, STATE_FILE_PERMISSIONS)
            except OSError:
                pass

            # 6. Fsync parent directory
            self._fsync_directory(path.parent)

            return path

        except OSError as e:
            raise StorageError(
                f"Failed to persist state file {path}: {e}",
                path=str(path),
                cause=e,
            ) from e
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _fsync_directory(self, directory: Path) -> bool:
        """
        Make renames in ``directory`` durable. False if that was tried and failed.

        Windows cannot open a directory, and some filesystems reject the call:
        there is nothing more to be done there, so those count as done.
        """
        if os.name == "nt":
            return True
        try:
            dir_fd = os.open(str(directory), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            logger.debug("state.dir_fsync_failed", path=str(directory), error=str(exc))
            return exc.errno in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP)
        return True

    def _safe_to_truncate(self, path: Path, bak_path: Path) -> bool:
        """True if losing what the primary holds cannot lose a saved session."""
        if not exists(path):
            return True
        return not self._readable(path) and self._readable(bak_path)

    def _readable(self, path: Path) -> bool:
        try:
            self._load_file(path)
        except Exception:
            return False
        return True

    def _rotate_backup(self, path: Path, bak_path: Path) -> bool:
        """
        Copy a readable primary over the backup, never losing the backup on the way.

        A damaged primary (after a recovery that could not be written back, say)
        may be all that stands next to the one good copy, so it is not copied.
        The copy is made aside and renamed, because a copy that fails half way
        into the backup itself would truncate it.
        """
        staged = path.parent / f"{bak_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        try:
            self._load_file(path)
            shutil.copy2(path, staged)
            try:
                os.chmod(staged, STATE_FILE_PERMISSIONS)
            except OSError:
                pass
            with open(staged, "r+b") as copied:  # Windows syncs only a writable file
                os.fsync(copied.fileno())
            os.replace(staged, bak_path)
            return True
        except Exception as exc:  # the old backup stays; the save itself goes on
            logger.warning("state.backup_not_rotated", backup_file=str(bak_path), error=str(exc))
            return False
        finally:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass

    def load(
        self,
        state_path: Union[str, Path],
        auto_recover: bool = True,
    ) -> DownloadState:
        """
        Load and parse DownloadState from disk with crash recovery support.

        If the primary state file is corrupted or partially written, attempts
        recovery from the .bak backup file.
        """
        path = Path(state_path).resolve()
        bak_path = path.parent / f"{path.name}.bak"

        # Check if primary exists
        if not is_file(path):
            if auto_recover and is_file(bak_path):
                # Attempt restore from backup
                try:
                    return self._load_file(bak_path)
                except StateCorruptedError:
                    pass
            raise StateNotFoundError(
                f"State file does not exist: {path}",
                state_file=str(path),
            )

        # Attempt to load primary state file
        try:
            return self._load_file(path)
        except StateCorruptedError as primary_err:
            if not (auto_recover and is_file(bak_path)):
                raise
            try:
                state = self._load_file(bak_path)
            except (StateCorruptedError, StorageError) as backup_err:
                # The primary error is the more useful one for the caller, but a
                # corrupt backup means the safety net is gone too.
                logger.error(
                    "state.backup_recovery_failed",
                    state_file=str(path),
                    backup_file=str(bak_path),
                    backup_error=str(backup_err),
                    primary_error=str(primary_err),
                )
                raise primary_err
            self._restore_primary(state, path, primary_err)
            return state

    def _restore_primary(self, state: DownloadState, path: Path, primary_err: Exception) -> None:
        """Write a recovered state back. It has been read, so failing here loses nothing."""
        try:
            # The backup is the good copy: what it would be replaced with is not.
            self.save(state, state_path=path, rotate_backup=False)
        except (StorageError, OSError) as err:
            logger.warning(
                "state.recovery_write_failed", state_file=str(path), error=str(err),
                primary_error=str(primary_err),
            )
            return
        logger.warning(
            "state.recovered_from_backup", state_file=str(path), primary_error=str(primary_err)
        )

    def load_readonly(self, state_path: Union[str, Path]) -> tuple[DownloadState, bool]:
        """
        Load a state file without writing anything, falling back to its backup.

        ``load`` with ``auto_recover`` rewrites a damaged primary file, which a
        diagnostic, or a session that does not yet hold the target, must not do.

        Returns:
            The state, and whether it came from the backup.
        """
        try:
            return self.load(state_path, auto_recover=False), False
        except (StateNotFoundError, StateCorruptedError) as primary_error:
            resolved = Path(state_path).resolve()
            backup_path = resolved.with_name(f"{resolved.name}.bak")
            if is_file(backup_path):
                try:
                    return self.load(backup_path, auto_recover=False), True
                except StateCorruptedError:
                    pass
            # The primary's error is the more useful of the two.
            raise primary_error

    def _load_file(self, file_path: Path) -> DownloadState:
        """Helper to read and parse a single state file."""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
        except UnicodeDecodeError as e:
            # Binary damage is corruption like any other, so backup recovery applies.
            raise StateCorruptedError(
                f"State file is not valid UTF-8: {file_path}",
                state_file=str(file_path),
                details=str(e),
            ) from e
        except OSError as e:
            raise StorageError(
                f"Failed to read state file {file_path}: {e}",
                path=str(file_path),
                cause=e,
            ) from e

        if not content:
            raise StateCorruptedError(
                f"State file is empty: {file_path}",
                state_file=str(file_path),
                details="Empty payload",
            )

        try:
            return DownloadState.from_json(content)
        # TypeError, AttributeError: valid JSON of the wrong shape.
        # RecursionError: JSON nested too deeply for the parser.
        except (json.JSONDecodeError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
            raise StateCorruptedError(
                f"State file corrupted or invalid JSON in {file_path}: {e}",
                state_file=str(file_path),
                details=str(e),
            ) from e

    def exists(self, state_path: Union[str, Path]) -> bool:
        """True if state file or backup file exists."""
        p = Path(state_path).resolve()
        bak = p.parent / f"{p.name}.bak"
        return is_file(p) or is_file(bak)

    def delete(
        self,
        state_path: Union[str, Path],
        delete_backup: bool = True,
    ) -> None:
        """Remove state file and optional backup file."""
        p = Path(state_path).resolve()
        for path in (p, p.parent / f"{p.name}.bak") if delete_backup else (p,):
            # No look first: a refusal to look must not leave the file behind.
            try:
                path.unlink()
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError as err:
                logger.warning("state.not_removed", state_file=str(path), error=str(err))

    def reconcile_inventory(
        self,
        state: DownloadState,
        chunk_dir: Union[str, Path],
    ) -> DownloadState:
        """
        Reconcile DownloadState chunk status with actual on-disk chunk inventory.

        Rules:
        - If chunk is marked COMPLETE in state, but file on disk is missing or truncated,
          mark status FAILED so it will be re-downloaded.
        - If chunk is marked COMPLETE and matches expected size on disk, keep COMPLETE.
        - If chunk was IN_PROGRESS when process crashed, check file on disk:
          if complete size, verify and transition or leave for verification;
          otherwise reset to PENDING.
        """
        c_dir = Path(chunk_dir).resolve()
        # Rebuild chunk list with status reconciled against on-disk state
        updated_chunks: list[ChunkState] = []

        for chunk in state.chunks:
            chunk_file = c_dir / f"chunk_{chunk.index}.part"
            expected_size = chunk.size

            if chunk.status in (ChunkStatus.COMPLETE, ChunkStatus.COMPLETED):
                if not chunk_file.is_file():
                    # File missing -> mark failed
                    chunk.status = ChunkStatus.FAILED
                    chunk.hash_verified = False
                    chunk.error = "Chunk file missing on disk"
                elif chunk_file.stat().st_size != expected_size:
                    # Size truncated -> mark failed
                    chunk.status = ChunkStatus.FAILED
                    chunk.hash_verified = False
                    chunk.error = (
                        f"Chunk size mismatch: expected {expected_size} bytes, "
                        f"got {chunk_file.stat().st_size} bytes"
                    )
                else:
                    chunk.file_path = str(chunk_file)
            elif chunk.status == ChunkStatus.IN_PROGRESS:
                # Crashed during download
                if chunk_file.is_file() and chunk_file.stat().st_size == expected_size:
                    chunk.status = ChunkStatus.VERIFYING
                    chunk.file_path = str(chunk_file)
                else:
                    chunk.status = ChunkStatus.PENDING
                    chunk.file_path = None

            updated_chunks.append(chunk)

        state.chunks = updated_chunks
        return state
