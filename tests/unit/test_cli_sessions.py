"""
Tests for `reliadl status`, `reliadl clean` and offline `reliadl top` (#43).

``clean`` deletes files, so most of this is about what it must leave alone. The
running-download tests use a real engine against a local server.
"""

from __future__ import annotations

import asyncio
import io
import os
import socket
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from unittest import mock

from reliadl import download_engine
from reliadl.cli import main
from reliadl.download_engine import DownloadEngine
from reliadl.exceptions import StorageError
from reliadl.models import ChunkState, ChunkStatus, DownloadState, DownloadStatus, ProgressReport
from reliadl.state_manager import StateManager
from tests.unit.test_download_engine import DownloadEngineTestBase, _config

MB = 1024 * 1024
POSIX = os.name == "posix"


def run_cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue()


def save_session(
    target: Path,
    *,
    state_path: Optional[Path] = None,
    recorded_target: Optional[Path] = None,
    output_path: Optional[Path] = None,
    saves: int = 2,
    part: bool = True,
) -> Path:
    """Persist a half-finished session for ``target``; two saves also leave a .bak."""
    manager = StateManager()
    state_path = state_path or manager.get_state_path(target)
    recorded = recorded_target or target.resolve()
    state = DownloadState(
        download_id="d1",
        url="http://user:hunter2@example.invalid/file.bin",
        target_path=str(recorded),
        output_path=str(output_path or recorded.with_name(recorded.name + ".part")),
        file_size=4 * MB,
        chunk_size=MB,
        status=DownloadStatus.DOWNLOADING,
        chunks=[
            ChunkState(
                index=i,
                start_byte=i * MB,
                end_byte=(i + 1) * MB - 1,
                status=ChunkStatus.COMPLETE if i == 0 else ChunkStatus.PENDING,
            )
            for i in range(4)
        ],
    )
    for _ in range(saves):
        manager.save(state, state_path)
    if part:
        target.with_name(target.name + ".part").write_bytes(b"partial")
    return state_path


def snapshot(root: Path) -> dict[str, bytes]:
    def content(path: Path) -> bytes:
        if path.is_symlink():
            return os.readlink(path).encode()
        if path.parent.name == ".ReliaDL" and path.suffix == ".lock":
            return b""  # listed, but on Windows nobody may read it while it is held
        return path.read_bytes()

    return {
        p.relative_to(root).as_posix(): content(p)
        for p in sorted(root.rglob("*"))
        if p.is_symlink() or p.is_file()
    }


class SessionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.target = self.tmp / "data.bin"
        self.part = self.tmp / "data.bin.part"
        self.state = self.tmp / ".ReliaDL" / "data.bin.state"
        self.bak = self.tmp / ".ReliaDL" / "data.bin.state.bak"


class TestStatus(SessionTestBase):
    def test_summarises_one_session(self) -> None:
        save_session(self.target)
        before = snapshot(self.tmp)
        code, out = run_cli("status", str(self.target))
        self.assertEqual(code, 0, out)
        self.assertIn("25.0%", out)
        self.assertIn("1/4 chunks", out)
        self.assertIn("reliadl resume --state-file", out)
        self.assertNotIn("hunter2", out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_lists_the_sessions_of_a_directory(self) -> None:
        save_session(self.target)
        save_session(self.tmp / "other.iso")
        before = snapshot(self.tmp)
        code, out = run_cli("status", str(self.tmp))
        self.assertEqual(code, 0, out)
        self.assertIn("data.bin", out)
        self.assertIn("other.iso", out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_damaged_primary_is_reported_from_the_backup_and_left_alone(self) -> None:
        save_session(self.target)
        self.state.write_text("{ torn", encoding="utf-8")
        before = snapshot(self.tmp)
        code, out = run_cli("status", str(self.target))
        self.assertEqual(code, 0, out)
        self.assertIn("backup", out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_unreadable_session_in_a_directory_is_an_error(self) -> None:
        save_session(self.target, saves=1)
        self.state.write_text("{ torn", encoding="utf-8")
        code, out = run_cli("status", str(self.tmp))
        self.assertEqual(code, 1, out)
        self.assertIn("data.bin", out)
        self.assertIn("unreadable", out)

    def test_no_session(self) -> None:
        code, out = run_cli("status", str(self.target))
        self.assertEqual(code, 1, out)
        self.assertIn("No saved session", out)
        code, out = run_cli("status", str(self.tmp))
        self.assertEqual(code, 0, out)
        self.assertIn("No saved sessions", out)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_help_distinguishes_status_from_inspect_state(self) -> None:
        code, out = run_cli("--help")
        lines = {line.split()[0]: line for line in out.splitlines() if line.startswith("    ") and line.split()}
        self.assertIn("summary", lines["status"].lower())
        self.assertIn("clean", lines)


class TestClean(SessionTestBase):
    def test_dry_run_is_the_default_and_names_every_file(self) -> None:
        save_session(self.target)
        self.target.write_bytes(b"finished output")
        before = snapshot(self.tmp)
        code, out = run_cli("clean", str(self.target))
        self.assertEqual(code, 0, out)
        for path in (self.part, self.state, self.bak):
            self.assertIn(f"Would remove: {path}\n", out)
        self.assertNotIn(f"Would remove: {self.target}\n", out)
        self.assertIn("--yes", out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_yes_removes_exactly_the_session_files(self) -> None:
        save_session(self.target)
        self.target.write_bytes(b"finished output")
        bystander = self.tmp / "data.bin.partial"
        bystander.write_bytes(b"mine")
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 0, out)
        for path in (self.part, self.state, self.bak):
            self.assertIn(f"Removed: {path}\n", out)
        self.assertEqual(snapshot(self.tmp), {"data.bin": b"finished output", "data.bin.partial": b"mine"})
        self.assertFalse((self.tmp / ".ReliaDL").exists())

    def test_other_sessions_in_the_same_state_directory_survive(self) -> None:
        save_session(self.target)
        save_session(self.tmp / "data.bin2")
        leftover = self.tmp / ".ReliaDL" / "data.bin.state.tmp.1"
        leftover.write_bytes(b"x")
        kept = {k: v for k, v in snapshot(self.tmp).items() if "data.bin2" in k or ".tmp." in k}
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot(self.tmp), kept)

    def test_refuses_a_part_file_that_no_state_ties_to_the_target(self) -> None:
        self.part.write_bytes(b"whose?")
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("Nothing was removed", out)
        self.assertEqual(self.part.read_bytes(), b"whose?")

    def test_nothing_at_all_to_clean_succeeds(self) -> None:
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("nothing to remove", out)

    def test_refuses_unreadable_state(self) -> None:
        save_session(self.target, saves=1)
        self.state.write_text("{ torn", encoding="utf-8")
        before = snapshot(self.tmp)
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 1, out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_damaged_primary_with_a_matching_backup_is_cleaned(self) -> None:
        save_session(self.target)
        self.state.write_text("{ torn", encoding="utf-8")
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot(self.tmp), {})

    def test_refuses_state_recorded_for_another_target(self) -> None:
        save_session(self.target, recorded_target=self.tmp / "elsewhere" / "data.bin")
        before = snapshot(self.tmp)
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("elsewhere", out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_never_deletes_a_path_the_state_file_points_at(self) -> None:
        victim = self.tmp / "precious.txt"
        victim.write_bytes(b"precious")
        for bad in (victim, self.target):
            save_session(self.target, output_path=bad)
            before = snapshot(self.tmp)
            code, out = run_cli("clean", str(self.target), "--yes")
            self.assertEqual(code, 1, out)
            self.assertEqual(snapshot(self.tmp), before)

    def test_backup_of_another_session_is_kept(self) -> None:
        # Two same-named targets sharing one state directory: the second save
        # rotates the first target's state into the .bak.
        shared = self.tmp / "shared"
        (self.tmp / "a").mkdir()
        (self.tmp / "b").mkdir()
        state_path = shared / "data.bin.state"
        save_session(self.tmp / "a" / "data.bin", state_path=state_path, saves=1)
        save_session(self.tmp / "b" / "data.bin", state_path=state_path, saves=1)
        from reliadl.session_commands import clean_session

        manager = StateManager(default_state_dir=str(shared))
        out = io.StringIO()
        with redirect_stdout(out):
            code = clean_session(self.tmp / "b" / "data.bin", remove=True, manager=manager)
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("Keeping", out.getvalue())
        self.assertEqual(sorted(snapshot(self.tmp)), ["a/data.bin.part", "shared/data.bin.state.bak"])

    @unittest.skipUnless(POSIX, "symlinks need privileges on Windows")
    def test_refuses_symlinks(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_bytes(b"keep")
        cases = {
            "part": self.part,
            "state": self.state,
            "bak": self.bak,
        }
        for name, path in cases.items():
            with self.subTest(name):
                save_session(self.target)
                moved = outside / name
                os.replace(path, moved)
                path.symlink_to(moved)
                before = snapshot(self.tmp)
                code, out = run_cli("clean", str(self.target), "--yes")
                self.assertEqual(code, 1, out)
                self.assertIn("symlink", out)
                self.assertEqual(snapshot(self.tmp), before)
                path.unlink()

    @unittest.skipUnless(POSIX, "symlinks need privileges on Windows")
    def test_refuses_a_symlinked_state_directory_and_target(self) -> None:
        real = self.tmp / "real"
        save_session(self.target, state_path=real / "data.bin.state")
        (self.tmp / ".ReliaDL").symlink_to(real)
        before = snapshot(self.tmp)
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 1, out)
        self.assertEqual(snapshot(self.tmp), before)

        link = self.tmp / "link.bin"
        link.symlink_to(self.target)
        code, out = run_cli("clean", str(link), "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn("symlink", out)

    def test_a_directory_is_not_a_target(self) -> None:
        code, out = run_cli("clean", str(self.tmp), "--yes")
        self.assertEqual(code, 1, out)

    @unittest.skipUnless(POSIX and getattr(os, "geteuid", lambda: 0)() != 0, "needs a file that cannot be read")
    def test_a_state_or_backup_that_cannot_be_read_is_refused(self) -> None:
        for name in ("state", "bak"):
            for argv in ((), ("--yes",)):
                with self.subTest(name, argv=argv):
                    save_session(self.target)
                    path = self.state if name == "state" else self.bak
                    path.chmod(0)
                    try:
                        code, out = run_cli("clean", str(self.target), *argv)
                    finally:
                        path.chmod(0o600)
                    self.assertEqual(code, 1, out)
                    self.assertIn("Nothing was removed", out)
                    self.assertTrue(self.part.exists() and self.state.exists() and self.bak.exists())

    def test_failed_deletion_stops_and_says_what_remains(self) -> None:
        save_session(self.target)
        real_unlink = Path.unlink

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name.endswith(".bak"):
                raise PermissionError(13, "denied")
            real_unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", unlink):
            code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 1, out)
        self.assertIn(f"Removed: {self.part}\n", out)
        self.assertIn(f"Could not remove: {self.bak}", out)
        self.assertIn(f"Still present: {self.state}\n", out)
        # The state is left, so running clean again can finish the job.
        code, out = run_cli("clean", str(self.target), "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot(self.tmp), {})


@unittest.skipUnless(POSIX, "Windows refuses to delete an open file by itself")
class TestDamagedState(SessionTestBase):
    """Damage that the JSON parser or int() would turn into a traceback."""

    def damaged(self) -> dict[str, str]:
        valid = save_session(self.target, saves=1).read_text()
        self.assertIn(f'"file_size": {4 * MB}', valid)
        return {
            "deeply nested": "[" * 100_000,
            "infinite size": valid.replace(f'"file_size": {4 * MB}', '"file_size": 1e999'),
            "infinite chunk end": valid.replace(f'"end_byte": {MB - 1}', '"end_byte": 1e999'),
        }

    def test_every_command_reports_a_corrupt_state(self) -> None:
        state = StateManager().get_state_path(self.target)
        commands = {
            "inspect-state": ["inspect-state", "--state-file", str(state)],
            "status": ["status", str(self.target)],
            "status of the directory": ["status", str(self.tmp)],
            "clean": ["clean", str(self.target)],
            "clean --yes": ["clean", str(self.target), "--yes"],
            "resume": ["resume", "--state-file", str(state)],
        }
        for damage, content in self.damaged().items():
            state.write_text(content)
            for name, argv in commands.items():
                with self.subTest(damage=damage, command=name):
                    code, out = run_cli(*argv)
                    self.assertEqual(code, 1, out)
                    self.assertRegex(out, "corrupt|unreadable")
                    self.assertEqual(state.read_text(), content)


class TestStateDirectoryIsAFile(SessionTestBase):
    def test_every_command_says_what_is_wrong(self) -> None:
        blocker = self.target.parent / ".ReliaDL"
        blocker.write_text("not a directory")
        state = blocker / f"{self.target.name}.state"
        for argv in (
            ["resume", "--state-file", str(state)],
            ["inspect-state", "--state-file", str(state)],
            ["status", str(self.target)],
            ["status", str(self.target.parent)],
            ["clean", str(self.target)],
            ["clean", str(self.target), "--yes"],
            ["download", "--url", "http://127.0.0.1:9/f", "--output", str(self.target)],
        ):
            with self.subTest(argv=argv[:1] + argv[2:]):
                code, out = run_cli(*argv)
                self.assertEqual(code, 1, out)
                self.assertIn(".ReliaDL is not a directory; remove it", out)
                self.assertEqual(blocker.read_text(), "not a directory")


@unittest.skipUnless(POSIX and os.geteuid() != 0, "needs permissions that are enforced")
class TestStateDirectoryMayNotBeOpened(SessionTestBase):
    def refuse(self, directory: Path) -> None:
        directory.chmod(0)
        self.addCleanup(directory.chmod, 0o700)

    def commands(self) -> list[list[str]]:
        state = self.target.parent / ".ReliaDL" / f"{self.target.name}.state"
        return [
            ["resume", "--state-file", str(state)],
            ["inspect-state", "--state-file", str(state)],
            ["status", str(self.target)],
            ["status", str(self.target.parent)],
            ["clean", str(self.target), "--yes"],
            ["download", "--url", "http://127.0.0.1:9/f", "--output", str(self.target)],
        ]

    def assert_all_report_an_error(self, commands: list[list[str]]) -> None:
        for argv in commands:
            with self.subTest(argv=argv[0], path=argv[-1][-12:]):
                code, out = run_cli(*argv)  # an uncaught exception fails here
                self.assertEqual(code, 1, out)
                self.assertIn("[ERROR]", out)
                self.assertIn(".ReliaDL", out)

    def test_a_state_directory_without_permissions(self) -> None:
        save_session(self.target)
        self.refuse(self.target.parent / ".ReliaDL")
        # Listing a directory that may not be read finds nothing rather than failing.
        self.assert_all_report_an_error([c for c in self.commands() if c[-1] != str(self.target.parent)])

    def test_a_link_into_a_directory_that_may_not_be_entered(self) -> None:
        private = self.target.parent / "private"
        (private / "state").mkdir(parents=True)
        (self.target.parent / ".ReliaDL").symlink_to(private / "state")
        self.refuse(private)
        self.assert_all_report_an_error(self.commands())

    def test_resume_raises_the_usual_error(self) -> None:
        state = save_session(self.target)
        self.refuse(state.parent)
        with self.assertRaises(StorageError):
            asyncio.run(DownloadEngine(_config()).resume(state))


class TestCleanDuringADownload(DownloadEngineTestBase):
    """A real engine is mid-session; clean must not pull its files away."""

    def attempt(self) -> None:
        self.attempts.append(run_cli("clean", str(self.output), "--yes"))
        self.dry_runs.append(run_cli("clean", str(self.output)))

    def check(self) -> None:
        self.assertTrue(self.attempts, "clean was never attempted")
        for code, out in self.attempts + self.dry_runs:
            self.assertEqual(code, 1, out)
            self.assertIn("running", out)
            self.assertNotIn("Removed", out)

    async def asyncSetUp(self) -> None:
        self.attempts: list[tuple[int, str]] = []
        self.dry_runs: list[tuple[int, str]] = []

    async def test_refused_while_chunks_are_in_flight_and_while_verifying(self) -> None:
        real_hash = download_engine.compute_file_hash

        def hashing(*args: object) -> str:
            self.attempt()
            return real_hash(*args)  # type: ignore[arg-type]

        def progressed(report: ProgressReport) -> None:
            if not self.attempts and report.chunks_complete < report.total_chunks:
                self.attempt()

        with mock.patch.object(download_engine, "compute_file_hash", hashing):
            result = await DownloadEngine(_config(), progress_callback=progressed).download(
                self.server.url, self.output, expected_hash=self.digest
            )
        self.check()
        self.assertEqual(len(self.attempts), 2)
        self.assertEqual(self.output.read_bytes(), self.payload)
        self.assertTrue(result.is_verified)

    async def test_refused_while_resume_revalidates(self) -> None:
        engine = DownloadEngine(_config(max_parallel_workers=1, checkpoint_interval_chunks=1))

        def stop(report: ProgressReport) -> None:
            if report.chunks_complete >= 2:
                engine.request_shutdown()

        engine._progress_callback = stop
        with self.assertRaises(Exception):
            await engine.download(self.server.url, self.output)

        resumed = DownloadEngine(_config())
        real = resumed._revalidate_chunks

        def revalidate(*args: object) -> None:
            self.attempt()
            real(*args)  # type: ignore[arg-type]

        with mock.patch.object(resumed, "_revalidate_chunks", revalidate):
            await resumed.resume(self.state_path)
        self.check()
        self.assertEqual(self.output.read_bytes(), self.payload)

    async def test_allowed_once_the_download_has_stopped(self) -> None:
        engine = DownloadEngine(_config(max_parallel_workers=1))

        def stop(report: ProgressReport) -> None:
            if report.chunks_complete >= 1:
                engine.request_shutdown()

        engine._progress_callback = stop
        with self.assertRaises(Exception):
            await engine.download(self.server.url, self.output)
        code, out = run_cli("clean", str(self.output), "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(list(self.tmp.iterdir()), [])


class _Metrics(BaseHTTPRequestHandler):
    status = 200

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        body = b"# HELP x\nreliadl_bytes_total 7\n"
        self.send_response(self.status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestTop(unittest.TestCase):
    def free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def test_offline_reports_no_numbers_and_fails(self) -> None:
        port = self.free_port()
        code, out = run_cli("top", "--metrics-port", str(port), "--once")
        self.assertEqual(code, 1, out)
        self.assertIn("offline", out)
        for invented in ("Active Downloads", "Throughput", "Bytes Delivered", "MB/s"):
            self.assertNotIn(invented, out)

    def serve(self, status: int) -> str:
        handler = type("Handler", (_Metrics,), {"status": status})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return str(server.server_address[1])

    def test_online_prints_what_the_server_says(self) -> None:
        code, out = run_cli("top", "--metrics-port", self.serve(200), "--once")
        self.assertEqual(code, 0, out)
        self.assertIn("reliadl_bytes_total 7", out)

    def test_an_error_answer_is_not_a_snapshot(self) -> None:
        code, out = run_cli("top", "--metrics-port", self.serve(500), "--once")
        self.assertEqual(code, 1, out)
        self.assertIn("500", out)

    def test_continuous_mode_keeps_polling_while_offline(self) -> None:
        with mock.patch("reliadl.cli.time.sleep", side_effect=[None, KeyboardInterrupt]):
            code, out = run_cli("top", "--metrics-port", str(self.free_port()))
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("offline at"), 2)


if __name__ == "__main__":
    unittest.main()
