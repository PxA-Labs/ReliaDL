"""
The metrics a real download feeds, and how they are served to a scraper.

Payloads are read with a parser that accepts only well-formed Prometheus text
or OpenMetrics, so a malformed line fails here rather than in a scraper.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from structlog.testing import capture_logs

from reliadl.cli import main as cli_main
from reliadl.download_engine import DownloadEngine
from reliadl.exceptions import ClientError
from reliadl.telemetry import Counter, DownloadMetrics, Histogram, MetricsRegistry, MetricsServer
from tests.unit.test_download_engine import MB, DownloadEngineTestBase, _config, _RangeHandler

ROOT = Path(__file__).resolve().parents[2]
TEXT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
OPENMETRICS_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"
# What Prometheus 2.x sends.
PROMETHEUS_ACCEPT = (
    "application/openmetrics-text;version=1.0.0,application/openmetrics-text;version=0.0.1;q=0.75,"
    "text/plain;version=0.0.4;q=0.5,*/*;q=0.1"
)

_NAME = r"[a-zA-Z_:][a-zA-Z0-9_:]*"
_LABEL = r'[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\\\|\\"|\\n)*"'
_SAMPLE = re.compile(rf"({_NAME})(?:\{{({_LABEL}(?:,{_LABEL})*)\}})? (\S+)")
_META = re.compile(rf"# (HELP|TYPE) ({_NAME}) (.+)")


def parse(payload: str, openmetrics: bool) -> dict[str, float]:
    """The samples of a payload, by name and labels; fails on anything malformed."""
    assert payload.endswith("\n"), "the last line is not terminated"
    lines = payload[:-1].split("\n")
    if openmetrics:
        assert lines.pop() == "# EOF", "no # EOF at the end"
    samples: dict[str, float] = {}
    types: dict[str, str] = {}
    family = None
    buckets: dict[str, list[tuple[float, float]]] = {}
    for line in lines:
        meta = _META.fullmatch(line)
        if meta:
            keyword, name, rest = meta.groups()
            if name != family:
                assert name not in types, f"family {name} appears twice"
                family = name
            if keyword == "TYPE":
                assert rest in ("counter", "gauge", "histogram"), line
                assert name not in types, line
                types[name] = rest
                if openmetrics and rest == "counter":
                    assert not name.endswith("_total"), f"counter family {name} keeps its suffix"
            continue
        match = _SAMPLE.fullmatch(line)
        assert match, f"malformed line: {line!r}"
        name, labels, value = match.groups()
        assert family in types, f"sample before its TYPE: {line!r}"
        kind = types[family]
        if kind == "histogram":
            suffixes = ("_bucket", "_sum", "_count")
        elif kind == "counter" and openmetrics:
            suffixes = ("_total",)
        else:
            suffixes = ("",)
        assert name in [family + s for s in suffixes], f"{name} does not belong to {kind} {family}"
        key = f"{name}{{{labels}}}" if labels else name
        assert key not in samples, f"duplicate series {key}"
        samples[key] = float(value)
        if name == f"{family}_bucket" and kind == "histogram":
            le = dict(re.findall(r'([a-zA-Z_]\w*)="([^"]*)"', labels))["le"]
            buckets.setdefault(family, []).append((float(le), float(value)))
    for name, series in buckets.items():
        assert series == sorted(series), f"{name}: buckets are not cumulative and ascending"
        assert series[-1][0] == float("inf"), f"{name}: no +Inf bucket"
        assert series[-1][1] == samples[f"{name}_count"], f"{name}: +Inf differs from the count"
    return samples


def scrape(url: str, accept: str | None = None) -> tuple[str, str]:
    request = urllib.request.Request(url, headers={"Accept": accept} if accept else {})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.headers["Content-Type"], response.read().decode("utf-8")


def refused(url: str) -> bool:
    port = int(url.rsplit(":", 1)[1].split("/")[0])
    with socket.socket() as probe:
        probe.settimeout(5)
        return probe.connect_ex(("127.0.0.1", port)) != 0


class TestEngineFeedsMetrics(DownloadEngineTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.metrics = DownloadMetrics()

    def engine(self, **overrides: object) -> DownloadEngine:
        return DownloadEngine(_config(**overrides), metrics=self.metrics)

    def assert_counted(self, *, size: int, chunks: int, retries: int) -> None:
        self.assertEqual(self.metrics.bytes_downloaded.value(), size)
        self.assertEqual(self.metrics.chunk_duration.sample_count(), chunks)
        self.assertEqual(self.metrics.chunk_throughput.sample_count(), chunks)
        self.assertEqual(self.metrics.chunk_retries.value(), retries)
        self.assertEqual(self.metrics.active_workers.value(), 0)

    async def test_a_download_with_a_retry(self) -> None:
        self.server.fail_once[MB] = 503
        await self.engine().download(self.server.url, self.output)
        self.assert_counted(size=self.payload_size, chunks=6, retries=1)
        self.assertEqual(self.metrics.progress_ratio.value(), 1.0)

    async def test_workers_and_progress_while_transferring(self) -> None:
        self.server.gate_from = 2 * MB
        task = asyncio.create_task(self.engine(max_parallel_workers=2).download(self.server.url, self.output))
        deadline = time.monotonic() + 10
        while self.metrics.bytes_downloaded.value() < 2 * MB and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        self.assertEqual(self.metrics.active_workers.value(), 2)
        self.assertAlmostEqual(self.metrics.progress_ratio.value(), 2 * MB / self.payload_size)
        self.server.gate.set()
        await asyncio.wait_for(task, 10)
        self.assertEqual(self.metrics.active_workers.value(), 0)

    async def test_a_resume_counts_only_what_it_fetched(self) -> None:
        self.server.fail_once[2 * MB] = 403
        with self.assertRaises(ClientError):
            await self.engine(max_parallel_workers=1).download(self.server.url, self.output)
        self.assert_counted(size=2 * MB, chunks=2, retries=0)
        self.metrics = DownloadMetrics()

        await self.engine().resume(self.state_path)

        self.assert_counted(size=self.payload_size - 2 * MB, chunks=4, retries=0)
        self.assertEqual(self.metrics.progress_ratio.value(), 1.0)

    async def test_a_single_stream_with_a_retry(self) -> None:
        self.server.ranges = False
        real, failed = _RangeHandler.do_GET, []

        def once(handler: _RangeHandler) -> None:
            if failed or handler.headers.get("Range"):
                return real(handler)
            failed.append(True)
            handler._send(503, b"", False)

        with mock.patch.object(_RangeHandler, "do_GET", once):
            await self.engine().download(self.server.url, self.output)
        self.assert_counted(size=self.payload_size, chunks=1, retries=1)
        self.assertEqual(self.metrics.progress_ratio.value(), 1.0)

    async def test_metrics_that_raise_do_not_change_the_result(self) -> None:
        # The engine has no value for a label of the caller's, so every call raises.
        self.metrics = DownloadMetrics(label_names=["job"])
        with capture_logs() as logs:
            result = await self.engine().download(self.server.url, self.output)
        self.assertEqual(result.file_hash, self.digest)
        self.assertEqual([e["event"] for e in logs if e["log_level"] == "warning"], ["metrics.error"])

    async def test_a_scrape_during_a_download_in_both_formats(self) -> None:
        self.server.gate_from = 2 * MB
        with MetricsServer(self.metrics.registry, port=0) as server:
            task = asyncio.create_task(self.engine().download(self.server.url, self.output))
            deadline = time.monotonic() + 10
            while self.metrics.bytes_downloaded.value() < 2 * MB and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            for accept, content_type in (
                (None, TEXT_TYPE),
                ("*/*", TEXT_TYPE),
                ("text/plain;version=0.0.4", TEXT_TYPE),
                ("application/openmetrics-text;q=0.2,text/plain;q=0.9", TEXT_TYPE),
                ("application/openmetrics-text;q=0", TEXT_TYPE),
                (PROMETHEUS_ACCEPT, OPENMETRICS_TYPE),
                ("application/openmetrics-text; version=1.0.0", OPENMETRICS_TYPE),
            ):
                with self.subTest(accept=accept):
                    got, payload = await asyncio.to_thread(scrape, server.url, accept)
                    self.assertEqual(got, content_type)
                    samples = parse(payload, openmetrics=content_type == OPENMETRICS_TYPE)
                    self.assertEqual(samples["chunkguard_bytes_downloaded_total"], 2 * MB)
                    self.assertEqual(samples["chunkguard_chunk_retries_total"], 0)
                    self.assertEqual(samples["chunkguard_chunk_download_duration_seconds_count"], 2)
            self.server.gate.set()
            await asyncio.wait_for(task, 10)


class TestExposition(unittest.TestCase):
    def test_openmetrics_names_counters_and_escapes_help(self) -> None:
        registry = MetricsRegistry()
        registry.register(Counter("bare", 'a "quoted" help\nline', ["host"])).inc(host='a"b\\c')
        registry.register(Counter("named_total", "n")).inc(2)
        payload = registry.render(openmetrics=True)
        self.assertEqual(parse(payload, openmetrics=True), {'bare_total{host="a\\"b\\\\c"}': 1, "named_total": 2})
        self.assertIn('# HELP bare a \\"quoted\\" help\\nline\n', payload)

    def test_a_histogram_is_consistent_while_it_is_being_observed(self) -> None:
        registry = MetricsRegistry()
        histogram = registry.register(Histogram("h", buckets=[1.0, 2.0]))
        histogram.observe(1.0)
        done = threading.Event()

        def observe() -> None:
            while not done.is_set():
                histogram.observe(1.5)

        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())
        sys.setswitchinterval(1e-6)  # so that the threads really interleave
        thread = threading.Thread(target=observe, daemon=True)
        thread.start()
        try:
            for _ in range(2000):
                parse(registry.render(openmetrics=True), openmetrics=True)
        finally:
            done.set()
            thread.join(5)


class TestCliMetricsPort(DownloadEngineTestBase):
    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(list(argv))
        return code, out.getvalue()

    def download(self, *extra: str) -> tuple[int, str]:
        return self.run_cli("download", "--url", self.server.url, "-o", str(self.output), "--chunk-size", "1MB", *extra)

    def metrics_url(self, out: str) -> str:
        found = re.search(r"http://127\.0\.0\.1:(\d+)/metrics", out)
        self.assertIsNotNone(found, out)
        self.assertNotEqual(found.group(1), "0")
        return found.group(0)

    def test_port_zero_is_printed_and_closed_afterwards(self) -> None:
        code, out = self.download("--metrics-port", "0")
        self.assertEqual(code, 0, out)
        self.assertTrue(refused(self.metrics_url(out)))

    def test_closed_after_an_error_and_on_resume(self) -> None:
        self.server.fail_once[0] = 403
        code, out = self.download("--metrics-port", "0", "--workers", "1")
        self.assertEqual(code, 1, out)
        self.assertTrue(refused(self.metrics_url(out)))
        code, out = self.run_cli("resume", "--state-file", str(self.state_path), "--metrics-port", "0")
        self.assertEqual(code, 0, out)
        self.assertTrue(refused(self.metrics_url(out)))

    def test_closed_after_a_keyboard_interrupt(self) -> None:
        with mock.patch.object(DownloadEngine, "download", side_effect=KeyboardInterrupt):
            code, out = self.download("--metrics-port", "0")
        self.assertEqual(code, 130, out)
        self.assertTrue(refused(self.metrics_url(out)))

    def test_a_taken_port_is_reported_before_anything_is_fetched(self) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            with mock.patch.object(DownloadEngine, "download", side_effect=AssertionError("started")):
                code, out = self.download("--metrics-port", str(port))
        self.assertEqual(code, 1, out)
        self.assertIn(f"Could not bind the metrics server to 127.0.0.1:{port}", out)

    def test_an_impossible_port(self) -> None:
        code, out = self.download("--metrics-port", "70000")
        self.assertEqual(code, 1, out)
        self.assertIn("65535", out)

    def test_top_reads_the_running_download(self) -> None:
        self.server.gate_from = 2 * MB
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1")
        command = [sys.executable, "-m", "reliadl.main", "download", "--url", self.server.url]
        command += ["-o", str(self.output), "--chunk-size", "1MB", "--metrics-port", "0"]
        process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        killer = threading.Timer(30, process.kill)  # bounds every read below
        killer.start()
        try:
            seen = ""
            while "Scheduling" not in seen:  # printed once the engine is under way
                line = process.stdout.readline()
                self.assertTrue(line, seen)
                seen += line
            url = self.metrics_url(seen)
            port = url.rsplit(":", 1)[1].split("/")[0]
            code, out = self.run_cli("top", "--metrics-port", port, "--once")
            self.assertEqual(code, 0, out)
            self.assertIn("chunkguard_bytes_downloaded_total", out)
            if os.name == "posix":  # Windows has no signal to send a child that it would handle
                process.send_signal(signal.SIGINT)
                process.communicate(timeout=20)
                self.assertEqual(process.returncode, 130)
            else:
                self.server.gate.set()
                process.communicate(timeout=20)
            self.assertTrue(refused(url))
        finally:
            killer.cancel()
            process.kill()
            process.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
