"""
What a session says when something goes wrong: it never claims a save that failed,
never drops an error without a log line, never takes "may not look" for "not
there", and never leaves the output file open.
"""

from __future__ import annotations

import _thread
import asyncio
import contextlib
import json
import os
import signal
import stat
import threading
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

from structlog.testing import capture_logs

from reliadl.cli import _run_engine_session
from reliadl.download_engine import DownloadEngine, plan_chunks
from reliadl.exceptions import (
    FileHashMismatchError,
    ReliaDLError,
    StateCorruptedError,
    StorageError,
)
from reliadl.models import DownloadState, DownloadStatus
from reliadl.progress_display import LiveProgress
from reliadl.sparse_writer import SparseFileWriter
from reliadl.state_manager import StateManager
from tests.unit.test_cli_sessions import SessionTestBase, run_cli, save_session
from tests.unit.test_download_engine import DownloadEngineTestBase, _config

MB = 1024 * 1024
POSIX = os.name == "posix"


@contextlib.contextmanager
def refused(*paths: Path) -> Iterator[None]:
    """
    Make ``paths`` impossible to look at, the same way on every Python version.

    stat and scandir refuse, and the Path predicates answer False, as they do
    from Python 3.14, so code that still asks them fails these tests anywhere.
    """
    hidden = {os.fspath(p) for p in paths}

    def guard(real: Any) -> Any:
        def call(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) in hidden:
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real(path, *args, **kwargs)

        return call

    def predicate(real: Any) -> Any:
        def call(path: Path, *args: Any, **kwargs: Any) -> bool:
            return False if os.fspath(path) in hidden else real(path, *args, **kwargs)

        return call

    patches = [mock.patch(f"os.{n}", guard(getattr(os, n))) for n in ("stat", "lstat", "scandir")]
    patches += [
        mock.patch.object(Path, n, predicate(getattr(Path, n)))
        for n in ("exists", "is_file", "is_dir", "is_symlink")
    ]
    for patch in patches:
        patch.start()
    try:
        yield
    finally:
        for patch in reversed(patches):
            patch.stop()


def events(logs: list[Any]) -> list[str]:
    return [entry["event"] for entry in logs]


@contextlib.contextmanager
def writers() -> Iterator[list[SparseFileWriter]]:
    """Collect the writers opened, to check directly that each was closed."""
    made: list[SparseFileWriter] = []
    real = SparseFileWriter.__init__

    def init(writer: SparseFileWriter, *args: Any, **kwargs: Any) -> None:
        real(writer, *args, **kwargs)
        made.append(writer)

    with mock.patch.object(SparseFileWriter, "__init__", init):
        try:
            yield made
        finally:
            left_open = [w for w in made if not w.is_closed]
            for writer in left_open:
                writer.close()  # so the temp dir can go on Windows


def save_fails_when(condition: Any, message: str = "disk full") -> Any:
    real = StateManager.save

    def save(manager: StateManager, state: DownloadState, *args: Any, **kwargs: Any) -> Path:
        if condition(state):
            raise StorageError(message)
        return real(manager, state, *args, **kwargs)

    return mock.patch.object(StateManager, "save", save)


class TestInterruptWithoutSignalHandlers(DownloadEngineTestBase):
    """Ctrl+C where the event loop has no signal handlers, as on Windows."""

    def interrupt_the_cli(self) -> tuple[int, str]:
        self.server.gate_from = MB
        loop = asyncio.new_event_loop()
        loop_type = type(loop)
        loop.close()

        def press_ctrl_c() -> None:
            deadline = time.monotonic() + 10
            while self.server.ranged_bytes_served < MB and time.monotonic() < deadline:
                time.sleep(0.02)
            # Time to get to waiting on the gated chunk, so that the interrupt
            # lands in the idle loop and not inside a save on its thread.
            time.sleep(0.5)
            _thread.interrupt_main()

        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        presser = threading.Thread(target=press_ctrl_c)
        with mock.patch.object(loop_type, "add_signal_handler", side_effect=NotImplementedError):
            presser.start()
            try:
                return run_cli(
                    "download", "--url", self.server.url, "--output", str(self.output),
                    "--workers", "1", "--chunk-size", "1MB",
                )
            finally:
                presser.join()


class TestCtrlCMessages(unittest.TestCase):
    """Run outside an event loop, as the CLI is."""

    def setUp(self) -> None:
        self.case = TestInterruptWithoutSignalHandlers("interrupt_the_cli")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.addCleanup(self.case.tearDown)

    def test_a_save_that_failed_is_not_claimed(self) -> None:
        with save_fails_when(lambda s: s.status == DownloadStatus.CANCELLED):
            code, out = self.case.interrupt_the_cli()

        self.assertNotIn("state saved", out)
        self.assertIn("could not be saved", out)
        self.assertIn("disk full", out)
        self.assertEqual(code, 1, out)

    def test_a_save_that_succeeded_is_reported(self) -> None:
        code, out = self.case.interrupt_the_cli()

        self.assertIn("state saved for 'reliadl resume'", out)
        self.assertEqual(code, 130, out)

    def test_nothing_saved_yet_is_not_called_saved(self) -> None:
        async def interrupted() -> Any:
            raise KeyboardInterrupt

        display = LiveProgress(mock.Mock(), environ={}, width=80)
        with mock.patch("builtins.print") as printed:
            code = _run_engine_session(DownloadEngine(_config()), interrupted, display)

        out = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertNotIn("state saved", out)
        self.assertEqual(code, 130)


DAMAGE: dict[str, Any] = {
    "renamed key": lambda t: t.replace('"url"', '"urm"'),
    "renamed chunk key": lambda t: t.replace('"start_byte"', '"start_bytf"', 1),
    "a list": lambda t: "[]",
    "null": lambda t: "null",
    "a number": lambda t: "7",
    "url not text": lambda t: _edit(t, url=5),
    "target null": lambda t: _edit(t, target_path=None),
    "chunks null": lambda t: _edit(t, chunks=None),
    "chunk not an object": lambda t: _edit(t, chunks=[None]),
    "size as text": lambda t: _edit(t, file_size="4"),
    "creation time a number": lambda t: _edit(t, created_at=5),
    "unknown status number": lambda t: _edit(t, status=5),
    "size a boolean": lambda t: _edit(t, file_size=True),
    "null byte in a path": lambda t: _edit(t, output_path="a\0b"),
    "scheduling a number": lambda t: _edit(t, scheduling=5),
    "scheduling a list": lambda t: _edit(t, scheduling=[]),
    "mirrors a number": lambda t: _edit(t, scheduling={"mirrors": 5, "adaptive_mirror_routing": True}),
    "mirrors one text": lambda t: _edit(t, scheduling={"mirrors": "http://a/f"}),
    "mirror not text": lambda t: _edit(t, scheduling={"mirrors": [5]}),
    "manifest path a number": lambda t: _edit(t, scheduling={"manifest_path": 5}),
    "sizing flag as text": lambda t: _edit(t, scheduling={"adaptive_chunk_sizing": "yes"}),
    "routing flag a number": lambda t: _edit(t, scheduling={"adaptive_mirror_routing": 1}),
}


def _edit(text: str, **changes: Any) -> str:
    return json.dumps({**json.loads(text), **changes})


class TestMalformedState(SessionTestBase):
    def test_load_falls_back_to_the_backup(self) -> None:
        state_path = save_session(self.target)
        valid = state_path.read_text()
        for name, damage in DAMAGE.items():
            with self.subTest(name):
                state_path.write_text(damage(valid))
                self.assertEqual(StateManager().load_readonly(state_path)[1], True)
                self.assertEqual(StateManager().load(state_path).download_id, "d1")

    def test_without_a_backup_it_is_corrupt(self) -> None:
        state_path = save_session(self.target, saves=1)
        valid = state_path.read_text()
        for name, damage in DAMAGE.items():
            with self.subTest(name):
                state_path.write_text(damage(valid))
                with self.assertRaises(StateCorruptedError):
                    StateManager().load(state_path)
                code, out = run_cli("resume", "--state-file", str(state_path))
                self.assertEqual(code, 1, out)


class TestRecordedSchedulingStillLoads(SessionTestBase):
    def test_with_and_without_it(self) -> None:
        state_path = save_session(self.target, saves=1)
        valid = state_path.read_text()
        written = {
            "adaptive_chunk_sizing": True,
            "adaptive_mirror_routing": True,
            "mirrors": ["http://a/f"],
            "manifest_path": str(self.tmp / "manifest.json"),
        }
        self.assertIsNone(StateManager().load(state_path).scheduling)
        for scheduling in (None, {}, written):
            with self.subTest(scheduling=scheduling):
                state_path.write_text(_edit(valid, scheduling=scheduling))
                self.assertEqual(StateManager().load(state_path).scheduling, scheduling)


class TestResumeFromBackupOfMalformedState(DownloadEngineTestBase):
    async def test_resume_continues_from_the_backup(self) -> None:
        self.server.fail_once = {2 * MB: 404}
        with self.assertRaises(ReliaDLError):
            await DownloadEngine(_config(max_parallel_workers=1)).download(self.server.url, self.output)
        text = self.state_path.read_text()
        self.state_path.with_name(self.state_path.name + ".bak").write_text(text)
        self.state_path.write_text("null")

        result = await DownloadEngine(_config()).resume(self.state_path)

        self.assertEqual(result.file_hash, self.digest)


class TestErrorsAreLogged(DownloadEngineTestBase):
    async def test_a_hash_mismatch_outlives_a_failing_save(self) -> None:
        with save_fails_when(lambda s: s.status == DownloadStatus.FAILED), capture_logs() as logs:
            with self.assertRaises(FileHashMismatchError):
                await DownloadEngine(_config()).download(
                    self.server.url, self.output, expected_hash="0" * 64
                )

        self.assertIn("download.save_failed", events(logs))

    async def test_incomplete_coverage_outlives_a_failing_save(self) -> None:
        state = DownloadState(
            download_id="d", url=self.server.url, target_path=str(self.output), file_size=2 * MB,
            chunks=plan_chunks(2 * MB, MB),
        )
        with SparseFileWriter(self.tmp / "f.part", 2 * MB) as writer:
            with save_fails_when(lambda s: True), capture_logs() as logs:
                with self.assertRaisesRegex(ReliaDLError, "do not cover"):
                    await DownloadEngine(_config())._finalize(state, self.state_path, writer)

        self.assertIn("download.save_failed", events(logs))

    async def test_a_checkpoint_error_outlives_a_cancellation_while_winding_down(self) -> None:
        saves: list[None] = []
        task: asyncio.Task[Any]
        loop = asyncio.get_running_loop()

        def fails(state: DownloadState) -> bool:
            saves.append(None)
            if len(saves) == 3:  # the save of the wind-down
                loop.call_soon_threadsafe(task.cancel)
                time.sleep(0.1)
            return len(saves) == 2  # the first checkpoint

        engine = DownloadEngine(_config(max_parallel_workers=1, checkpoint_interval_chunks=1))
        with save_fails_when(fails, "checkpoint disk full"), capture_logs() as logs:
            task = asyncio.create_task(engine.download(self.server.url, self.output))
            with self.assertRaises(asyncio.CancelledError):
                await task

        failed = [e for e in logs if e["event"] == "download.worker_failed"]
        self.assertEqual([e["error"] for e in failed], ["checkpoint disk full"])

    async def test_every_worker_error_is_logged(self) -> None:
        async def fail(message: str) -> None:
            raise StorageError(message)

        workers = [asyncio.create_task(fail("first")), asyncio.create_task(fail("second"))]
        await asyncio.sleep(0)
        state = DownloadState(
            download_id="d", url=self.server.url, target_path=str(self.output), file_size=MB,
            chunks=plan_chunks(MB, MB),
        )
        writer = SparseFileWriter(self.tmp / "f.part", MB)
        with capture_logs() as logs:
            await DownloadEngine(_config())._wind_down(workers, state, self.state_path, writer)

        self.assertEqual(
            sorted(e["error"] for e in logs if e["event"] == "download.worker_failed"),
            ["first", "second"],
        )

    async def test_a_stream_error_is_logged_when_the_interruption_is_reported(self) -> None:
        async def transfer() -> None:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise StorageError("could not flush the partial file") from None

        engine = DownloadEngine(_config())
        asyncio.get_running_loop().call_later(0.05, engine.request_shutdown)
        with capture_logs() as logs:
            with self.assertRaises(ReliaDLError):
                await engine._until_shutdown(transfer())

        self.assertIn("download.stream_error", events(logs))

    def test_a_state_file_that_cannot_be_removed_is_logged(self) -> None:
        self.state_path.mkdir(parents=True)  # unlink refuses a directory everywhere
        with capture_logs() as logs:
            StateManager().delete(self.state_path)

        self.assertIn("state.not_removed", events(logs))


class TestWriterIsClosedOnFailure(DownloadEngineTestBase):
    async def test_when_the_first_save_fails(self) -> None:
        with writers() as made, save_fails_when(lambda s: True):
            with self.assertRaises(StorageError):
                await DownloadEngine(_config()).download(self.server.url, self.output)
            self.assertEqual([w.is_closed for w in made], [True])

    async def test_when_a_resume_fails_before_fetching(self) -> None:
        self.server.fail_once = {2 * MB: 404}
        with self.assertRaises(ReliaDLError):
            await DownloadEngine(_config(max_parallel_workers=1)).download(self.server.url, self.output)

        for failing in ("_resume_policy", "_build_scheduler", "_announce_policy"):
            with self.subTest(failing), writers() as made:
                with mock.patch.object(DownloadEngine, failing, side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        await DownloadEngine(_config()).resume(self.state_path)
                self.assertEqual([w.is_closed for w in made], [True])


@contextlib.contextmanager
def rename_refused(destination: Path) -> Iterator[None]:
    """Renaming onto ``destination`` fails, as on Windows while it is open elsewhere."""
    real = os.replace

    def replace(source: Any, target: Any) -> None:
        if Path(target) == destination.resolve():
            raise PermissionError(13, "The process cannot access the file")
        real(source, target)

    with mock.patch("os.replace", replace):
        yield


class TestFinishedDownloadThatCannotBeMoved(DownloadEngineTestBase):
    def engine(self) -> DownloadEngine:
        # No checkpoint before the end: only the final save can claim the chunks.
        return DownloadEngine(_config(checkpoint_interval_chunks=1000, checkpoint_interval_seconds=3600.0))

    @property
    def part(self) -> Path:
        return self.output.with_name(self.output.name + ".part")

    async def test_the_data_is_kept_and_resume_downloads_nothing(self) -> None:
        self.output.write_bytes(b"old")
        with rename_refused(self.output):
            with self.assertRaises(StorageError) as caught:
                await self.engine().download(self.server.url, self.output)

        message = caught.exception.message
        self.assertIn(str(self.output.resolve()), message)
        self.assertIn("kept", message)
        self.assertIn(f"reliadl resume --state-file {self.state_path.resolve()}", message)
        self.assertEqual(self.output.read_bytes(), b"old")
        self.assertEqual(self.part.read_bytes(), self.payload)
        state = StateManager().load(self.state_path)
        self.assertEqual(len(state.completed_chunks), len(state.chunks))

        self.server.ranged_bytes_served = 0
        result = await self.engine().resume(self.state_path)

        self.assertEqual(self.server.ranged_bytes_served, 0)
        self.assertEqual(result.file_hash, self.digest)
        self.assertEqual(self.output.read_bytes(), self.payload)
        self.assertFalse(self.state_path.exists())

    async def test_the_cli_reports_it(self) -> None:
        with rename_refused(self.output):
            code, out = await asyncio.to_thread(
                run_cli, "download", "--url", self.server.url, "--output", str(self.output),
                "--chunk-size", "1MB",
            )

        self.assertEqual(code, 1, out)
        self.assertIn("[ERROR] Could not move the finished download", out)
        self.assertIn("reliadl resume --state-file", out)

    async def test_a_failing_save_is_not_hidden_behind_the_resume_command(self) -> None:
        def every_chunk_in(state: DownloadState) -> bool:
            return state.status == DownloadStatus.FAILED

        with rename_refused(self.output), save_fails_when(every_chunk_in):
            with self.assertRaises(StorageError) as caught:
                await self.engine().download(self.server.url, self.output)

        self.assertIn("disk full", caught.exception.message)
        self.assertIn("may download some chunks again", caught.exception.message)
        self.assertEqual(self.part.read_bytes(), self.payload)

    async def test_a_file_that_cannot_be_hashed_is_an_error_and_is_kept(self) -> None:
        for failure in (OSError(5, "Input/output error"), StorageError("Failed to read file")):
            with self.subTest(type(failure).__name__):
                with mock.patch("reliadl.download_engine.compute_file_hash", side_effect=failure):
                    code, out = await asyncio.to_thread(
                        run_cli, "download", "--url", self.server.url, "--output", str(self.output),
                        "--chunk-size", "1MB",
                    )

                self.assertEqual(code, 1, out)
                self.assertIn("[ERROR] Could not hash", out)
                self.assertEqual(self.part.read_bytes(), self.payload)
                state = StateManager().load(self.state_path)
                self.assertEqual(len(state.completed_chunks), len(state.chunks))
                self.assertFalse(self.output.exists())


class TestBackupIsOnDiskBeforeTheStateIsTruncated(SessionTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.state_path = save_session(self.target)
        self.state_data = StateManager().load(self.state_path)
        self.state_data.download_id = "new"

    def in_place(self) -> Any:
        """The atomic replace of the primary fails, so it is written in place."""
        real = os.replace

        def replace(source: Any, destination: Any) -> None:
            if str(destination).endswith(".state"):
                raise PermissionError(13, "in use")
            real(source, destination)

        return mock.patch("os.replace", replace)

    def test_backup_then_directory_are_synced_first(self) -> None:
        calls: list[tuple[str, int]] = []
        real_fsync, real_replace = os.fsync, os.replace
        primary = os.stat(self.state_path).st_ino

        def fsync(fd: int) -> None:
            found = os.fstat(fd)
            calls.append(("dir" if stat.S_ISDIR(found.st_mode) else "fsync", found.st_ino))
            real_fsync(fd)

        def replace(source: Any, destination: Any) -> None:
            if str(destination).endswith(".state"):
                raise PermissionError(13, "in use")
            calls.append(("to backup", os.stat(source).st_ino))
            real_replace(source, destination)

        with mock.patch("os.fsync", fsync), mock.patch("os.replace", replace):
            StateManager().save(self.state_data, self.state_path)

        renamed = next(i for i, c in enumerate(calls) if c[0] == "to backup")
        self.assertIn(("fsync", calls[renamed][1]), calls[:renamed])
        truncated = calls.index(("fsync", primary))
        if POSIX:  # a directory cannot be opened on Windows
            self.assertIn("dir", [kind for kind, _ in calls[renamed:truncated]])

    def test_a_backup_that_cannot_be_synced_leaves_the_primary_alone(self) -> None:
        real = os.fsync
        before = self.state_path.read_bytes()
        calls: list[None] = []

        def fsync(fd: int) -> None:
            calls.append(None)
            if len(calls) == 2:  # the staged backup, after the temp file
                raise OSError(28, "No space left on device")
            real(fd)

        with self.in_place(), mock.patch("os.fsync", fsync):
            with self.assertRaises(StorageError):
                StateManager().save(self.state_data, self.state_path)

        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(StateManager().load(self.bak).download_id, "d1")

    @unittest.skipUnless(POSIX, "a directory cannot be opened on Windows")
    def test_a_directory_that_cannot_be_synced_leaves_the_primary_alone(self) -> None:
        real = os.fsync
        before = self.state_path.read_bytes()

        def fsync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "Input/output error")
            real(fd)

        with self.in_place(), mock.patch("os.fsync", fsync):
            with self.assertRaises(StorageError):
                StateManager().save(self.state_data, self.state_path)

        self.assertEqual(self.state_path.read_bytes(), before)


class TestMayNotLookIsNotMissing(SessionTestBase):
    def setUp(self) -> None:
        super().setUp()
        save_session(self.target)

    def assert_error(self, *argv: str) -> None:
        code, out = run_cli(*argv)
        self.assertEqual(code, 1, out)
        self.assertIn("[ERROR]", out)
        self.assertNotIn("No saved session", out)

    def test_status_of_a_target(self) -> None:
        with refused(self.state):
            self.assert_error("status", str(self.target))

    def test_status_of_a_directory_whose_sessions_cannot_be_listed(self) -> None:
        with refused(self.state.parent):
            self.assert_error("status", str(self.tmp))

    def test_status_does_not_claim_an_unseen_target_is_missing(self) -> None:
        with refused(self.target):
            self.assert_error("status", str(self.target))

    def test_a_save_does_not_truncate_a_state_it_cannot_see(self) -> None:
        state = StateManager().load(self.state)
        state.download_id = "new"
        self.bak.unlink()
        before = self.state.read_bytes()

        def replace(source: Any, destination: Any) -> None:
            raise PermissionError(13, "in use")

        for manager in (StateManager(), StateManager(backup_enabled=False)):
            with self.subTest(backup=manager.backup_enabled):
                with refused(self.state), mock.patch("os.replace", replace):
                    with self.assertRaises(StorageError):
                        manager.save(state, self.state)
                self.assertEqual(self.state.read_bytes(), before)

    def test_exists_raises_and_delete_still_removes(self) -> None:
        with refused(self.state):
            with self.assertRaises(StorageError):
                StateManager().exists(self.state)
            StateManager().delete(self.state)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.bak.exists())

    @unittest.skipUnless(POSIX and os.geteuid() != 0, "needs permissions that are enforced")
    def test_real_closed_directories(self) -> None:
        for closed in (self.state.parent, self.tmp / "sub"):
            target = self.target
            if closed.name == "sub":
                closed.mkdir()
                target = closed / "data.bin"
                save_session(target)
            closed.chmod(0)
            try:
                for path in (target, target.parent):
                    with self.subTest(closed=closed.name, status=path.name):
                        self.assert_error("status", str(path))
            finally:
                closed.chmod(0o700)


class TestHiddenPartFile(DownloadEngineTestBase):
    async def test_resume_refuses_rather_than_fetching_everything_again(self) -> None:
        self.server.fail_once = {2 * MB: 404}
        with self.assertRaises(ReliaDLError):
            await DownloadEngine(_config(max_parallel_workers=1)).download(self.server.url, self.output)
        state_path = self.state_path.resolve()
        part = Path(StateManager().load(state_path).output_path or "")
        before = state_path.read_bytes()
        served = self.server.ranged_bytes_served

        with refused(part):
            with self.assertRaises(StorageError):
                await DownloadEngine(_config()).resume(state_path)

        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(self.server.ranged_bytes_served, served)

    def test_an_interrupted_stream_does_not_call_a_hidden_part_removed(self) -> None:
        part = self.output.with_name(self.output.name + ".part")
        for wrote_part in (True, False):
            with self.subTest(wrote_part=wrote_part), refused(part):
                message = DownloadEngine(_config())._stream_interrupted(
                    mock.Mock(wrote_part=wrote_part), self.output
                )
                self.assertIn("could not be checked", message)
                self.assertNotIn("was removed", message)
                self.assertNotIn("nothing was written", message)


if __name__ == "__main__":
    unittest.main()
