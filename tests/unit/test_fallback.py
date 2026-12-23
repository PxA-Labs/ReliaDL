"""
Tests for the single-stream fallback (#42).

A real HTTP server on localhost plays the origins that cannot serve byte ranges:
with and without a Content-Length, cutting transfers short, compressing against
the request, redirecting, or advertising ranges it then ignores.
"""

from __future__ import annotations

import asyncio
import errno
import gzip
import hashlib
import io
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator, Optional
from unittest import mock

import structlog

from reliadl import cli, single_stream
from reliadl.download_engine import PART_SUFFIX, DownloadEngine
from reliadl.exceptions import (
    ClientError,
    DiskFullError,
    DownloadCancelledError,
    FileHashMismatchError,
    HTTPError,
    NetworkError,
    PreconditionFailedError,
    RangeNotSupportedError,
    ReliaDLError,
    StorageError,
)
from reliadl.models import DownloadConfig, DownloadResult, ProgressReport
from reliadl.progress_display import PlainProgress
from reliadl.scheduling import MirrorSelection
from reliadl.state_manager import StateManager
from tests.unit.test_download_engine import _RangeServer

MB = 1024 * 1024
BLOCK = 64 * 1024


class _PlainServer(ThreadingHTTPServer):
    """An origin whose shortcomings are switched on per test."""

    daemon_threads = True

    def __init__(self, payload: bytes) -> None:
        super().__init__(("127.0.0.1", 0), _PlainHandler)
        self.payload = payload
        self.framing = "length"  # "length", "chunked" or "close"
        self.head_status = 200
        self.advertise_ranges = False
        self.honour_first_range = False  # serve bytes=0-..., ignore later ranges
        self.empty_range_status: Optional[int] = None
        self.etag: Optional[str] = None
        self.encoding: Optional[str] = None
        self.get_status = 200
        self.fail_statuses: list[int] = []  # answered once each to plain GETs
        self.cut_after: list[int] = []  # bytes sent before hanging up, once each
        self.corrupt_first = False  # flip a byte in the first plain GET
        self.pause_after: Optional[int] = None
        self.gate = threading.Event()
        self.on_head = lambda: None
        self.on_pause = lambda: None
        self.plain_gets = 0
        self.head_length: Optional[int] = None  # a false Content-Length for HEAD
        self.on_plain_get = lambda: None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/file.bin"

    def handle_error(self, request, client_address) -> None:  # type: ignore[no-untyped-def]
        pass  # clients hang up on purpose in these tests


class _PlainHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _PlainServer

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _common_headers(self) -> None:
        srv = self.server
        if srv.advertise_ranges:
            self.send_header("Accept-Ranges", "bytes")
        if srv.etag:
            self.send_header("ETag", srv.etag)
        if srv.encoding:
            self.send_header("Content-Encoding", srv.encoding)

    def _empty(self, status: int, **headers: str) -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        srv = self.server
        srv.on_head()
        if self.path == "/moved":
            self._empty(302, Location="/file.bin")
            return
        self.send_response(srv.head_status)
        self._common_headers()
        if srv.framing == "length":
            length = len(srv.payload) if srv.head_length is None else srv.head_length
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def do_GET(self) -> None:
        srv = self.server
        if self.path == "/moved":
            self._empty(302, Location="/file.bin")
            return
        requested = self.headers.get("Range")
        if requested and srv.empty_range_status:
            self._empty(srv.empty_range_status, Content_Range="bytes */0")
            return
        if requested and srv.honour_first_range and requested.startswith("bytes=0-"):
            body = srv.payload[: int(requested.rpartition("-")[2]) + 1]
            self.send_response(206)
            self._common_headers()
            self.send_header("Content-Range", f"bytes 0-{len(body) - 1}/{len(srv.payload)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = srv.payload
        cut: Optional[int] = None
        if not requested:
            srv.plain_gets += 1
            srv.on_plain_get()
            if srv.fail_statuses:
                self._empty(srv.fail_statuses.pop(0))
                return
            if srv.cut_after:
                cut = srv.cut_after.pop(0)
            if srv.corrupt_first and srv.plain_gets == 1:
                body = bytes([body[0] ^ 1]) + body[1:]
        self._stream(body, cut, pause=not requested)

    def _stream(self, body: bytes, cut: Optional[int], pause: bool) -> None:
        srv = self.server
        self.send_response(srv.get_status)
        self._common_headers()
        if srv.framing == "length":
            self.send_header("Content-Length", str(len(body)))
        elif srv.framing == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Connection", "close")
        self.end_headers()
        end = len(body) if cut is None else cut
        for start in range(0, end, BLOCK):
            if pause and srv.pause_after is not None and start >= srv.pause_after:
                self.wfile.flush()
                srv.on_pause()
                srv.gate.wait(timeout=10)
            block = body[start:min(start + BLOCK, end)]
            if srv.framing == "chunked":
                block = b"%x\r\n%s\r\n" % (len(block), block)
            self.wfile.write(block)
        if cut is not None or srv.framing == "close":
            self.close_connection = True
        elif srv.framing == "chunked":
            self.wfile.write(b"0\r\n\r\n")


class _Base(unittest.TestCase):
    payload_size = 2 * MB + 4321

    def setUp(self) -> None:
        self.payload = os.urandom(self.payload_size)
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self.server = _PlainServer(self.payload)
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.gate.set)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.output = self.tmp / "out.bin"
        self.part = Path(str(self.output) + PART_SUFFIX)
        self.reports: list[ProgressReport] = []

    @property
    def state_path(self) -> Path:
        return StateManager().get_state_path(self.output)

    def engine(self, **settings: object) -> DownloadEngine:
        values: dict[str, object] = {
            "chunk_size_bytes": MB,
            "retry_base_delay_seconds": 0.0,
            "retry_jitter_factor": 0.0,
            "progress_update_interval_seconds": 0.0001,
            "http2": False,
        }
        values.update(settings)
        return DownloadEngine(DownloadConfig(**values), progress_callback=self.reports.append)

    def fetch(
        self, *, url: Optional[str] = None, expected_hash: Optional[str] = None, **settings: object
    ) -> DownloadResult:
        self.last_engine = self.engine(**settings)
        return asyncio.run(
            self.last_engine.download(url or self.server.url, self.output, expected_hash=expected_hash)
        )

    def assert_saved(self, result: DownloadResult) -> None:
        self.assertEqual(self.output.read_bytes(), self.payload)
        self.assertEqual(result.file_hash, self.digest)
        self.assertEqual(result.file_size, len(self.payload))
        self.assertTrue(result.single_stream)
        self.assert_nothing_left()

    def assert_nothing_left(self) -> None:
        self.assertFalse(self.part.exists())
        self.assertFalse(self.state_path.exists())

    def assert_fails(self, error: type[Exception], **kwargs) -> Exception:  # type: ignore[no-untyped-def]
        """The download fails, and an output file from before is still there."""
        self.output.write_bytes(b"precious")
        with self.assertRaises(error) as caught:
            self.fetch(**kwargs)
        self.assertEqual(self.output.read_bytes(), b"precious")
        self.assert_nothing_left()
        return caught.exception

    def manifest(self) -> Path:
        source = self.tmp / "source.bin"
        source.write_bytes(self.payload)
        target = self.tmp / "source.cgmanifest"
        with redirect_stdout(io.StringIO()):
            code = cli.main(
                ["manifest", "generate", "--file", str(source), "--chunk-size", "1MB", "-o", str(target)]
            )
        self.assertEqual(code, 0)
        return target


class TestFallbackSucceeds(_Base):
    def test_server_without_ranges(self) -> None:
        result = self.fetch()
        self.assert_saved(result)
        self.assertTrue(result.completeness_confirmed)
        self.assertFalse(result.is_verified)
        self.assertEqual(self.server.plain_gets, 1)

    def test_head_rejected(self) -> None:
        self.server.head_status = 405
        self.assert_saved(self.fetch())

    def test_redirect(self) -> None:
        self.assert_saved(self.fetch(url=self.server.url.replace("file.bin", "moved")))

    def test_expected_hash(self) -> None:
        result = self.fetch(expected_hash=f"sha256:{self.digest.upper()}")
        self.assert_saved(result)
        self.assertTrue(result.is_verified)

    def test_other_hash_algorithm(self) -> None:
        digest = hashlib.sha512(self.payload).hexdigest()
        result = self.fetch(expected_hash=digest, hash_algorithm="sha512")
        self.assertEqual(result.file_hash, digest)
        self.assertTrue(result.is_verified)

    def test_the_digest_comes_from_the_stream_not_a_second_read(self) -> None:
        with mock.patch("reliadl.download_engine.compute_file_hash", side_effect=AssertionError):
            self.assert_saved(self.fetch(expected_hash=self.digest))

    def test_replaces_an_existing_output(self) -> None:
        self.output.write_bytes(b"old")
        self.assert_saved(self.fetch())

    def test_creates_the_output_directory(self) -> None:
        self.output = self.tmp / "new" / "dir" / "out.bin"
        self.assertEqual(self.fetch().output_path.read_bytes(), self.payload)

    def test_bytes_of_an_earlier_partial_are_not_mixed_in(self) -> None:
        self.part.write_bytes(b"x" * (self.payload_size + MB))
        self.assert_saved(self.fetch())

    def test_rate_limit_applies(self) -> None:
        # A session's bucket starts empty, so every byte is paid for.
        engine = self.engine(max_bandwidth_bytes_per_sec=MB)
        started = time.monotonic()
        asyncio.run(engine.download(self.server.url, self.output))
        assert engine._limiter is not None
        self.assertEqual(engine._limiter.granted_bytes, self.payload_size)
        self.assertGreater(engine._limiter.wait_count, 0)
        self.assertGreater(time.monotonic() - started, 0.5)


class TestUnknownLength(_Base):
    def test_unconfirmed_end_of_stream_is_reported(self) -> None:
        for framing in ("chunked", "close"):
            with self.subTest(framing), structlog.testing.capture_logs() as logs:
                self.server.framing = framing
                result = self.fetch()
                self.assert_saved(result)
                self.assertFalse(result.completeness_confirmed)
                self.assertFalse(result.is_verified)
                self.assertIn("download.completeness_unconfirmed", [e["event"] for e in logs])

    def test_expected_hash_confirms_it(self) -> None:
        self.server.framing = "chunked"
        with structlog.testing.capture_logs() as logs:
            result = self.fetch(expected_hash=self.digest)
        self.assertTrue(result.completeness_confirmed)
        self.assertNotIn("download.completeness_unconfirmed", [e["event"] for e in logs])

    def test_silent_truncation_is_caught_by_the_hash(self) -> None:
        self.server.framing = "close"
        self.server.cut_after = [MB]
        self.assert_fails(FileHashMismatchError, expected_hash=self.digest)

    def test_broken_chunked_stream_is_retried(self) -> None:
        self.server.framing = "chunked"
        self.server.cut_after = [MB]
        self.assert_saved(self.fetch())
        self.assertEqual(self.server.plain_gets, 2)

    def test_progress_has_no_invented_total(self) -> None:
        self.server.framing = "chunked"
        self.fetch()
        running, final = self.reports[:-1], self.reports[-1]
        self.assertTrue(running)
        for report in running:
            self.assertIsNone(report.total_bytes)
            self.assertIsNone(report.percentage)
            self.assertIsNone(report.estimated_remaining_seconds)
        self.assertEqual((final.total_bytes, final.percentage), (self.payload_size, 100.0))
        self.assertEqual((final.total_chunks, final.chunks_complete), (1, 1))

    def test_disk_filling_up_is_a_clear_error(self) -> None:
        self.server.framing = "chunked"
        with mock.patch(
            "reliadl.single_stream._write", side_effect=OSError(errno.ENOSPC, "No space left on device")
        ):
            self.assert_fails(DiskFullError)
        self.assertEqual(self.server.plain_gets, 1)


class TestFallbackFailures(_Base):
    def test_truncation_restarts_from_zero(self) -> None:
        self.server.cut_after = [MB + 7, BLOCK]
        result = self.fetch(max_retries_per_chunk=3)
        self.assert_saved(result)
        self.assertEqual(result.chunks_retried, 1)
        self.assertEqual(self.server.plain_gets, 3)
        self.assertTrue(all(r.current_speed_bps >= 0 for r in self.reports))
        self.assertTrue(all(r.downloaded_bytes <= self.payload_size for r in self.reports))

    def test_truncation_that_persists_fails(self) -> None:
        self.server.cut_after = [MB] * 5
        self.assert_fails(NetworkError, max_retries_per_chunk=2)
        self.assertEqual(self.server.plain_gets, 2)

    def test_server_error_is_retried(self) -> None:
        self.server.fail_statuses = [503, 429]
        self.assert_saved(self.fetch())

    def test_client_error_is_not_retried(self) -> None:
        self.server.fail_statuses = [404]
        self.assert_fails(ClientError)
        self.assertEqual(self.server.plain_gets, 1)

    def test_partial_content_to_a_plain_request_is_refused(self) -> None:
        self.server.get_status = 206
        self.assert_fails(HTTPError)

    def test_hash_mismatch(self) -> None:
        self.assert_fails(FileHashMismatchError, expected_hash="00" * 32)

    def test_compressed_response_is_refused(self) -> None:
        self.server.payload = gzip.compress(self.payload)
        self.server.encoding = "gzip"
        for framing in ("length", "chunked"):
            with self.subTest(framing):
                self.server.framing = framing
                err = self.assert_fails(HTTPError)
                self.assertIn("gzip", str(err))

    def test_identity_encoding_header_is_harmless(self) -> None:
        self.server.encoding = "identity"
        self.assert_saved(self.fetch())

    def test_disk_space_is_checked_when_the_size_is_known(self) -> None:
        usage = mock.Mock(free=self.payload_size - 1)
        with mock.patch("reliadl.single_stream.shutil.disk_usage", return_value=usage):
            self.assert_fails(DiskFullError)
            self.fetch(pre_check_disk_space=False)

    def test_unwritable_target_is_a_storage_error(self) -> None:
        self.output.mkdir()
        with self.assertRaises(StorageError):
            self.fetch()
        # Only the rename failed, so the finished file is not thrown away.
        self.assertEqual(self.part.read_bytes(), self.payload)


class TestEmptyFile(_Base):
    payload_size = 0

    def test_empty_file(self) -> None:
        self.assert_saved(self.fetch())
        self.assertEqual(self.reports[-1].percentage, 100.0)

    def test_empty_file_behind_an_unsatisfiable_range(self) -> None:
        self.server.head_status = 405
        self.server.empty_range_status = 416
        self.assert_saved(self.fetch())


class TestFalseZeroLength(_Base):
    def test_ranges_advertised_and_a_zero_length_are_confirmed_by_a_get(self) -> None:
        self.server.advertise_ranges = True
        self.server.head_length = 0
        self.assert_saved(self.fetch())  # this server ignores Range, so one stream


class TestCancellation(_Base):
    def test_stop_during_the_transfer(self) -> None:
        self.server.pause_after = MB
        self.output.write_bytes(b"precious")

        async def run() -> None:
            engine = self.engine()
            loop = asyncio.get_running_loop()
            # Not from a progress report: those are throttled, so on a coarse clock
            # the last one before the pause may never be sent.
            self.server.on_pause = lambda: loop.call_soon_threadsafe(engine.request_shutdown)
            await engine.download(self.server.url, self.output)

        with self.assertRaises(DownloadCancelledError) as caught:
            asyncio.run(asyncio.wait_for(run(), 5))
        self.assertIsNone(caught.exception.state_file)
        self.assertIn("cannot be resumed", caught.exception.message)
        self.assertEqual(self.output.read_bytes(), b"precious")
        self.assert_nothing_left()

    def test_engine_is_usable_after_a_stop(self) -> None:
        async def run() -> DownloadResult:
            engine = self.engine()
            engine._progress_callback = lambda report: engine.request_shutdown()
            with self.assertRaises(DownloadCancelledError):
                await engine.download(self.server.url, self.output)
            engine._progress_callback = None
            return await engine.download(self.server.url, self.output)

        self.assert_saved(asyncio.run(run()))

    def test_stop_during_the_probe_is_not_forgotten(self) -> None:
        async def run() -> None:
            engine = self.engine()
            loop = asyncio.get_running_loop()
            self.server.on_head = lambda: loop.call_soon_threadsafe(engine.request_shutdown)
            await engine.download(self.server.url, self.output)

        for ranges in (False, True):
            with self.subTest(advertised=ranges):
                self.server.advertise_ranges = ranges
                self.server.pause_after = 0
                with self.assertRaises(DownloadCancelledError):
                    asyncio.run(asyncio.wait_for(run(), 5))
                self.assertFalse(self.output.exists())

    def test_task_cancellation_cleans_up(self) -> None:
        self.server.pause_after = MB
        with self.assertRaises(asyncio.TimeoutError):
            asyncio.run(asyncio.wait_for(self.engine().download(self.server.url, self.output), 0.5))
        self.assertFalse(self.output.exists())
        self.assert_nothing_left()


    def _stop_before_the_reply(self) -> str:
        """Interrupt once the plain GET has arrived and nothing has been answered."""

        async def run() -> None:
            engine = self.engine()
            loop = asyncio.get_running_loop()

            def arrived() -> None:
                loop.call_soon_threadsafe(engine.request_shutdown)
                self.server.gate.wait(timeout=10)

            self.server.on_plain_get = arrived
            await asyncio.wait_for(engine.download(self.server.url, self.output), timeout=10)

        with self.assertRaises(DownloadCancelledError) as caught:
            asyncio.run(run())
        return str(caught.exception)

    def test_an_earlier_session_that_is_kept_is_not_called_removed(self) -> None:
        self.part.write_bytes(b"earlier bytes")
        self.state_path.parent.mkdir()
        self.state_path.write_text("earlier state")

        message = self._stop_before_the_reply()

        self.assertNotIn("removed", message)
        self.assertIn("earlier session were kept", message)
        self.assertEqual(self.part.read_bytes(), b"earlier bytes")
        self.assertEqual(self.state_path.read_text(), "earlier state")

    def test_stopping_before_anything_was_written_says_so(self) -> None:
        message = self._stop_before_the_reply()
        self.assertNotIn("removed", message)
        self.assertNotIn("kept", message)
        self.assertIn("nothing was written", message)


class TestAdvertisedRangesIgnored(_Base):
    def test_falls_back_from_zero(self) -> None:
        self.server.advertise_ranges = True
        for etag in (None, '"v1"'):
            with self.subTest(etag=etag):
                self.server.etag = etag
                self.assert_saved(self.fetch())

    def test_changed_file_is_still_an_error(self) -> None:
        self.server.advertise_ranges = True
        self.server.etag = '"v1"'
        original = _PlainHandler.do_GET

        def newer(handler: _PlainHandler) -> None:
            handler.server.etag = '"v2"'  # HEAD named v1
            original(handler)

        with mock.patch.object(_PlainHandler, "do_GET", newer):
            with self.assertRaises(PreconditionFailedError):
                self.fetch()
        self.assertFalse(self.output.exists())

    def test_verified_chunks_are_not_thrown_away(self) -> None:
        # One chunk arrived as a proper 206, so the server can do ranges and the
        # session on disk is worth resuming.
        self.server.advertise_ranges = True
        self.server.honour_first_range = True
        with self.assertRaises(RangeNotSupportedError):
            self.fetch(max_parallel_workers=1)
        self.assertTrue(self.state_path.exists())
        self.assertFalse(self.output.exists())


    def test_a_mirror_that_ignores_ranges_is_named(self) -> None:
        # Giving up on the origin's ranges because of a mirror would be wrong.
        self.server.advertise_ranges = True
        mirror = self.server.url.replace("file.bin", "mirror.bin")
        with mock.patch(
            "reliadl.scheduling.TransferScheduler.select_mirror", return_value=MirrorSelection(url=mirror)
        ):
            with self.assertRaises(RangeNotSupportedError) as caught:
                self.fetch(mirrors=[mirror], adaptive_mirror_routing=True)
        self.assertEqual(caught.exception.url, mirror)
        self.assertTrue(self.state_path.exists())


class _HeldCall:
    """
    Stops the first matching call inside its thread until the test lets it go.

    ``os.pwrite`` and friends take the descriptor number as an argument, so a call
    held here has already committed to that number, whatever is closed meanwhile.
    """

    def __init__(self, real, *, patience: float = 10) -> None:  # type: ignore[no-untyped-def]
        self._real = real
        self._patience = patience
        self._lock = threading.Lock()
        self._event_loop_thread = threading.current_thread()
        self._taken = False
        self.first_argument: object = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def __call__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        with self._lock:
            hold = not self._taken and threading.current_thread() is not self._event_loop_thread
            self._taken = self._taken or hold
        if not hold:
            return self._real(*args, **kwargs)
        self.first_argument = args[0]
        self.entered.set()
        self.release.wait(self._patience)
        try:
            return self._real(*args, **kwargs)
        finally:
            self.finished.set()


@unittest.skipUnless(hasattr(os, "pwrite"), "holds os.pwrite and os.pread")
class TestNoThreadOutlivesTheSession(_Base):
    """Cancelling a task does not stop the thread it is waiting for."""

    def test_ranged_write_in_flight_does_not_reach_the_fallback_file(self) -> None:
        # Chunk 0 arrives as a 206 and its write is held; the other chunks get a
        # 200, which starts the fallback. The 206 carries different bytes so that
        # a write that lands in the wrong file shows.
        self.server.advertise_ranges = True
        wrong = bytes(b ^ 0xFF for b in self.payload)
        held = _HeldCall(os.pwrite, patience=1)
        original = _PlainHandler.do_GET

        def serve(handler: _PlainHandler) -> None:
            requested = handler.headers.get("Range")
            if requested and requested.startswith("bytes=0-"):
                handler.send_response(206)
                handler.send_header("Content-Range", f"bytes 0-{MB - 1}/{self.payload_size}")
                handler.send_header("Content-Length", str(MB))
                handler.end_headers()
                handler.wfile.write(wrong[:MB])
                return
            if requested:
                held.entered.wait(10)
            original(handler)

        real_write = single_stream._write
        ranged_write_was_over: list[bool] = []

        def write(part, data: bytes) -> None:  # type: ignore[no-untyped-def]
            real_write(part, data)
            if ranged_write_was_over:
                return
            ranged_write_was_over.append(held.finished.is_set())
            if not held.finished.is_set():
                # The number was closed under the held write. Whether this file
                # gets it is luck, so make sure of it, then let the write go on.
                if part.fileno() != held.first_argument:
                    os.dup2(part.fileno(), held.first_argument)  # type: ignore[arg-type]
                held.release.set()
                held.finished.wait(10)

        with (
            mock.patch.object(_PlainHandler, "do_GET", serve),
            mock.patch("os.pwrite", held),
            mock.patch("reliadl.single_stream._write", write),
        ):
            result = self.fetch(expected_hash=self.digest)
        self.assertTrue(held.entered.is_set(), "no ranged data was in flight")
        self.assertTrue(result.is_verified)
        self.assertTrue(self.output.read_bytes() == self.payload, "the ranged write corrupted the file")
        self.assertEqual(ranged_write_was_over, [True])
        self.assert_saved(result)

    async def _cancel_while_held(self, held: _HeldCall, task: asyncio.Task) -> None:  # type: ignore[type-arg]
        """Cancel repeatedly: the task may end only once the held call has."""
        await asyncio.to_thread(held.entered.wait, 10)
        self.assertTrue(held.entered.is_set())
        for _ in range(3):
            task.cancel()
            started = time.monotonic()
            await asyncio.wait({task}, timeout=0.1)
            self.assertLess(time.monotonic() - started, 2, "the event loop was blocked")
            self.assertFalse(task.done(), "the session ended with its thread still at work")
        held.release.set()
        started = time.monotonic()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(held.finished.is_set())

    async def _cancel_and_resume(self, url: str, name: str, real) -> None:  # type: ignore[no-untyped-def]
        held = _HeldCall(real)
        # A plain function, so that it still binds as a method.
        with mock.patch(name, lambda *args, **kwargs: held(*args, **kwargs)):
            engine = self.engine(checkpoint_interval_chunks=1)
            await self._cancel_while_held(held, asyncio.create_task(engine.download(url, self.output)))
        self.assertTrue(self.state_path.exists())
        await self.engine().resume(self.state_path)

    def test_cancelled_download_waits_for_its_writes_and_checkpoints(self) -> None:
        for name, real in (
            ("os.pwrite", os.pwrite),
            ("reliadl.state_manager.StateManager.save", StateManager.save),
        ):
            with self.subTest(name), _range_server(self.payload) as server:
                asyncio.run(self._cancel_and_resume(server.url, name, real))
                self.assertEqual(self.output.read_bytes(), self.payload)
                self.assert_nothing_left()
                self.output.unlink()

    def test_cancelled_resume_waits_for_its_revalidation_read(self) -> None:
        with _range_server(self.payload) as server:

            async def run() -> None:
                engine = self.engine(max_parallel_workers=1)
                engine._progress_callback = lambda r: r.chunks_complete and engine.request_shutdown()
                with self.assertRaises(DownloadCancelledError):
                    await engine.download(server.url, self.output)
                held = _HeldCall(os.pread)
                with mock.patch("os.pread", held):
                    task = asyncio.create_task(self.engine().resume(self.state_path))
                    await self._cancel_while_held(held, task)
                await self.engine().resume(self.state_path)

            asyncio.run(run())
        self.assertEqual(self.output.read_bytes(), self.payload)


@contextmanager
def _range_server(payload: bytes) -> Iterator[_RangeServer]:
    server = _RangeServer(payload)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


class TestResume(_Base):
    def test_a_new_single_stream_replaces_the_earlier_session_once_it_starts(self) -> None:
        self.server.advertise_ranges = True
        self.server.honour_first_range = True
        with self.assertRaises(RangeNotSupportedError):
            self.fetch(max_parallel_workers=1)
        self.server.advertise_ranges = self.server.honour_first_range = False

        self.server.fail_statuses = [404]
        with self.assertRaises(ClientError):
            self.fetch()
        self.assertTrue(self.part.exists())
        self.assertTrue(self.state_path.exists())

        self.assert_saved(self.fetch())

    def test_resume_needs_ranges_and_keeps_what_it_has(self) -> None:
        self.server.advertise_ranges = True
        self.server.honour_first_range = True
        with self.assertRaises(RangeNotSupportedError):
            self.fetch(max_parallel_workers=1)
        part = self.part.read_bytes()

        self.server.advertise_ranges = self.server.honour_first_range = False
        with self.assertRaises(RangeNotSupportedError) as caught:
            asyncio.run(self.engine().resume(self.state_path))
        self.assertIn("new download", str(caught.exception))
        self.assertEqual(self.part.read_bytes(), part)
        self.assertTrue(self.state_path.exists())


class TestPolicyAndManifest(_Base):
    def warnings(self) -> str:
        policy = self.last_engine.scheduling_policy
        assert policy is not None
        self.assertEqual(policy.chunk_plan, "single-stream")
        self.assertFalse(policy.adaptive_chunks or policy.adaptive_mirrors or policy.sub_block_repair)
        return "\n".join(policy.warnings)

    def test_default_session_says_it_cannot_be_resumed(self) -> None:
        self.fetch()
        text = self.warnings()
        self.assertIn("cannot be resumed", text)
        self.assertNotIn("mirror", text)
        self.assertNotIn("Adaptive", text)

    def test_settings_that_do_not_apply_are_named(self) -> None:
        self.fetch(
            adaptive_chunk_sizing=True,
            adaptive_mirror_routing=True,
            mirrors=["http://127.0.0.1:9/file.bin"],
        )
        text = self.warnings()
        self.assertIn("Adaptive chunk sizing has no effect", text)
        self.assertIn("mirrors are not used", text)

    def test_manifest_verifies_the_whole_file(self) -> None:
        path = str(self.manifest())
        for framing in ("length", "chunked"):
            for algorithm in ("sha256", "sha512"):
                with self.subTest(framing=framing, algorithm=algorithm):
                    self.server.framing = framing
                    result = self.fetch(manifest_path=path, hash_algorithm=algorithm)
                    self.assertTrue(result.is_verified)
                    self.assertTrue(result.completeness_confirmed)
                    self.assertIn("whole file", self.warnings())

    def test_manifest_catches_corruption(self) -> None:
        self.server.corrupt_first = True
        self.assert_fails(FileHashMismatchError, manifest_path=str(self.manifest()))

    def test_manifest_and_expected_hash_must_both_match(self) -> None:
        path = str(self.manifest())
        self.assert_fails(FileHashMismatchError, manifest_path=path, expected_hash="00" * 32)

    def test_manifest_size_bounds_a_stream_without_a_length(self) -> None:
        path = str(self.manifest())
        self.server.payload = self.payload + b"extra"
        self.server.framing = "chunked"
        self.assert_fails(ReliaDLError, manifest_path=path)
        self.server.framing = "length"
        self.assert_fails(PreconditionFailedError, manifest_path=path)

    def test_manifest_detects_truncation_without_a_length(self) -> None:
        path = str(self.manifest())
        self.server.framing = "close"
        self.server.cut_after = [MB]
        self.assert_saved(self.fetch(manifest_path=path))
        self.assertEqual(self.server.plain_gets, 2)


class TestCommandLine(_Base):
    def cli(self, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["download", "--url", self.server.url, "-o", str(self.output), *extra])
        return code, out.getvalue()

    def test_known_length(self) -> None:
        code, out = self.cli()
        self.assertEqual(code, 0, out)
        self.assertIn("chunks=single-stream", out)
        self.assertIn("cannot be resumed", out)
        self.assertNotIn("parallel download", out)
        self.assertIn(self.digest, out)
        self.assertNotIn("not confirmed", out)
        self.assertNotIn("1 chunks", out)

    def test_unknown_length_is_not_presented_as_verified(self) -> None:
        self.server.framing = "chunked"
        code, out = self.cli()
        self.assertEqual(code, 0, out)
        self.assertIn("not confirmed", out)
        self.assertNotIn("(verified)", out)

    def test_keyboard_interrupt_does_not_promise_a_resume(self) -> None:
        # Where signals cannot be handled (Windows), Ctrl+C surfaces like this.
        real = DownloadEngine.download

        async def interrupted(engine: DownloadEngine, *args: object, **kwargs: object) -> None:
            await real(engine, *args, **kwargs)  # type: ignore[arg-type]
            raise KeyboardInterrupt

        with mock.patch.object(DownloadEngine, "download", interrupted):
            code, out = self.cli()
        self.assertEqual(code, 130)
        self.assertNotIn("reliadl resume", out)

    def test_a_finished_file_that_cannot_be_moved_is_kept(self) -> None:
        self.output.write_bytes(b"old")
        part = self.output.resolve().with_name(self.output.name + ".part")
        real = os.replace

        def replace(source: object, target: object) -> None:
            if str(target) == str(self.output.resolve()):
                raise PermissionError(13, "The process cannot access the file")
            real(source, target)  # type: ignore[arg-type]

        with mock.patch("os.replace", replace):
            code, out = self.cli()

        self.assertEqual(code, 1, out)
        self.assertIn(f"It is kept in {part}", out)
        self.assertIn(f"rename it to {self.output.name}", out)
        self.assertIn("downloading again would replace it", out)
        self.assertEqual(part.read_bytes(), self.payload)
        self.assertEqual(self.output.read_bytes(), b"old")

        # Nothing ties the file to a session, so neither command may treat it as one.
        for argv in (["status", str(self.output)], ["clean", str(self.output), "--yes"]):
            text = io.StringIO()
            with redirect_stdout(text):
                code = cli.main(argv)
            self.assertEqual(code, 1, text.getvalue())
            self.assertIn(f"{part} exists, but no state file ties it", text.getvalue())
        self.assertEqual(part.read_bytes(), self.payload)

    def test_progress_line_with_an_unknown_total(self) -> None:
        self.server.framing = "chunked"
        self.fetch()
        err = io.StringIO()
        clock = iter(range(0, 10_000, 10))  # every report is due
        with PlainProgress(err, clock=lambda: float(next(clock))) as display:
            for report in self.reports:
                display.update(report)
        self.assertIn("size unknown", err.getvalue())
        self.assertIn("100.00%", err.getvalue())


if __name__ == "__main__":
    unittest.main()
