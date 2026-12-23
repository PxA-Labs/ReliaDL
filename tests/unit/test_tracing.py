"""
Tracing of real downloads against a local server, read back from the SDK's
in-memory exporter, and from a local stand-in for an OTLP collector.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from reliadl.download_engine import DownloadEngine
from reliadl.exceptions import ClientError, DownloadCancelledError
from reliadl.manifest import compute_merkle_root
from reliadl.telemetry import tracing
from tests.unit.test_download_engine import MB, DownloadEngineTestBase, _config

HAS_SDK = importlib.util.find_spec("opentelemetry") is not None and (
    importlib.util.find_spec("opentelemetry.sdk") is not None
    and importlib.util.find_spec("opentelemetry.exporter") is not None
)
if HAS_SDK:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode

ROOT = Path(__file__).resolve().parents[2]
SECRET = "s3cr3t-token"


def clean_environment(**extra: str) -> dict[str, str]:
    """The environment of this process with no OpenTelemetry settings but ``extra``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")}
    env["PYTHONPATH"] = str(ROOT)
    env.update(extra)
    return env


def write_manifest(path: Path, payload: bytes) -> Path:
    """A manifest with a digest for every 1 MiB chunk of ``payload``."""
    chunks = []
    for index, start in enumerate(range(0, len(payload), MB)):
        data = payload[start : start + MB]
        chunks.append(
            {
                "index": index,
                "start_byte": start,
                "end_byte": start + len(data) - 1,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    document = {
        "manifest_version": "1.0.0",
        "artifact_metadata": {
            "filename": "file.bin",
            "file_size_bytes": len(payload),
            "file_hash_sha256": hashlib.sha256(payload).hexdigest(),
        },
        "chunking_topology": {
            "default_chunk_size_bytes": MB,
            "total_chunks": len(chunks),
            "hash_algorithm": "sha256",
            "merkle_tree_root": compute_merkle_root([c["sha256"] for c in chunks]),
        },
        "chunks": chunks,
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@unittest.skipUnless(HAS_SDK, "the otel extra is not installed")
class TracedTestBase(DownloadEngineTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider(shutdown_on_exit=False)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.addCleanup(self.provider.shutdown)

    def engine(self, **overrides: object) -> DownloadEngine:
        return DownloadEngine(_config(**overrides), tracer_provider=self.provider)

    def spans(self, name: str) -> list[Any]:
        return sorted(
            (s for s in self.exporter.get_finished_spans() if s.name == name), key=lambda s: s.start_time
        )

    def one(self, name: str) -> Any:
        found = self.spans(name)
        self.assertEqual(len(found), 1, f"{name}: {found}")
        return found[0]

    def parent(self, span: Any) -> Any:
        by_id = {s.context.span_id: s for s in self.exporter.get_finished_spans()}
        return by_id[span.parent.span_id]

    def assert_tree(self) -> None:
        """Every span hangs off the right kind of parent, within the same trace."""
        session = self.one("download.session")
        expected = {
            "download.worker": "download.session",
            "download.chunk": "download.worker",
            "storage.write": "download.chunk",
        }
        for span in self.exporter.get_finished_spans():
            self.assertEqual(span.context.trace_id, session.context.trace_id)
            if span.name in expected:
                self.assertEqual(self.parent(span).name, expected[span.name])

    def assert_writes_belong_to_their_chunks(self) -> None:
        for write in self.spans("storage.write"):
            first, last = map(int, self.parent(write).attributes["reliadl.chunk.byte_range"].split("-"))
            offset = write.attributes["reliadl.write.offset"]
            self.assertTrue(first <= offset and offset + write.attributes["reliadl.write.bytes"] - 1 <= last)

    def assert_no_secret(self) -> None:
        for span in self.exporter.get_finished_spans():
            text = json.dumps(
                [
                    span.name,
                    dict(span.attributes),
                    span.status.description,
                    [(e.name, dict(e.attributes or {})) for e in span.events],
                    dict(span.resource.attributes),
                ],
                default=str,
            )
            self.assertNotIn(SECRET, text)
            self.assertNotIn("file.bin", text)


class TestParallelSpans(TracedTestBase):
    async def test_the_hierarchy_holds_with_several_workers_writing_in_threads(self) -> None:
        self.server.expect_concurrent = 4
        await self.engine(write_buffer_bytes=65536).download(self.server.url, self.output)

        self.assert_tree()
        self.assertEqual(len(self.spans("download.worker")), 4)
        chunks = self.spans("download.chunk")
        self.assertEqual(sorted(c.attributes["reliadl.chunk.index"] for c in chunks), list(range(6)))
        for chunk in chunks:
            index = chunk.attributes["reliadl.chunk.index"]
            end = min((index + 1) * MB, self.payload_size) - 1
            self.assertEqual(chunk.attributes["reliadl.chunk.byte_range"], f"{index * MB}-{end}")
            self.assertEqual(chunk.attributes["http.response.status_code"], 206)
            self.assertEqual(chunk.attributes["reliadl.chunk.hash_verification"], "not_checked")
            self.assertEqual(chunk.attributes["server.address"], "127.0.0.1")
            self.assertEqual(chunk.status.status_code, StatusCode.OK)
        writes = self.spans("storage.write")
        self.assertGreater(len(writes), 6)
        self.assertEqual(sum(w.attributes["reliadl.write.bytes"] for w in writes), self.payload_size)
        self.assert_writes_belong_to_their_chunks()
        session = self.one("download.session")
        self.assertEqual(session.status.status_code, StatusCode.OK)
        self.assertEqual(session.attributes["reliadl.file.size"], self.payload_size)
        self.assertEqual(session.attributes["reliadl.file.hash_verification"], "not_checked")

    async def test_the_session_is_a_child_of_the_callers_span(self) -> None:
        with self.provider.get_tracer("app").start_as_current_span("app") as outer:
            await self.engine().download(self.server.url, self.output, expected_hash=self.digest)
        session = self.one("download.session")
        self.assertEqual(session.parent.span_id, outer.get_span_context().span_id)
        self.assertEqual(session.attributes["reliadl.file.hash_verification"], "passed")

    async def test_a_tracer_may_be_passed_instead_of_a_provider(self) -> None:
        engine = DownloadEngine(_config(), tracer=self.provider.get_tracer("mine"))
        await engine.download(self.server.url, self.output)
        self.assertEqual(self.one("download.session").instrumentation_scope.name, "mine")

    async def test_a_retry_is_a_second_chunk_span(self) -> None:
        self.server.fail_once[MB] = 503
        await self.engine().download(self.server.url, self.output)

        first, second = [s for s in self.spans("download.chunk") if s.attributes["reliadl.chunk.index"] == 1]
        self.assertEqual(first.status.status_code, StatusCode.ERROR)
        self.assertEqual(first.attributes["http.response.status_code"], 503)
        self.assertEqual(first.attributes["error.type"], "ServerError")
        self.assertEqual(first.attributes["reliadl.chunk.attempt"], 1)
        self.assertEqual(second.status.status_code, StatusCode.OK)
        self.assertEqual(second.attributes["reliadl.chunk.attempt"], 2)
        self.assertEqual(self.one("download.session").status.status_code, StatusCode.OK)

    async def test_a_change_of_mirror_shows_on_the_chunk_spans(self) -> None:
        # Same server under a second name; every chunk from the first is refused once.
        mirror = self.server.url.replace("127.0.0.1", "localhost")
        self.server.fail_once[0] = 503
        engine = self.engine(adaptive_mirror_routing=True, mirrors=[mirror], max_parallel_workers=1)
        await engine.download(self.server.url, self.output)

        attempts = [s for s in self.spans("download.chunk") if s.attributes["reliadl.chunk.index"] == 0]
        self.assertEqual(
            {s.attributes["server.address"] for s in attempts}, {"127.0.0.1", "localhost"}
        )

    async def test_manifest_digests_and_a_corrupt_chunk(self) -> None:
        manifest = write_manifest(self.tmp / "manifest.json", self.payload)
        self.server.payload = self.payload[:MB] + bytes(MB) + self.payload[2 * MB :]
        with self.assertRaises(Exception):
            await self.engine(manifest_path=str(manifest), max_parallel_workers=1).download(
                self.server.url, self.output
            )

        by_index: dict[int, list[Any]] = {}
        for span in self.spans("download.chunk"):
            by_index.setdefault(span.attributes["reliadl.chunk.index"], []).append(span)
        self.assertEqual(by_index[0][0].attributes["reliadl.chunk.hash_verification"], "passed")
        self.assertEqual(len(by_index[1]), 3)
        for attempt in by_index[1]:
            self.assertEqual(attempt.attributes["reliadl.chunk.hash_verification"], "failed")
            self.assertEqual(attempt.status.status_code, StatusCode.ERROR)
        self.assertEqual(self.one("download.session").status.status_code, StatusCode.ERROR)
        self.assert_tree()

    async def test_a_failure_marks_the_spans_without_the_urls_secrets(self) -> None:
        url = self.server.url.replace("http://", f"http://user:{SECRET}@") + f"?sig={SECRET}#{SECRET}"
        self.server.fail_once[0] = 403
        with self.assertRaises(ClientError):
            await self.engine(max_parallel_workers=1).download(url, self.output)

        self.assert_tree()
        for name in ("download.chunk", "download.worker", "download.session"):
            span = self.spans(name)[0]
            self.assertEqual(span.status.status_code, StatusCode.ERROR, name)
            self.assertEqual(span.status.description, "ClientError", name)
        self.assert_no_secret()

    async def test_cancellation_ends_every_span_as_cancelled(self) -> None:
        self.server.gate_from = MB
        engine = self.engine()
        task = asyncio.create_task(engine.download(self.server.url, self.output))
        deadline = time.monotonic() + 10
        while not self.spans("download.chunk") and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        engine.request_shutdown()
        with self.assertRaises(DownloadCancelledError):
            await asyncio.wait_for(task, 10)

        self.assert_tree()
        session = self.one("download.session")
        cancelled = [s for s in self.spans("download.chunk") if s.status.status_code == StatusCode.ERROR]
        self.assertTrue(cancelled)
        for span in [session, *self.spans("download.worker"), *cancelled]:
            self.assertEqual(span.status.description, "cancelled", span.name)
            self.assertTrue(span.attributes["reliadl.cancelled"])

    async def test_a_resumed_session_is_traced(self) -> None:
        self.server.fail_once[2 * MB] = 403
        with self.assertRaises(ClientError):
            await self.engine(max_parallel_workers=1).download(self.server.url, self.output)
        self.exporter.clear()

        await self.engine().resume(self.state_path)

        self.assert_tree()
        session = self.one("download.session")
        self.assertTrue(session.attributes["reliadl.download.resumed"])
        self.assertEqual(session.attributes["server.address"], "127.0.0.1")
        self.assertEqual(session.status.status_code, StatusCode.OK)


class TestSingleStreamSpans(TracedTestBase):
    async def test_a_single_stream_has_one_chunk_covering_the_file(self) -> None:
        self.server.ranges = False
        await self.engine().download(self.server.url, self.output, expected_hash=self.digest)

        self.assert_tree()
        session = self.one("download.session")
        self.assertEqual(session.attributes["reliadl.download.mode"], "single-stream")
        self.assertEqual(session.attributes["reliadl.file.hash_verification"], "passed")
        chunk = self.one("download.chunk")
        self.assertEqual(chunk.attributes["reliadl.chunk.byte_range"], f"0-{self.payload_size - 1}")
        self.assertEqual(chunk.attributes["http.response.status_code"], 200)
        writes = self.spans("storage.write")
        self.assertEqual(sum(w.attributes["reliadl.write.bytes"] for w in writes), self.payload_size)
        self.assert_writes_belong_to_their_chunks()

    async def test_a_failed_single_stream(self) -> None:
        self.server.ranges = False
        with self.assertRaises(Exception):
            await self.engine().download(self.server.url, self.output, expected_hash="00" * 32)
        session = self.one("download.session")
        self.assertEqual(session.status.status_code, StatusCode.ERROR)
        self.assertEqual(session.attributes["reliadl.file.hash_verification"], "failed")


class _Broken:
    """A tracer, or span, of which every method raises."""

    def __getattr__(self, name: str) -> Any:
        def fail(*args: object, **kwargs: object) -> Any:
            raise RuntimeError("telemetry is broken")

        return fail


@unittest.skipUnless(HAS_SDK, "the otel extra is not installed")
class TestTelemetryNeverChangesTheResult(DownloadEngineTestBase):
    async def test_a_tracer_that_raises(self) -> None:
        result = await DownloadEngine(_config(), tracer=_Broken()).download(self.server.url, self.output)
        self.assertEqual(result.file_hash, self.digest)

    async def test_spans_that_raise(self) -> None:
        tracer = mock.Mock()
        tracer.start_span.return_value = _Broken()
        result = await DownloadEngine(_config(), tracer=tracer).download(self.server.url, self.output)
        self.assertEqual(result.file_hash, self.digest)

    async def test_a_span_processor_that_raises(self) -> None:
        processor = mock.Mock()
        processor.on_start.side_effect = processor.on_end.side_effect = RuntimeError("boom")
        processor._on_ending.side_effect = RuntimeError("boom")
        provider = TracerProvider(shutdown_on_exit=False)
        provider.add_span_processor(processor)
        result = await DownloadEngine(_config(), tracer_provider=provider).download(
            self.server.url, self.output
        )
        self.assertEqual(result.file_hash, self.digest)


class _Collector(BaseHTTPRequestHandler):
    received: list[tuple[str, bytes]]

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.received.append((self.path, body))  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.seen: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.seen.append(f"{record.name}: {record.getMessage()}")


@unittest.skipUnless(HAS_SDK, "the otel extra is not installed")
class TestEndpointFromTheEnvironment(DownloadEngineTestBase):
    def setUp(self) -> None:
        super().setUp()
        clean = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")}
        patch = mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        tracing._throttle._next = 0.0  # as in a new process

    def otel_records(self) -> _Records:
        handler = _Records()
        logger = logging.getLogger("opentelemetry")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        return handler

    async def test_spans_reach_the_collector_without_a_global_provider(self) -> None:
        collector = ThreadingHTTPServer(("127.0.0.1", 0), _Collector)
        collector.received = []  # type: ignore[attr-defined]
        thread = threading.Thread(target=collector.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(collector.server_close)
        self.addCleanup(collector.shutdown)
        before = trace.get_tracer_provider()
        for variable, suffix in (("OTEL_EXPORTER_OTLP_ENDPOINT", ""), ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "/v1/traces")):
            collector.received.clear()  # type: ignore[attr-defined]
            with mock.patch.dict(os.environ, {variable: f"http://127.0.0.1:{collector.server_address[1]}{suffix}"}):
                await DownloadEngine(_config()).download(self.server.url, self.output)
            paths = {path for path, _ in collector.received}  # type: ignore[attr-defined]
            self.assertEqual(paths, {"/v1/traces"}, variable)
            sent = b"".join(body for _, body in collector.received)  # type: ignore[attr-defined]
            for name in (b"download.session", b"download.worker", b"download.chunk", b"storage.write", b"reliadl"):
                self.assertIn(name, sent)
        self.assertIs(trace.get_tracer_provider(), before)

    async def assert_bounded_and_quiet(self, port: int, **settings: str) -> _Records:
        records = self.otel_records()
        settings["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://127.0.0.1:{port}"
        with mock.patch.dict(os.environ, settings):
            for _ in range(2):
                started = time.monotonic()
                result = await DownloadEngine(_config()).download(self.server.url, self.output)
                self.assertLess(time.monotonic() - started, tracing.FLUSH_TIMEOUT_SECONDS + 3)
                self.assertEqual(result.file_hash, self.digest)
            await asyncio.sleep(1.5)
        self.assertLessEqual(len(records.seen), 1, records.seen)
        return records

    async def test_a_collector_that_never_answers(self) -> None:
        with socket.socket() as silent:  # connections are accepted by the kernel, then nothing happens
            silent.bind(("127.0.0.1", 0))
            silent.listen(16)
            await self.assert_bounded_and_quiet(silent.getsockname()[1])

    async def test_a_collector_that_refuses(self) -> None:
        with socket.socket() as closed:  # bound but not listening
            closed.bind(("127.0.0.1", 0))
            # A short export timeout, so that both batches have failed by the time of the count.
            records = await self.assert_bounded_and_quiet(closed.getsockname()[1], OTEL_EXPORTER_OTLP_TIMEOUT="1")
        self.assertEqual(len(records.seen), 1, "the first failure should still be reported")


SCRIPT = """
import asyncio, json, logging, sys, threading
if sys.argv[3] == "without-extra":
    sys.modules["opentelemetry"] = None  # any import of it now raises ImportError
seen = []
class Seen(logging.Handler):
    def emit(self, record):
        seen.append(record.getMessage())
logging.getLogger().addHandler(Seen(logging.WARNING))
from structlog.testing import capture_logs
from reliadl.download_engine import DownloadEngine
from reliadl.models import DownloadConfig
before = {t.name for t in threading.enumerate()}
async def main():
    for _ in range(2):
        await DownloadEngine(DownloadConfig(chunk_size_bytes=1048576, http2=False)).download(sys.argv[1], sys.argv[2])
with capture_logs() as logs:
    asyncio.run(main())
print(json.dumps({
    "imported": sorted(m for m in sys.modules if m.startswith("opentelemetry") and sys.modules[m] is not None),
    "threads": sorted(t.name for t in threading.enumerate() if t.name not in before and not t.name.startswith("asyncio")),
    "warnings": [e["event"] for e in logs if e["log_level"] in ("warning", "error")] + seen,
}))
"""


class TestWithoutTracing(DownloadEngineTestBase):
    """In a process of its own, because importing is what is being looked at."""

    async def run_script(self, mode: str, **env: str) -> dict[str, Any]:
        run = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", SCRIPT, self.server.url, str(self.output), mode],
            env=clean_environment(**env),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.output.read_bytes(), self.payload)
        return json.loads(run.stdout.splitlines()[-1])

    async def test_no_endpoint_means_no_import_thread_or_warning(self) -> None:
        for mode in ("installed", "without-extra"):
            with self.subTest(mode):
                report = await self.run_script(mode)
                self.assertEqual(report, {"imported": [], "threads": [], "warnings": []})

    async def test_an_endpoint_without_the_extra_warns_once(self) -> None:
        report = await self.run_script("without-extra", OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:4318")
        self.assertEqual(report["warnings"], ["tracing.unavailable"])


if __name__ == "__main__":
    unittest.main()
