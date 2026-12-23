"""
OpenTelemetry tracing of a download, from the optional ``otel`` extra.

The spans nest as ``download.session`` > ``download.worker`` >
``download.chunk`` > ``storage.write``. Each child is given its parent
explicitly rather than through the context, which keeps it right across worker
tasks and writes made in threads.

Tracing is on only when the caller passes a tracer or provider, or an OTLP
endpoint is configured in the environment. Otherwise nothing here imports
OpenTelemetry, and every span is one object that does nothing.

Nothing a tracer, span or exporter raises reaches the download. No URL is put on
a span, only a host name, because URLs carry credentials and signed queries.
Errors are recorded by type name alone for the same reason: their messages
quote the URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from typing import Any, AsyncIterator, Mapping, Optional
from urllib.parse import urlsplit

from reliadl._version import __version__
from reliadl.exceptions import DownloadCancelledError
from reliadl.logger import get_logger
from reliadl.settle import settle_in_thread

logger = get_logger("reliadl.telemetry.tracing")

# The longest the end of a download waits for its spans to reach the collector.
# What has not been sent by then may be lost.
FLUSH_TIMEOUT_SECONDS = 2.0

# The exporter reports every failed attempt; one in this long is let through.
_LOG_INTERVAL_SECONDS = 60.0

_ENDPOINT_VARIABLES = ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
_EXPORTER_LOGGER = "opentelemetry.exporter.otlp.proto.http.trace_exporter"
_CANCELLATIONS = (asyncio.CancelledError, DownloadCancelledError, KeyboardInterrupt)

_warned: set[str] = set()
_exporting = threading.local()  # .active while this thread is inside an exporter of ours


class _Throttle(logging.Filter):
    def __init__(self) -> None:
        super().__init__()
        self._next = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(_exporting, "active", False):
            return True  # the application's own exporter
        now = time.monotonic()
        if now < self._next:
            return False
        self._next = now + _LOG_INTERVAL_SECONDS
        return True


_throttle = _Throttle()


def host_of(url: str) -> str:
    """The host of ``url``, which is all of a URL that may appear in telemetry."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


class Span:
    """
    One span, or nothing at all when tracing is off. No method raises.

    Used as a context manager, it ends with the status of how its block ended.
    """

    def __init__(self, tracer: Any = None, span: Any = None) -> None:
        self._tracer = tracer
        self._span = span
        self._cancelled = False

    def child(self, name: str, attributes: Optional[Mapping[str, Any]] = None) -> Span:
        if self._span is None:
            return self
        try:
            from opentelemetry import trace

            return _start(self._tracer, name, attributes, trace.set_span_in_context(self._span))
        except Exception as err:
            _ignore(err)
            return NO_SPAN

    def set(self, attributes: Mapping[str, Any]) -> None:
        if self._span is None:
            return
        try:
            self._span.set_attributes(dict(attributes))
        except Exception as err:
            _ignore(err)

    def cancel(self) -> None:
        """Record cancellation for a block that ends without raising."""
        self._cancelled = True

    def __enter__(self) -> Span:
        return self

    def __exit__(self, kind: Any, error: Optional[BaseException], traceback: Any) -> None:
        if self._span is None:
            return
        try:
            from opentelemetry.trace import Status, StatusCode

            if self._cancelled or isinstance(error, _CANCELLATIONS):
                self.set({"reliadl.cancelled": True})
                self._span.set_status(Status(StatusCode.ERROR, "cancelled"))
            elif error is not None:
                name = type(error).__name__
                self.set({"error.type": name})
                self._span.set_status(Status(StatusCode.ERROR, name))
            else:
                self._span.set_status(Status(StatusCode.OK))
        except Exception as err:
            _ignore(err)
        try:
            self._span.end()
        except Exception as err:
            _ignore(err)


NO_SPAN = Span()


@contextlib.asynccontextmanager
async def session_span(
    attributes: Mapping[str, Any], *, tracer: Any = None, tracer_provider: Any = None
) -> AsyncIterator[Span]:
    """
    The ``download.session`` span, a child of the caller's current span if any.

    A provider made here from the environment is also shut down here, which
    sends what is left; one that was passed in is the caller's to flush.
    """
    own_provider = None
    span = NO_SPAN
    try:
        if tracer is None:
            if tracer_provider is None:
                tracer_provider = own_provider = _provider_from_environment()
            if tracer_provider is not None:
                tracer = tracer_provider.get_tracer("reliadl", __version__)
        if tracer is not None:
            span = _start(tracer, "download.session", attributes, None)
    except Exception as err:
        _ignore(err)
    try:
        with span:
            yield span
    finally:
        if own_provider is not None:
            await _shut_down(own_provider)


def _start(tracer: Any, name: str, attributes: Optional[Mapping[str, Any]], context: Any) -> Span:
    return Span(tracer, tracer.start_span(name, context=context, attributes=dict(attributes or {})))


def _ignore(err: Exception) -> None:
    # The type only: a message may quote a URL or a collector's credentials.
    logger.debug("tracing.error", kind=type(err).__name__)


def _warn_once(event: str, **fields: Any) -> None:
    if event not in _warned:
        _warned.add(event)
        logger.warning(event, **fields)


def _provider_from_environment() -> Any:
    """A provider exporting to the configured OTLP endpoint, or None."""
    if not any(os.environ.get(name) for name in _ENDPOINT_VARIABLES):
        return None
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
    except ImportError:
        _warn_once(
            "tracing.unavailable",
            reason="an OTLP endpoint is set but OpenTelemetry is not installed",
            install="pip install 'reliadl[otel]'",
        )
        return None

    class QuietExporter(SpanExporter):
        """The OTLP exporter, marked so that only what it logs for us is throttled."""

        def __init__(self) -> None:
            self._inner = OTLPSpanExporter()

        def export(self, spans: Any) -> Any:
            _exporting.active = True
            try:
                return self._inner.export(spans)
            except Exception as err:
                _ignore(err)
                return SpanExportResult.FAILURE
            finally:
                _exporting.active = False

        def shutdown(self) -> None:
            self._inner.shutdown()

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            return True

    try:
        resource = Resource.create()
        if str(resource.attributes.get("service.name", "")).startswith("unknown_service"):
            resource = resource.merge(Resource({"service.name": "reliadl"}))
        # No atexit hook: it would wait for a dead collector without our limit.
        provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        logging.getLogger(_EXPORTER_LOGGER).addFilter(_throttle)  # adding it again does nothing
        provider.add_span_processor(BatchSpanProcessor(QuietExporter()))
    except Exception as err:
        _warn_once("tracing.setup_failed", kind=type(err).__name__)
        return None
    return provider


async def _shut_down(provider: Any) -> None:
    """Send the remaining spans, waiting no longer than FLUSH_TIMEOUT_SECONDS."""

    def run() -> None:
        try:
            provider.shutdown()
        except Exception as err:
            _ignore(err)

    try:
        # A thread of its own: the SDK's shutdown can block for half a minute.
        thread = threading.Thread(target=run, name="reliadl-trace-flush", daemon=True)
        thread.start()
        await settle_in_thread(thread.join, FLUSH_TIMEOUT_SECONDS)
        if thread.is_alive():
            logger.warning("tracing.flush_timeout", seconds=FLUSH_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        # The download has its outcome already; cancelling now would only
        # replace a finished result, or the error that ended it.
        pass
    except Exception as err:
        _ignore(err)
