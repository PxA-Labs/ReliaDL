"""
One session per target (#43 review).

Two sessions on one output used to overwrite each other's ``.part``, and the
first could report success for the other's half-written file. These tests use two
real processes where that is how it happens, and events to order the steps.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Callable, Optional
from unittest import mock

from structlog.testing import capture_logs

from reliadl.download_engine import DownloadEngine
from reliadl.exceptions import ClientError, ReliaDLError, TargetBusyError
from tests.unit.test_cli_sessions import run_cli, snapshot
from tests.unit.test_download_engine import _config, _RangeServer
from tests.unit.test_fallback import _PlainServer

MB = 1024 * 1024
ROOT = Path(__file__).resolve().parents[2]
POSIX = os.name == "posix"


class Gate(threading.Event):
    """Holds the server's response, and says when a request has arrived at it."""

    def __init__(self) -> None:
        super().__init__()
        self.arrived = threading.Event()

    def wait(self, timeout: Optional[float] = None) -> bool:
        self.arrived.set()
        return super().wait(timeout)


def wait_for(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


def identity(path: Path) -> tuple[int, bytes]:
    return path.stat().st_ino, path.read_bytes()


class LockTestBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.output = self.tmp / "out.bin"
        self.part = self.tmp / "out.bin.part"
        self.state = self.tmp / ".ReliaDL" / "out.bin.state"
        self.lock = self.tmp / ".ReliaDL" / "out.bin.lock"

    def serve(self, server):  # type: ignore[no-untyped-def]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.gate = Gate()
        self.addCleanup(server.gate.set)
        return server

    def ranged(self) -> _RangeServer:
        server = self.serve(_RangeServer(os.urandom(3 * MB)))
        server.gate_from = MB  # the first chunk is served, the second waits
        return server

    def plain(self) -> _PlainServer:
        server = self.serve(_PlainServer(os.urandom(3 * MB)))
        server.pause_after = 2 * MB
        return server

    def cli(self, *args: str) -> "subprocess.Popen[str]":
        process = subprocess.Popen(
            [sys.executable, "-m", "reliadl.cli", *args],
            cwd=self.tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )

        def reap() -> None:
            if process.poll() is None:
                process.kill()
            process.communicate()

        self.addCleanup(reap)
        return process

    def download(self, server, output: Optional[str] = None) -> "subprocess.Popen[str]":  # type: ignore[no-untyped-def]
        return self.cli(
            "download", "--url", server.url, "--output", output or str(self.output),
            "--workers", "1", "--chunk-size", "1MB",
        )

    def start_first(self, server) -> "subprocess.Popen[str]":  # type: ignore[no-untyped-def]
        first = self.download(server)
        self.assertTrue(server.gate.arrived.wait(20), "the first download never reached the gate")
        wait_for(self.part.is_file)
        return first

    def finish(self, process: "subprocess.Popen[str]") -> tuple[int, str]:
        out = process.communicate(timeout=30)[0]
        return process.returncode, out

    def assert_refused(self, process: "subprocess.Popen[str]") -> None:
        code, out = self.finish(process)
        self.assertEqual(code, 1, out)
        self.assertIn("is using", out)
        self.assertNotIn("Traceback", out)

    def assert_first_completes(self, server, first: "subprocess.Popen[str]") -> None:  # type: ignore[no-untyped-def]
        server.gate.set()
        code, out = self.finish(first)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.output.read_bytes(), server.payload)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["out.bin"])


class TestTwoProcesses(LockTestBase):
    def test_second_ranged_download_is_refused_and_changes_nothing(self) -> None:
        server = self.ranged()
        first = self.start_first(server)
        wait_for(self.state.is_file)
        before = snapshot(self.tmp), identity(self.part)
        self.assert_refused(self.download(server))
        self.assertEqual((snapshot(self.tmp), identity(self.part)), before)
        self.assert_first_completes(server, first)

    def test_second_single_stream_download_is_refused(self) -> None:
        server = self.plain()
        first = self.start_first(server)
        inode = self.part.stat().st_ino
        self.assert_refused(self.download(server))
        self.assertEqual(self.part.stat().st_ino, inode)
        self.assert_first_completes(server, first)

    def test_resume_of_a_running_download_is_refused(self) -> None:
        server = self.ranged()
        first = self.start_first(server)
        wait_for(self.state.is_file)
        before = snapshot(self.tmp), identity(self.part)
        self.assert_refused(self.cli("resume", "--state-file", str(self.state)))
        self.assertEqual((snapshot(self.tmp), identity(self.part)), before)
        self.assert_first_completes(server, first)

    def test_other_spellings_are_the_same_target(self) -> None:
        server = self.ranged()
        first = self.start_first(server)
        (self.tmp / "sub").mkdir()
        spellings = ["out.bin", str(self.tmp / "sub" / ".." / "out.bin")]
        if POSIX:
            (self.tmp / "sub" / "alias").symlink_to(self.tmp)
            spellings.append(str(self.tmp / "sub" / "alias" / "out.bin"))
        for spelling in spellings:
            with self.subTest(spelling):
                self.assert_refused(self.download(server, output=spelling))
        for extra in (self.tmp / "sub" / "alias", self.tmp / "sub"):
            if extra.is_symlink():
                extra.unlink()
            elif extra.is_dir():
                extra.rmdir()
        self.assert_first_completes(server, first)

    def test_clean_is_refused_during_a_single_stream(self) -> None:
        server = self.plain()
        first = self.start_first(server)
        code, out = run_cli("clean", str(self.output), "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("running", out)
        self.assert_first_completes(server, first)

    @unittest.skipUnless(POSIX, "needs SIGKILL")
    def test_a_killed_session_blocks_nothing(self) -> None:
        server = self.ranged()
        first = self.start_first(server)
        wait_for(self.state.is_file)
        first.send_signal(signal.SIGKILL)
        first.communicate(timeout=20)
        self.assertTrue(self.lock.is_file())

        code, out = run_cli("clean", str(self.output))
        self.assertEqual(code, 0, out)
        self.assertIn(f"Would remove: {self.lock}\n", out)
        self.assertTrue(self.lock.is_file(), "a dry run removes nothing")

        server.gate.set()
        code, out = self.finish(self.download(server))
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["out.bin"])

    def test_clean_removes_a_leftover_lock(self) -> None:
        self.lock.parent.mkdir()
        self.lock.write_bytes(b"")
        code, out = run_cli("clean", str(self.output), "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn(f"Removed: {self.lock}\n", out)
        self.assertEqual(list(self.tmp.iterdir()), [])


class TestOneProcess(LockTestBase, unittest.IsolatedAsyncioTestCase):
    """flock belongs to an open file description, so this must be refused too."""

    async def refused(self, url: str, output: Optional[Path] = None) -> None:
        with self.assertRaisesRegex(ReliaDLError, "is using"):
            await DownloadEngine(_config()).download(url, output or self.output)

    async def first(self, server) -> "asyncio.Task[object]":  # type: ignore[no-untyped-def]
        task = asyncio.create_task(
            DownloadEngine(_config(max_parallel_workers=1)).download(server.url, self.output)
        )
        self.assertTrue(await asyncio.to_thread(server.gate.arrived.wait, 20))
        return task

    async def test_second_session_in_the_same_process(self) -> None:
        server = self.ranged()
        task = await self.first(server)
        await self.refused(server.url)
        other = self.tmp / "other.bin"
        server.gate_from = None  # another target in the same directory is unaffected
        await DownloadEngine(_config()).download(server.url, other)
        server.gate.set()
        await task
        self.assertEqual(self.output.read_bytes(), server.payload)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["other.bin", "out.bin"])

    async def test_without_lock_support_downloads_work_and_one_process_is_still_guarded(self) -> None:
        if not POSIX:
            self.skipTest("patches fcntl")
        import fcntl

        def unsupported(*args: object) -> None:
            raise OSError(errno.ENOTSUP, "no locks here")

        server = self.ranged()
        with mock.patch.object(fcntl, "flock", unsupported):
            task = await self.first(server)
            await self.refused(server.url)
            server.gate.set()
            await task
        self.assertEqual(self.output.read_bytes(), server.payload)
        self.assertFalse(self.lock.parent.exists())

    async def test_held_while_switching_from_ranges_to_a_single_stream(self) -> None:
        server = self.plain()
        server.pause_after = None
        server.advertise_ranges = True  # and then answers ranges with the whole file
        engine = DownloadEngine(_config())
        real = engine._download_single_stream
        states: list[str] = []

        async def switching(*args: object) -> object:
            probe = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c",
                 "import sys; from reliadl.cli import main; sys.exit(main(sys.argv[1:]))",
                 "clean", str(self.output)],
                capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(ROOT)},
            )
            states.append(probe.stdout)
            return await real(*args)  # type: ignore[arg-type]

        with mock.patch.object(engine, "_download_single_stream", switching):
            result = await engine.download(server.url, self.output)
        self.assertTrue(result.single_stream)
        self.assertEqual(len(states), 1)
        self.assertIn("running", states[0])

    async def test_a_successful_download_does_not_report_a_cleanup_failure(self) -> None:
        server = self.ranged()
        server.gate_from = None
        with capture_logs() as logs:
            await DownloadEngine(_config()).download(server.url, self.output)
        self.assertNotIn("download.cleanup_state_dir_failed", [entry["event"] for entry in logs])

    async def test_released_after_a_failure_and_a_cancellation(self) -> None:
        server = self.ranged()
        with self.assertRaises(ClientError):
            server.fail_once = {0: 404}
            await DownloadEngine(_config(max_parallel_workers=1)).download(server.url, self.output)
        self.assertFalse(self.lock.exists())

        server.gate = Gate()
        task = await self.first(server)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.lock.exists())
        server.gate.set()
        await DownloadEngine(_config()).download(server.url, self.output)
        self.assertEqual(self.output.read_bytes(), server.payload)

    async def test_a_failed_probe_leaves_no_new_directory(self) -> None:
        server = self.ranged()
        with self.assertRaises(ReliaDLError):
            await DownloadEngine(_config(max_retries_per_chunk=0)).download(
                "http://127.0.0.1:1/x", self.tmp / "new" / "deep" / "out.bin"
            )
        self.assertEqual(list(self.tmp.iterdir()), [])
        server.gate.set()


# Takes and releases the lock as fast as it can. A marker created with O_EXCL
# shows whether two holders of one target were ever inside at the same time.
_CONTENDER = r"""
import json, os, sys, time
from pathlib import Path
import structlog

unlocked = []

def watch(logger, method, event):
    if event["event"].startswith("session_lock.un"):
        unlocked.append(event)
    raise structlog.DropEvent

structlog.configure(processors=[watch])
from reliadl.exceptions import TargetBusyError
from reliadl.session_lock import lock_target

target, marker, ready, go = map(Path, sys.argv[1:5])
ready.write_bytes(b"")
while not go.exists():
    time.sleep(0.001)
held = overlaps = 0
errors = []
end = time.monotonic() + float(sys.argv[5])
while time.monotonic() < end:
    try:
        with lock_target(target):
            try:
                os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                overlaps += 1
                continue
            held += 1
            os.unlink(marker)
    except TargetBusyError:
        pass
    except Exception as err:
        errors.append(repr(err))
print(json.dumps({"held": held, "overlaps": overlaps, "unlocked": len(unlocked), "errors": errors[:3]}))
"""


class TestContention(LockTestBase):
    def test_no_session_ever_runs_unlocked_or_beside_another(self) -> None:
        # Every release removes .ReliaDL, under the feet of whoever is acquiring:
        # for the same target, and for a neighbour in the same directory.
        outputs = tempfile.TemporaryDirectory()
        markers = tempfile.TemporaryDirectory()
        self.addCleanup(outputs.cleanup)
        self.addCleanup(markers.cleanup)
        out, aside = Path(outputs.name), Path(markers.name)
        go = aside / "go"
        workers = []
        for index, name in enumerate(["a", "a", "a", "a", "b", "b"]):
            workers.append(subprocess.Popen(
                [sys.executable, "-c", _CONTENDER, str(out / name), str(aside / f"inside-{name}"),
                 str(aside / f"ready-{index}"), str(go), "2.0"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
            ))
        try:
            wait_for(lambda: len(list(aside.glob("ready-*"))) == len(workers))
            go.write_bytes(b"")
            results = []
            for worker in workers:
                stdout, stderr = worker.communicate(timeout=30)
                self.assertEqual(worker.returncode, 0, stderr)
                results.append(json.loads(stdout))
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()
        self.assertEqual(sum(r["unlocked"] for r in results), 0, results)
        self.assertEqual(sum(r["overlaps"] for r in results), 0, results)
        self.assertEqual([e for r in results for e in r["errors"]], [])
        self.assertTrue(all(r["held"] for r in results), results)
        self.assertEqual(list(out.iterdir()), [])


class TestAcquisitionErrors(LockTestBase, unittest.IsolatedAsyncioTestCase):
    """What the filesystem can answer while a lock is being taken."""

    def failing_open(self, code: int, times: Optional[int] = None):  # type: ignore[no-untyped-def]
        """os.open of the lock file fails with ``code``, ``times`` times or for ever."""
        real = os.open
        failures: list[int] = []

        def open_(path: object, flags: int, *args: int) -> int:
            if str(path) == str(self.lock) and (times is None or len(failures) < times):
                failures.append(code)
                raise OSError(code, os.strerror(code), str(path))
            return real(path, flags, *args)  # type: ignore[arg-type]

        return mock.patch.object(os, "open", open_)

    def acquire(self) -> tuple[bool, list[str]]:
        """Take the lock; say whether it was really held, and what was warned."""
        from reliadl.session_lock import lock_target

        with capture_logs() as logs:
            with lock_target(self.output):
                held = self.lock.is_file()
        return held, [entry["event"] for entry in logs if entry["log_level"] == "warning"]

    def test_errors_of_the_removal_race_are_retried(self) -> None:
        # EINVAL: macOS, in a directory being removed. EACCES: Windows, on a file
        # whose deletion is pending.
        for code in (errno.ENOENT, errno.EEXIST, errno.EINVAL, errno.EACCES):
            with self.subTest(errno.errorcode[code]):
                with self.failing_open(code, times=3):
                    self.assertEqual(self.acquire(), (True, []))

    def test_mkdir_losing_the_race_is_retried(self) -> None:
        real = Path.mkdir
        failures: list[int] = []

        def mkdir(path: Path, *args: object, **kwargs: object) -> None:
            if path == self.lock.parent and not failures:
                failures.append(1)
                raise FileExistsError(errno.EEXIST, "vanished between the checks", str(path))
            real(path, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(Path, "mkdir", mkdir):
            self.assertEqual(self.acquire(), (True, []))

    def test_an_unwritable_directory_runs_unlocked_and_says_so(self) -> None:
        for code in (errno.EACCES, errno.EROFS):
            with self.subTest(errno.errorcode[code]):
                with self.failing_open(code):
                    self.assertEqual(self.acquire(), (False, ["session_lock.unavailable"]))

    def test_any_other_persistent_error_is_raised_not_ignored(self) -> None:
        for code in (errno.EINVAL, errno.EEXIST, errno.ENOENT, errno.EIO):
            with self.subTest(errno.errorcode[code]):
                with self.failing_open(code), self.assertRaises(ReliaDLError) as raised:
                    self.acquire()
                self.assertNotIsInstance(raised.exception, TargetBusyError)
                self.assertIn(os.strerror(code), str(raised.exception))

    def test_an_existing_lock_file_that_cannot_be_opened_is_not_ignored(self) -> None:
        self.lock.parent.mkdir()
        self.lock.write_bytes(b"")
        with self.failing_open(errno.EACCES), self.assertRaises(ReliaDLError):
            self.acquire()

    @unittest.skipUnless(POSIX and os.geteuid() != 0, "needs enforced POSIX permissions")
    def test_a_directory_that_cannot_be_looked_into_is_refused(self) -> None:
        # Another user's .ReliaDL is 0700: whether their lock is in there is unknown.
        directory = self.lock.parent
        directory.mkdir()
        self.lock.write_bytes(b"")
        self.part.write_bytes(b"theirs")
        server = self.ranged()
        server.gate_from = None
        directory.chmod(0)
        self.addCleanup(directory.chmod, 0o700)
        with self.assertRaisesRegex(ReliaDLError, "Could not lock"):
            asyncio.run(DownloadEngine(_config()).download(server.url, self.output))
        self.assertEqual(self.part.read_bytes(), b"theirs")

    def test_a_path_that_can_never_be_created_is_not_reported_as_in_use(self) -> None:
        self.lock.parent.write_bytes(b"a file where the directory goes")
        started = time.monotonic()
        with self.assertRaises(ReliaDLError) as raised:
            self.acquire()
        self.assertNotIsInstance(raised.exception, TargetBusyError)
        self.assertIn("not a directory", str(raised.exception))
        self.assertLess(time.monotonic() - started, 10)

    def test_a_directory_at_the_lock_path_is_refused(self) -> None:
        self.lock.mkdir(parents=True)
        with self.assertRaisesRegex(ReliaDLError, "not a regular file"):
            self.acquire()

    @unittest.skipUnless(POSIX, "patches fcntl")
    def test_lock_call_errors(self) -> None:
        import fcntl

        real = fcntl.flock
        for code, persistent, expected in (
            (errno.ENOLCK, False, (True, [])),
            (errno.ENOLCK, True, (True, ["session_lock.unsupported"])),
            (errno.ENOTSUP, True, (True, ["session_lock.unsupported"])),
        ):
            calls: list[int] = []

            def flock(
                fd: int, operation: int, code: int = code, persistent: bool = persistent, calls: list[int] = calls
            ) -> None:
                calls.append(fd)
                if persistent or len(calls) == 1:
                    raise OSError(code, os.strerror(code))
                real(fd, operation)

            with self.subTest(errno.errorcode[code], persistent=persistent):
                with mock.patch.object(fcntl, "flock", flock):
                    self.assertEqual(self.acquire(), expected)

    async def test_waiting_does_not_block_the_event_loop(self) -> None:
        server = self.ranged()
        server.gate_from = None
        ticks: list[int] = []

        async def tick() -> None:
            while True:
                ticks.append(1)
                await asyncio.sleep(0)

        ticker = asyncio.create_task(tick())
        engine = DownloadEngine(_config())
        with self.failing_open(errno.EINVAL):
            with self.assertRaises(ReliaDLError):
                await engine.download(server.url, self.output)
        ticker.cancel()
        self.assertGreater(len(ticks), 10)
        self.assertEqual(list(self.tmp.iterdir()), [])


@unittest.skipUnless(POSIX, "flock and symlinks")
class TestLockFile(LockTestBase):
    @unittest.skipIf(sys.platform == "win32", "POSIX permissions")
    def test_lock_file_is_private(self) -> None:
        from reliadl.session_lock import lock_target

        self.addCleanup(os.umask, os.umask(0))
        with lock_target(self.output):
            self.assertEqual(self.lock.stat().st_mode & 0o777, 0o600)

    def busy_elsewhere(self) -> bool:
        code = (
            "import sys; from pathlib import Path; from reliadl.session_lock import lock_target\n"
            "from reliadl.exceptions import TargetBusyError\n"
            "try:\n    with lock_target(Path(sys.argv[1])): pass\n"
            "except TargetBusyError: sys.exit(3)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, str(self.output)], env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True, text=True, timeout=30,
        )
        self.assertIn(result.returncode, (0, 3), result.stderr)
        return result.returncode == 3

    def test_a_lock_file_removed_before_it_was_locked_is_not_relied_on(self) -> None:
        import fcntl

        from reliadl.session_lock import lock_target

        real = fcntl.flock
        calls = []

        def removed_first(fd: int, operation: int) -> None:
            if not calls:
                os.unlink(self.lock)  # its previous holder was just leaving
            calls.append(operation)
            real(fd, operation)

        with mock.patch.object(fcntl, "flock", removed_first):
            with lock_target(self.output):
                self.assertTrue(self.busy_elsewhere())
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.busy_elsewhere())
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_a_symlink_at_the_lock_path_is_refused(self) -> None:
        victim = self.tmp / "precious"
        victim.write_bytes(b"precious")
        self.lock.parent.mkdir()
        self.lock.symlink_to(victim)
        server = self.ranged()
        server.gate.set()
        code, out = run_cli("download", "--url", server.url, "--output", str(self.output))
        self.assertEqual(code, 1, out)
        self.assertIn("symlink", out)
        code, out = run_cli("clean", str(self.output), "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("symlink", out)
        self.assertEqual(victim.read_bytes(), b"precious")
        self.assertTrue(self.lock.is_symlink())
        self.assertFalse(self.part.exists())


if __name__ == "__main__":
    unittest.main()
