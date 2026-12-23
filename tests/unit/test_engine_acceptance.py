"""
Acceptance of the engine epic (#39): the criteria that only the whole program can show.

A real engine against a local server for the rate limit, and real CLI processes
for Ctrl+C, resume and the single-stream fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import signal
import time
import unittest
from typing import Any
from unittest import mock

from reliadl.download_engine import DownloadEngine
from reliadl.exceptions import DownloadCancelledError
from reliadl.models import ChunkStatus, DownloadResult, DownloadStatus, ProgressReport
from reliadl.rate_limiter import TokenBucketRateLimiter
from reliadl.state_manager import StateManager
from tests.unit.test_download_engine import DownloadEngineTestBase, _config
from tests.unit.test_session_lock import POSIX, LockTestBase

MB = 1024 * 1024


class TestRateLimit(DownloadEngineTestBase):
    payload_size = 5 * MB

    async def test_the_whole_transfer_is_within_three_percent_of_the_limit(self) -> None:
        limit = MB
        engine = DownloadEngine(_config(max_bandwidth_bytes_per_sec=limit))
        filling: list[float] = []  # when each bucket started to fill
        admitted: list[float] = []
        create, acquire = TokenBucketRateLimiter.__init__, TokenBucketRateLimiter.acquire

        def created(limiter: TokenBucketRateLimiter, *args: Any, **kwargs: Any) -> None:
            create(limiter, *args, **kwargs)
            filling.append(time.monotonic())

        async def timed(limiter: TokenBucketRateLimiter, amount: int) -> float:
            waited = await acquire(limiter, amount)
            admitted.append(time.monotonic())
            return waited

        with mock.patch.object(TokenBucketRateLimiter, "__init__", created):
            with mock.patch.object(TokenBucketRateLimiter, "acquire", timed):
                called = time.monotonic()
                await engine.download(self.server.url, self.output)

        self.assertEqual(self.output.read_bytes(), self.payload)
        # Up to the last byte let through: the fsync, hash and saves that follow
        # take as long as the disk does, and are no part of the rate.
        last = max(admitted)
        # Never too fast, counted from the call, which is what a user sees.
        self.assertLessEqual(self.payload_size / (last - called), 1.03 * limit)
        # On pace from when the bucket started to fill. Building the client and
        # probing come first, and take a tenth of a second on some machines.
        seconds = last - filling[-1]
        self.assertAlmostEqual(
            self.payload_size / seconds, limit, delta=0.03 * limit, msg=f"{seconds:.3f}s"
        )


class TestRateLimitAfterIdling(DownloadEngineTestBase):
    payload_size = 3 * MB
    limit = 2 * MB

    def assert_not_faster_than_the_limit(self, result: DownloadResult) -> None:
        seconds = result.total_bytes_downloaded / self.limit
        self.assertGreaterEqual(result.elapsed_seconds, 0.97 * seconds)

    async def test_no_session_spends_what_an_idle_engine_saved_up(self) -> None:
        engine: DownloadEngine

        def stop_after_a_chunk(report: ProgressReport) -> None:
            if interrupt and report.chunks_complete >= 1:
                engine.request_shutdown()

        engine = DownloadEngine(
            _config(max_bandwidth_bytes_per_sec=self.limit, max_parallel_workers=1),
            progress_callback=stop_after_a_chunk,
        )
        interrupt = False
        await asyncio.sleep(1.2)  # longer than the bucket takes to fill
        self.assert_not_faster_than_the_limit(await engine.download(self.server.url, self.output))
        await asyncio.sleep(1.2)
        self.assert_not_faster_than_the_limit(await engine.download(self.server.url, self.output))

        interrupt = True
        with self.assertRaises(DownloadCancelledError):
            await engine.download(self.server.url, self.output)
        interrupt = False
        await asyncio.sleep(1.2)
        self.assert_not_faster_than_the_limit(await engine.resume(self.state_path))


class TestCtrlCThenResume(LockTestBase):
    # Windows cannot send SIGINT to one child process; there Ctrl+C reaches the
    # engine as a task cancellation, which test_download_engine covers.
    @unittest.skipUnless(POSIX, "needs SIGINT")
    def test_sigint_checkpoints_and_resume_completes_the_file(self) -> None:
        server = self.ranged()
        payload = server.payload
        digest = hashlib.sha256(payload).hexdigest()
        first = self.cli(
            "download", "--url", server.url, "--output", str(self.output),
            "--workers", "1", "--chunk-size", "1MB", "--expected-hash", digest,
        )
        # One worker: the second chunk is only requested once the first is in.
        self.assertTrue(server.gate.arrived.wait(20), "the download never reached the gate")

        first.send_signal(signal.SIGINT)
        code, out = self.finish(first)

        self.assertEqual(code, 130, out)
        self.assertIn("reliadl resume --state-file", out)
        state = StateManager().load(self.state, auto_recover=False)
        self.assertEqual(state.status, DownloadStatus.CANCELLED)
        self.assertEqual(state.chunks[0].status, ChunkStatus.COMPLETE)
        self.assertEqual(state.chunks[0].computed_hash, hashlib.sha256(payload[:MB]).hexdigest())
        self.assertFalse(self.output.exists())

        # Had resume fetched the first chunk again, the file could not be right.
        server.payload = bytes(MB) + payload[MB:]
        server.gate_from = None
        server.gate.set()
        code, out = self.finish(self.cli("resume", "--state-file", str(self.state)))

        self.assertEqual(code, 0, out)
        self.assertIn(f"SHA-256 (verified): {digest}", out)
        self.assertEqual(self.output.read_bytes(), payload)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["out.bin"])


class TestFallbackThroughTheCli(LockTestBase):
    def test_a_server_without_ranges_is_downloaded_in_one_stream(self) -> None:
        for framing, verified in (("length", True), ("chunked", False)):
            with self.subTest(framing):
                server = self.plain()
                server.pause_after = None
                server.framing = framing
                digest = hashlib.sha256(server.payload).hexdigest()
                extra = ["--expected-hash", digest] if verified else []

                code, out = self.finish(
                    self.cli("download", "--url", server.url, "--output", str(self.output), *extra)
                )

                self.assertEqual(code, 0, out)
                self.assertIn("[INFO] Single stream in", out)
                self.assertIn(f"SHA-256 ({'verified' if verified else 'computed'}): {digest}", out)
                self.assertEqual("Completeness not confirmed" in out, not verified)
                self.assertEqual(server.plain_gets, 1)
                self.assertEqual(self.output.read_bytes(), server.payload)
                self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["out.bin"])


if __name__ == "__main__":
    unittest.main()
