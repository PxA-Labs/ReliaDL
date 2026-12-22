"""
End-to-end tests that no scheduling setting is a silent no-op.

Every case runs the real engine against local range servers: the observable
effect of a flag is what the servers were asked for, and what the user is told.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from reliadl.cli import main as cli_main
from reliadl.download_engine import PART_SUFFIX, DownloadEngine
from reliadl.models import (
    ChunkState,
    ChunkStatus,
    DownloadConfig,
    DownloadState,
    DownloadStatus,
)
from reliadl.state_manager import StateManager
from tests.unit.test_download_engine import _RangeServer

MB = 1024 * 1024


class _Base(unittest.TestCase):
    payload_size = 16 * MB

    def setUp(self) -> None:
        self.payload = os.urandom(self.payload_size)
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.output = self.tmp / "out.bin"
        self.origin = self._serve()
        self.mirror = self._serve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _serve(self) -> _RangeServer:
        server = _RangeServer(self.payload)
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    @property
    def state_path(self) -> Path:
        return StateManager().get_state_path(self.output)

    def cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                code = cli_main(list(argv))
            except SystemExit as exit_:  # argparse usage errors
                code = int(exit_.code or 0)
        return code, out.getvalue()

    def download(self, *extra: str) -> tuple[int, str]:
        return self.cli("download", "--url", self.origin.url, "-o", str(self.output), *extra)

    def manifest(self) -> Path:
        source = self.tmp / "source.bin"
        source.write_bytes(self.payload)
        target = self.tmp / "source.cgmanifest"
        code, out = self.cli(
            "manifest", "generate", "--file", str(source), "--chunk-size", "1MB", "-o", str(target)
        )
        self.assertEqual(code, 0, out)
        return target

    def config_file(self, body: str) -> Path:
        path = self.tmp / "cfg.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    def engine_run(self, **settings) -> DownloadEngine:
        engine = DownloadEngine(DownloadConfig(**settings))
        asyncio.run(engine.download(self.origin.url, self.output))
        return engine


class TestFlagsHaveAnEffect(_Base):
    def test_adaptive_chunks_changes_the_partition(self) -> None:
        code, out = self.download("--adaptive-chunks", "--chunk-size", "8MB", "--sha256", self.digest)
        self.assertEqual(code, 0, out)
        self.assertIn("Scheduling: chunks=adaptive, mirrors=origin only", out)
        # Fixed 8MB chunks would be exactly two requests.
        self.assertNotIn("[INFO] 2 chunks", out)

    def test_mirror_receives_requests_and_is_reported(self) -> None:
        code, out = self.download("--mirror", self.mirror.url, "--chunk-size", "1MB", "--sha256", self.digest)
        self.assertEqual(code, 0, out)
        self.assertIn("mirrors=routed across 2 endpoints", out)
        self.assertGreater(self.mirror.ranged_bytes_served, 0)

    def test_adaptive_mirrors_with_configured_mirrors_is_accepted(self) -> None:
        cfg = self.config_file(f"download:\n  mirrors: ['{self.mirror.url}']\n")
        code, out = self.download("--adaptive-mirrors", "--chunk-size", "1MB", "--config", str(cfg))
        self.assertEqual(code, 0, out)
        self.assertGreater(self.mirror.ranged_bytes_served, 0)


class TestExplicitNoOpsAreRejected(_Base):
    def assert_rejected(self, argv: tuple[str, ...], *fragments: str) -> None:
        code, out = self.download(*argv)
        self.assertNotEqual(code, 0, out)
        for fragment in fragments:
            self.assertIn(fragment, out)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.origin.ranged_bytes_served, 0)

    def test_adaptive_mirrors_without_a_mirror(self) -> None:
        self.assert_rejected(("--adaptive-mirrors",), "[ERROR]", "--mirror")

    def test_mirror_that_is_only_the_origin(self) -> None:
        self.assert_rejected(("--mirror", self.origin.url), "[ERROR]", "--mirror")

    def test_adaptive_chunks_with_manifest(self) -> None:
        self.assert_rejected(
            ("--adaptive-chunks", "--manifest", str(self.manifest())), "[ERROR]", "--adaptive-chunks"
        )

    def test_chunk_size_with_manifest(self) -> None:
        self.assert_rejected(
            ("--chunk-size", "2MB", "--manifest", str(self.manifest())), "[ERROR]", "--chunk-size"
        )

    def test_removed_flags_name_their_replacement(self) -> None:
        self.assert_rejected(("--adachunk",), "--adaptive-chunks")
        self.assert_rejected(("--whittle",), "--adaptive-mirrors")

    def test_removed_flags_are_hidden_from_help(self) -> None:
        _, out = self.cli("download", "--help")
        self.assertNotIn("adachunk", out)
        self.assertNotIn("whittle", out)


class TestConfiguredNoOpsAreWarned(_Base):
    """A setting from a file or the API may be a shared default: warn, do not fail."""

    def test_routing_without_a_mirror(self) -> None:
        cfg = self.config_file("download:\n  adaptive_mirror_routing: true\n")
        code, out = self.download("--config", str(cfg))
        self.assertEqual(code, 0, out)
        self.assertIn("[WARN] Adaptive mirror routing has no effect", out)
        self.assertIn("mirrors=origin only", out)

    def test_chunk_sizing_with_a_manifest(self) -> None:
        cfg = self.config_file("download:\n  adaptive_chunk_sizing: true\n")
        code, out = self.download("--config", str(cfg), "--manifest", str(self.manifest()))
        self.assertEqual(code, 0, out)
        self.assertIn("[WARN] Adaptive chunk sizing has no effect", out)
        self.assertIn("chunks=manifest", out)
        self.assertIn("sub-block repair=on", out)

    def test_api_mirrors_without_routing(self) -> None:
        engine = self.engine_run(chunk_size_bytes=MB, mirrors=[self.mirror.url])
        policy = engine.scheduling_policy
        self.assertFalse(policy.adaptive_mirrors)
        self.assertIn("ignored", " ".join(policy.warnings))
        self.assertEqual(self.mirror.ranged_bytes_served, 0)

    def test_policy_is_logged_at_start(self) -> None:
        # Not structlog's capture_logs: once another test has configured logging,
        # loggers are cached and it no longer sees their events.
        with mock.patch("reliadl.download_engine.logger") as log:
            self.engine_run(chunk_size_bytes=MB, adaptive_mirror_routing=True)
        events = [entry.args[0] for entry in log.method_calls]
        self.assertLess(events.index("download.policy"), events.index("download.complete"))
        self.assertIn("scheduling.no_effect", events)

    def test_default_session_has_no_warnings(self) -> None:
        engine = self.engine_run(chunk_size_bytes=MB)
        self.assertEqual(engine.scheduling_policy.warnings, ())


class TestResume(_Base):
    def interrupt(self, *extra: str) -> dict:
        """Fail a session on one chunk and return the state file it left."""
        for server in (self.origin, self.mirror):
            server.fail_once = {MB: 404}
        code, out = self.download("--chunk-size", "1MB", "--workers", "2", *extra)
        self.assertEqual(code, 1, out)
        for server in (self.origin, self.mirror):
            server.fail_once = {}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def resume(self, *extra: str) -> str:
        code, out = self.cli("resume", "--state-file", str(self.state_path), *extra)
        self.assertEqual(code, 0, out)
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(), self.digest)
        return out

    def write_session(self, spans: list[tuple[int, int]], **extra: object) -> None:
        """A state file whose listed spans are complete and on disk, nothing else."""
        part = self.output.with_name(self.output.name + PART_SUFFIX)
        data = bytearray(len(self.payload))
        chunks = []
        for index, (start, end) in enumerate(spans):
            data[start:end] = self.payload[start:end]
            chunks.append(
                ChunkState(
                    index=index,
                    start_byte=start,
                    end_byte=end - 1,
                    status=ChunkStatus.COMPLETE,
                    computed_hash=hashlib.sha256(self.payload[start:end]).hexdigest(),
                )
            )
        part.write_bytes(data)
        state = DownloadState(
            download_id="d",
            url=self.origin.url,
            target_path=str(self.output),
            output_path=str(part),
            file_size=len(self.payload),
            chunk_size=MB,
            status=DownloadStatus.CANCELLED,
            chunks=chunks,
        )
        document = state.to_dict()
        document.update(extra)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(document), encoding="utf-8")

    def test_adaptive_session_is_completed_and_stays_adaptive(self) -> None:
        state = self.interrupt("--adaptive-chunks")
        self.assertLess(max(c["end_byte"] for c in state["chunks"]), self.payload_size - 1)
        self.assertIn("chunks=adaptive", self.resume())

    def test_unplanned_tail_is_fetched_without_a_recorded_policy(self) -> None:
        """State files written before the policy was recorded."""
        self.write_session([(0, MB)])
        self.assertIn("chunks=fixed", self.resume())

    def test_adaptive_resume_continues_at_the_exact_recorded_boundary(self) -> None:
        # 1.5MB is not a multiple of the chunk size, so replaying the planner
        # would overshoot it and leave a hole.
        self.write_session(
            [(0, 3 * MB // 2)], scheduling={"adaptive_chunk_sizing": True}
        )
        self.resume("--chunk-size", "1MB")

    def test_holes_between_recorded_chunks_are_fetched(self) -> None:
        self.write_session([(0, MB), (2 * MB, self.payload_size)])
        self.resume()

    def test_mirrors_are_restored(self) -> None:
        self.interrupt("--mirror", self.mirror.url)
        before = self.mirror.ranged_bytes_served
        self.assertIn("mirrors=routed across 2 endpoints", self.resume())
        self.assertGreater(self.mirror.ranged_bytes_served, before)

    def test_manifest_sub_block_repair_is_restored(self) -> None:
        self.interrupt_manifest()
        self.assertIn("sub-block repair=on", self.resume())

    def test_missing_manifest_is_announced(self) -> None:
        manifest = self.interrupt_manifest()
        manifest.unlink()
        out = self.resume()
        self.assertIn("[WARN]", out)
        self.assertIn("sub-block repair=off", out)

    def interrupt_manifest(self) -> Path:
        manifest = self.manifest()
        self.origin.fail_once = {MB: 404}
        code, out = self.download("--manifest", str(manifest), "--workers", "2")
        self.assertEqual(code, 1, out)
        self.origin.fail_once = {}
        return manifest

    def test_chunk_size_that_cannot_apply_is_warned(self) -> None:
        self.interrupt()
        self.assertIn("[WARN] --chunk-size has no effect", self.resume("--chunk-size", "2MB"))

    def test_default_session_state_keeps_its_old_shape(self) -> None:
        self.assertNotIn("scheduling", self.interrupt())


if __name__ == "__main__":
    unittest.main()
