"""
Tests for ``reliadl inspect-state`` against real persisted files.
"""

import json
import logging
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Callable

import structlog

from reliadl.cli import main
from reliadl.models import (
    ChunkState,
    ChunkStatus,
    DownloadState,
    DownloadStatistics,
    DownloadStatus,
)
from reliadl.state_manager import StateManager

REPO_ROOT = Path(__file__).resolve().parents[2]


def _state(directory: Path) -> DownloadState:
    return DownloadState(
        download_id="inspect-test",
        url="http://example.com/payload.bin",
        target_path=str(directory / "payload.bin"),
        file_size=1500,
        chunk_size=500,
        status=DownloadStatus.FAILED,
        chunks=[
            ChunkState(index=0, start_byte=0, end_byte=499, status=ChunkStatus.COMPLETE),
            ChunkState(
                index=1, start_byte=500, end_byte=999,
                status=ChunkStatus.FAILED, retries=2, error="connection reset",
            ),
            ChunkState(
                index=2, start_byte=1000, end_byte=1499,
                status=ChunkStatus.ABANDONED, retries=3, error="HTTP 404",
            ),
        ],
        statistics=DownloadStatistics(bytes_completed=500, bytes_total=1500),
    )


def _restore_logging() -> Callable[[], None]:
    """Capture the logging configuration; the result puts it back."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    configured, config = structlog.is_configured(), structlog.get_config()

    def restore() -> None:
        root.handlers[:] = handlers
        root.setLevel(level)
        if configured:
            structlog.configure(**config)
        else:
            structlog.reset_defaults()

    return restore


def _snapshot(directory: Path) -> dict:
    """Names, contents and mtimes, so any write at all is detected."""
    return {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns)
        for p in directory.iterdir()
    }


class InspectStateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "payload.bin.state"
        self.backup = self.dir / "payload.bin.state.bak"
        # --json configures logging for the whole process.
        self.addCleanup(_restore_logging())

    def save_with_backup(self) -> None:
        manager = StateManager()
        state = _state(self.dir)
        manager.save(state, self.path)
        manager.save(state, self.path)

    def inspect(self, path: Path, *flags: str) -> tuple:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["inspect-state", "--state-file", str(path), *flags])
        return code, out.getvalue(), err.getvalue()

    def inspect_json(self, path: Path) -> dict:
        code, out, err = self.inspect(path, "--json")
        self.assertEqual(code, 0, out + err)
        return json.loads(out)


class TestReport(InspectStateTestCase):
    def test_json_reports_identity_retries_and_failures(self) -> None:
        StateManager().save(_state(self.dir), self.path)

        report = self.inspect_json(self.path)

        self.assertEqual(report["state_file"], str(self.path))
        self.assertEqual(report["download_id"], "inspect-test")
        self.assertEqual(report["version"], "1.0.0")
        self.assertEqual(report["output_path"], str(self.dir / "payload.bin"))
        self.assertEqual(report["bytes_total"], 1500)
        self.assertEqual(report["bytes_downloaded"], 500)
        self.assertEqual(report["retry_count"], 5)
        self.assertEqual(report["failed_chunks"], 1)
        self.assertEqual(report["abandoned_chunks"], 1)
        self.assertEqual(
            report["failures"],
            [
                {"chunk_index": 1, "message": "connection reset"},
                {"chunk_index": 2, "message": "HTTP 404"},
            ],
        )
        self.assertFalse(report["recovered_from_backup"])

    def test_bytes_total_falls_back_to_file_size_without_statistics(self) -> None:
        state = _state(self.dir)
        state.statistics = None
        StateManager().save(state, self.path)

        self.assertEqual(self.inspect_json(self.path)["bytes_total"], 1500)

    def test_text_report_shows_retries_and_failures(self) -> None:
        StateManager().save(_state(self.dir), self.path)

        code, out, _ = self.inspect(self.path)

        self.assertEqual(code, 0)
        self.assertIn("Retries          : 5", out)
        self.assertIn("Abandoned Chunks : 1", out)
        self.assertIn("Chunk 2: HTTP 404", out)
        self.assertNotIn("Recovery", out)


class TestClassification(InspectStateTestCase):
    def test_state_file_with_manifest_in_its_name_is_read_as_state(self) -> None:
        for name in ("my_manifest.bin.state", "my_manifest.bin.state.bak"):
            with self.subTest(name=name):
                path = self.dir / name
                path.write_text(_state(self.dir).to_json(), encoding="utf-8")

                self.assertEqual(self.inspect_json(path)["download_id"], "inspect-test")

    def test_broken_manifest_fails_as_a_manifest(self) -> None:
        path = self.dir / "release.cgmanifest"
        path.write_text("{not json", encoding="utf-8")

        code, out, _ = self.inspect(path)

        self.assertEqual(code, 1)
        self.assertIn("Failed to parse manifest", out)
        self.assertNotIn("Traceback", out)


class TestRecoveryIsReadOnly(InspectStateTestCase):
    def assert_recovered_without_writing(self) -> None:
        before = _snapshot(self.dir)

        report = self.inspect_json(self.path)
        code, out, _ = self.inspect(self.path)

        self.assertTrue(report["recovered_from_backup"])
        self.assertEqual(report["download_id"], "inspect-test")
        self.assertEqual(code, 0)
        self.assertIn("Recovery         : Primary state unusable; showing backup", out)
        self.assertEqual(_snapshot(self.dir), before)

    def test_corrupt_primary(self) -> None:
        self.save_with_backup()
        self.path.write_text("{not valid json", encoding="utf-8")
        self.assert_recovered_without_writing()

    def test_binary_garbage_primary(self) -> None:
        self.save_with_backup()
        self.path.write_bytes(b"\xff\xfe\x00garbage")
        self.assert_recovered_without_writing()

    def test_missing_primary(self) -> None:
        self.save_with_backup()
        self.path.unlink()
        self.assert_recovered_without_writing()


class TestUnusableInput(InspectStateTestCase):
    def assert_clean_failure(self, expected: str) -> None:
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                code, out, err = self.inspect(self.path, *flags)
                # With --json, stdout carries the report or nothing.
                message = err if flags else out
                self.assertEqual(code, 1)
                self.assertIn(expected, message)
                self.assertNotIn("Traceback", out + err)
                if flags:
                    self.assertEqual(out, "")

    def test_missing(self) -> None:
        self.assert_clean_failure("does not exist")

    def test_corrupt_without_backup(self) -> None:
        self.path.write_text("not valid state", encoding="utf-8")
        self.assert_clean_failure("corrupted")

    def test_corrupt_primary_and_backup_are_left_alone(self) -> None:
        self.path.write_text("not valid state", encoding="utf-8")
        self.backup.write_text("also not valid", encoding="utf-8")
        before = _snapshot(self.dir)

        self.assert_clean_failure("corrupted")

        self.assertEqual(_snapshot(self.dir), before)

    def test_incompatible_schemas(self) -> None:
        good = _state(self.dir).to_dict()
        cases = {
            "unknown field": {**good, "added_in_a_later_release": 1},
            "null chunks": {**good, "chunks": None},
            "text file size": {**good, "file_size": "large"},
            "negative file size": {**good, "file_size": -1},
            "numeric timestamp": {**good, "created_at": 5},
            "numeric status": {**good, "status": 5},
        }
        for label, payload in cases.items():
            with self.subTest(label):
                self.path.write_text(json.dumps(payload), encoding="utf-8")
                self.assert_clean_failure("incompatible")


class TestJsonStdout(InspectStateTestCase):
    def test_log_records_emitted_during_the_command_go_to_stderr(self) -> None:
        # A fresh interpreter, because the bug is structlog's unconfigured
        # default (print to stdout), which other tests in this process replace.
        StateManager().save(_state(self.dir), self.path)
        script = (
            "import sys\n"
            "from reliadl import cli\n"
            "from reliadl.state_manager import StateManager\n"
            "real = StateManager.load\n"
            "def load(self, *args, **kwargs):\n"
            "    cli.get_logger('reliadl.test').warning('library.noise')\n"
            "    return real(self, *args, **kwargs)\n"
            "StateManager.load = load\n"
            "sys.exit(cli.main(['inspect-state', '--state-file', sys.argv[1], '--json']))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.path)],
            capture_output=True, text=True, cwd=REPO_ROOT, timeout=60,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["download_id"], "inspect-test")
        self.assertIn("library.noise", result.stderr)


class TestLoggingIsRestored(unittest.TestCase):
    """--json configures logging for the whole process; later tests must not see it."""

    def test_a_json_report_test_leaves_logging_as_it_was(self) -> None:
        def configuration() -> tuple:
            root = logging.getLogger()
            return structlog.is_configured(), structlog.get_config(), list(root.handlers), root.level

        before = configuration()
        result = unittest.TestResult()

        TestReport("test_json_reports_identity_retries_and_failures").run(result)

        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual(configuration(), before)


if __name__ == "__main__":
    unittest.main()
