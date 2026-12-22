"""
Acceptance of the engine epic (#39): the criteria that only the whole program can show.

A real engine against a local server for the rate limit, and real CLI processes
for Ctrl+C, resume and the single-stream fallback.
"""

from __future__ import annotations

import hashlib
import signal
import unittest

from reliadl.download_engine import DownloadEngine
from reliadl.models import ChunkStatus, DownloadStatus
from reliadl.state_manager import StateManager
from tests.unit.test_download_engine import DownloadEngineTestBase, _config
from tests.unit.test_session_lock import POSIX, LockTestBase

MB = 1024 * 1024


class TestRateLimit(DownloadEngineTestBase):
    payload_size = 5 * MB

    async def test_sustained_rate_is_within_three_percent_of_the_limit(self) -> None:
        limit = MB
        engine = DownloadEngine(_config(max_bandwidth_bytes_per_sec=limit))

        result = await engine.download(self.server.url, self.output)

        self.assertEqual(self.output.read_bytes(), self.payload)
        # The bucket starts with one second of allowance, which is spent at once;
        # the limit is on what follows, here four seconds of transfer.
        rate = (self.payload_size - limit) / result.elapsed_seconds
        self.assertAlmostEqual(rate, limit, delta=0.03 * limit, msg=f"{result.elapsed_seconds:.3f}s")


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
