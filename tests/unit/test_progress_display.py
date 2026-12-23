"""
Tests for the download progress display (#43).

The terminal behaviour is checked by running the real CLI in a pseudo-terminal
against a local server.
"""

from __future__ import annotations

import io
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest import mock

from reliadl.download_engine import DownloadEngine
from reliadl.models import ProgressReport
from reliadl.progress_display import (
    LiveProgress,
    PlainProgress,
    chunk_matrix,
    create_progress_display,
)
from tests.unit.test_download_engine import DownloadEngineTestBase, _config, _RangeServer

MB = 1024 * 1024
ROOT = Path(__file__).resolve().parents[2]
ESC = "\x1b"
# A colour is an SGR parameter 30-49 or 90-107; bold and dim are not colours.
COLOUR = re.compile(r"\x1b\[(?:\d+;)*(?:3\d|4\d|9\d|10[0-7])(?:;\d+)*m")


def report(downloaded: int = MB, total: Optional[int] = 4 * MB, **overrides: object) -> ProgressReport:
    values: dict[str, object] = dict(
        download_id="d",
        timestamp=datetime.now(timezone.utc),
        total_bytes=total,
        downloaded_bytes=downloaded,
        percentage=None if total is None else 100.0 * downloaded / total,
        total_chunks=4,
        chunks_complete=1,
        chunks_in_progress=2,
        chunks_failed=0,
        chunks_pending=1,
        current_speed_bps=2.0 * MB,
        average_speed_bps=1.0 * MB,
        elapsed_seconds=5.0,
        estimated_remaining_seconds=None if total is None else 3.0,
        active_workers=2,
        chunk_map="#>>.",
    )
    values.update(overrides)
    return ProgressReport(**values)  # type: ignore[arg-type]


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class TestPlain(unittest.TestCase):
    def test_lines_are_throttled_and_free_of_control_characters(self) -> None:
        out, clock = io.StringIO(), Clock()
        with PlainProgress(out, clock=clock) as display:
            for i in range(100):
                display.update(report(downloaded=i * 1000))
                clock.now += 0.1
            display.update(report(downloaded=4 * MB))
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 3)  # first, after 5 s, and the last one
        self.assertIn("100.00%", lines[-1])
        self.assertNotIn(ESC, out.getvalue())
        self.assertNotIn("\r", out.getvalue())

    def test_unknown_total_has_no_percentage_or_eta(self) -> None:
        out = io.StringIO()
        with PlainProgress(out) as display:
            display.update(report(total=None))
        text = out.getvalue()
        self.assertIn("1.00 MB", text)
        self.assertIn("size unknown", text)
        self.assertIn("2.00 MB/s", text)
        self.assertIn("elapsed 5s", text)
        self.assertNotIn("%", text)
        self.assertNotIn("ETA", text)

    def test_a_finished_file_shows_the_average_speed_and_no_eta(self) -> None:
        out = io.StringIO()
        with PlainProgress(out) as display:
            display.update(report(downloaded=4 * MB, current_speed_bps=0.0, estimated_remaining_seconds=0.0))
        self.assertIn("avg 1.00 MB/s", out.getvalue())
        self.assertNotIn("ETA", out.getvalue())
        self.assertNotIn(" 0 B/s", out.getvalue())

    def test_no_report_prints_nothing(self) -> None:
        out = io.StringIO()
        with PlainProgress(out):
            pass
        self.assertEqual(out.getvalue(), "")


class TestSelection(unittest.TestCase):
    def test_rich_only_for_a_capable_terminal(self) -> None:
        self.assertIsInstance(create_progress_display(Tty(), {"TERM": "xterm"}), LiveProgress)
        self.assertIsInstance(create_progress_display(Tty(), {"TERM": "dumb"}), PlainProgress)
        self.assertIsInstance(create_progress_display(Tty(), {"TERM": "unknown"}), PlainProgress)
        self.assertIsInstance(create_progress_display(io.StringIO(), {"TERM": "xterm"}), PlainProgress)
        self.assertIsInstance(
            create_progress_display(io.StringIO(), {"TERM": "xterm", "FORCE_COLOR": "1"}), PlainProgress
        )


class TestLive(unittest.TestCase):
    def render(self, *reports: ProgressReport, environ: Optional[dict[str, str]] = None) -> str:
        out = Tty()
        with LiveProgress(out, environ=environ or {"TERM": "xterm-256color"}, width=80) as display:
            for item in reports:
                display.update(item)
        return out.getvalue()

    def test_shows_speed_eta_matrix_and_workers(self) -> None:
        text = self.render(report())
        for part in ("25.0%", "2.00 MB/s", "ETA 3s", "workers 2", "chunks 1/4"):
            self.assertIn(part, re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text))
        self.assertIn(ESC + "[?25l", text)
        self.assertGreater(text.rfind(ESC + "[?25h"), text.rfind(ESC + "[?25l"))

    def test_unknown_total(self) -> None:
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", self.render(report(total=None, total_chunks=1, chunk_map=">")))
        self.assertIn("size unknown", text)
        self.assertIn("elapsed 5s", text)
        self.assertNotIn("%", text)
        self.assertNotIn("ETA", text)

    def test_no_color(self) -> None:
        coloured = self.render(report())
        plain = self.render(report(), environ={"TERM": "xterm-256color", "NO_COLOR": "1"})
        self.assertRegex(coloured, COLOUR)
        self.assertNotRegex(plain, COLOUR)

    def test_redraws_are_throttled(self) -> None:
        out, clock = Tty(), Clock()
        display = LiveProgress(out, clock=clock, environ={"TERM": "xterm"}, width=80)
        with display:
            for i in range(500):
                display.update(report(downloaded=i))
        self.assertLess(out.getvalue().count("workers"), 5)

    def test_terminal_is_restored_after_an_error(self) -> None:
        out = Tty()
        stderr = sys.stderr
        with self.assertRaises(KeyboardInterrupt):
            with LiveProgress(out, environ={"TERM": "xterm"}) as display:
                display.update(report())
                raise KeyboardInterrupt
        self.assertGreater(out.getvalue().rfind(ESC + "[?25h"), out.getvalue().rfind(ESC + "[?25l"))
        self.assertIs(sys.stderr, stderr)

    def test_print_and_log_handlers_are_redirected_only_while_live(self) -> None:
        out = Tty()
        handler = logging.StreamHandler(out)
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        with mock.patch("sys.stderr", out), mock.patch("sys.stdout", io.StringIO()) as piped:
            with LiveProgress(out, environ={"TERM": "xterm"}) as display:
                display.update(report())
                self.assertIsNot(sys.stderr, out)
                self.assertIsNot(handler.stream, out)
                self.assertIs(sys.stdout, piped)  # a redirected stdout is left alone
            self.assertIs(sys.stderr, out)
            self.assertIs(handler.stream, out)

    def test_a_broken_stream_does_not_break_the_download(self) -> None:
        class Broken(Tty):
            def write(self, text: str) -> int:
                raise OSError("gone")

        with redirect_stderr(io.StringIO()):
            with LiveProgress(Broken(), environ={"TERM": "xterm"}) as display:
                display.update(report())
                display.update(report())


class TestStalled(unittest.TestCase):
    def setUp(self) -> None:
        self.out, self.clock = Tty(), Clock()
        self.display = LiveProgress(self.out, clock=self.clock, environ={"TERM": "xterm"}, width=80)
        self.addCleanup(self.display.close)
        self.seen = 0

    def drawn(self) -> str:
        """What has been written since the last call, without control sequences."""
        text = self.out.getvalue()[self.seen:]
        self.seen += len(text)
        return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)

    def test_speed_and_eta_are_withdrawn_when_no_bytes_arrive(self) -> None:
        self.display.update(report())
        self.drawn()
        self.clock.now += 1
        self.display.tick()
        self.assertNotIn("stalled", self.drawn())  # an ordinary gap between reports

        self.clock.now += 5
        self.display.update(report())  # a report with no new bytes is no sign of life
        self.display.tick()
        text = self.drawn()
        for part in ("stalled", "0 B/s", "ETA --", "25.0%"):
            self.assertIn(part, text)
        self.assertNotIn("2.00 MB/s", text)
        self.assertNotIn("ETA 3s", text)

        self.clock.now += 1
        self.display.update(report(downloaded=2 * MB))
        text = self.drawn()
        self.assertIn("2.00 MB/s", text)
        self.assertNotIn("stalled", text)

    def test_a_tick_before_any_report_starts_nothing(self) -> None:
        self.display.tick()
        self.assertEqual(self.out.getvalue(), "")

    def test_a_finished_file_is_not_stalled(self) -> None:
        self.display.update(report(downloaded=4 * MB))
        self.clock.now += 60
        self.display.tick()
        self.assertNotIn("stalled", self.drawn())


class TestRelease(unittest.TestCase):
    def test_one_failing_step_does_not_leave_streams_redirected(self) -> None:
        class Failing(Tty):
            broken = False

            def write(self, text: str) -> int:
                if self.broken:
                    raise OSError("gone")
                return super().write(text)

        screen, stderr, stdout = Failing(), Tty(), Tty()
        handler = logging.StreamHandler(stderr)
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        with mock.patch("sys.stderr", stderr), mock.patch("sys.stdout", stdout):
            with LiveProgress(screen, environ={"TERM": "xterm"}) as display:
                display.update(report())
                sys.stderr.write("no newline yet")  # held back until the flush
                screen.broken = True
            self.assertIs(sys.stderr, stderr)
            self.assertIs(sys.stdout, stdout)
            self.assertIs(handler.stream, stderr)


class TestChunkMatrix(unittest.TestCase):
    def test_one_cell_per_chunk_when_they_fit(self) -> None:
        rows, per_cell = chunk_matrix("#>.x", width=40, max_rows=4)
        self.assertEqual(rows, ["#>.x"])
        self.assertEqual(per_cell, 1)

    def test_thousands_of_chunks_stay_bounded_and_keep_what_matters(self) -> None:
        chunk_map = "#" * 5000 + "x" + "#" * 999 + ">" * 4 + "." * 3996
        rows, per_cell = chunk_matrix(chunk_map, width=60, max_rows=4)
        self.assertLessEqual(len(rows), 4)
        self.assertTrue(all(len(row) <= 60 for row in rows))
        cells = "".join(rows)
        self.assertGreater(per_cell, 1)
        self.assertEqual(cells.count("x"), 1)  # one failure is never averaged away
        self.assertIn(">", cells)
        self.assertTrue(cells.startswith("#") and cells.endswith("."))


class TestEngineChunkMap(DownloadEngineTestBase):
    async def test_reports_carry_the_status_of_each_chunk(self) -> None:
        reports: list[ProgressReport] = []
        await DownloadEngine(_config(), progress_callback=reports.append).download(self.server.url, self.output)
        self.assertEqual(reports[-1].chunk_map, "#" * 6)
        for item in reports:
            self.assertEqual(len(item.chunk_map), item.total_chunks)
            self.assertEqual(item.chunk_map.count("#"), item.chunks_complete)
            self.assertEqual(item.chunk_map.count(">"), item.chunks_in_progress)


@unittest.skipUnless(os.name == "posix", "needs a pseudo-terminal")
class TestRealTerminal(unittest.TestCase):
    """The installed command path, in a pseudo-terminal."""

    def setUp(self) -> None:
        self.payload = os.urandom(3 * MB)
        self.server = _RangeServer(self.payload)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.gate.set)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_in_pty(self, env: dict[str, str], interrupt_on: Optional[bytes] = None) -> tuple[int, str]:
        import pty
        import select

        leader, follower = pty.openpty()
        environment = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "FORCE_COLOR")}
        environment.update({"PYTHONPATH": str(ROOT), "COLUMNS": "90", "LINES": "30", **env})
        process = subprocess.Popen(
            [sys.executable, "-m", "reliadl.cli", "download", "--url", self.server.url,
             "--output", str(self.tmp / "out.bin"), "--chunk-size", "1MB", "--workers", "2"],
            stdout=follower, stderr=follower, cwd=self.tmp, env=environment,
        )
        os.close(follower)
        seen = b""
        deadline = time.monotonic() + 30
        try:
            while time.monotonic() < deadline:
                if select.select([leader], [], [], 0.05)[0]:
                    try:
                        data = os.read(leader, 65536)
                    except OSError:  # Linux reports a closed pty this way
                        break
                    if not data:
                        break
                    seen += data
                    if interrupt_on and interrupt_on in seen:
                        process.send_signal(signal.SIGINT)
                        interrupt_on = None
                elif process.poll() is not None:
                    break
            return process.wait(timeout=10), seen.decode("utf-8", "replace")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(leader)

    def assert_cursor_restored(self, text: str) -> None:
        self.assertIn(ESC + "[?25l", text)
        self.assertGreater(text.rfind(ESC + "[?25h"), text.rfind(ESC + "[?25l"), repr(text[-400:]))

    def test_live_display(self) -> None:
        code, text = self.run_in_pty({"TERM": "xterm-256color"})
        self.assertEqual(code, 0, text)
        self.assertIn("workers ", text)
        self.assertIn("[SUCCESS]", text)
        self.assert_cursor_restored(text)

    def test_log_lines_are_printed_above_the_live_region(self) -> None:
        self.server.fail_once = {2 * MB: 503}  # retried after the first chunks arrived
        code, text = self.run_in_pty({"TERM": "xterm-256color"})
        self.assertEqual(code, 0, text)
        before = text[:text.index("chunk.retry")]
        self.assertIn(ESC + "[?25l", before)
        # The live region was erased on the line the record is written to.
        self.assertIn(ESC + "[2K", before[before.rfind("\n"):])

    def test_ctrl_c_restores_the_terminal(self) -> None:
        self.server.gate_from = MB  # holds the transfer open after the first chunk
        self.server.chunk_delay = 0.6
        code, text = self.run_in_pty({"TERM": "xterm-256color"}, interrupt_on=b"workers ")
        self.assertEqual(code, 130, text)
        self.assertIn("resume", text)
        self.assert_cursor_restored(text)

    def test_a_stalled_transfer_is_shown_as_stalled(self) -> None:
        self.server.gate_from = MB  # nothing arrives after the first chunk
        code, text = self.run_in_pty({"TERM": "xterm-256color"}, interrupt_on=b"stalled")
        self.assertEqual(code, 130, text)

    def test_piped_output_is_free_of_control_characters(self) -> None:
        environment = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "FORCE_COLOR")}
        result = subprocess.run(
            [sys.executable, "-m", "reliadl.cli", "download", "--url", self.server.url,
             "--output", str(self.tmp / "out.bin")],
            capture_output=True, text=True, cwd=self.tmp, timeout=60,
            env={**environment, "PYTHONPATH": str(ROOT), "TERM": "xterm"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[SUCCESS]", result.stdout)
        self.assertNotIn("progress:", result.stdout)  # progress is stderr's
        self.assertIn("100.00%", result.stderr)
        for stream in (result.stdout, result.stderr):
            self.assertNotIn(ESC, stream)
            self.assertNotIn("\r", stream)

    def test_dumb_terminal_gets_plain_text(self) -> None:
        code, text = self.run_in_pty({"TERM": "dumb"})
        self.assertEqual(code, 0, text)
        self.assertIn("progress: ", text)
        self.assertNotIn(ESC, text)


if __name__ == "__main__":
    unittest.main()
