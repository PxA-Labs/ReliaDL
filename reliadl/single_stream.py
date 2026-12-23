"""
Single-stream transfer for origins that cannot serve byte ranges.

One plain GET is streamed into ``<output>.part`` and hashed as it arrives. Without
ranges there is nothing to continue from, so every retry starts again at byte zero
and a failed transfer leaves nothing behind.

The file counts as complete only if its length matches what the server (or a
manifest) declared. When neither did, the end of the stream is all there is, and
``SingleStreamFetch.total`` stays ``None`` so that callers can say so.
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import time
from pathlib import Path
from typing import IO, Any, Awaitable, Callable, Collection, Optional

import httpx

from reliadl.exceptions import (
    DiskFullError,
    HTTPError,
    NetworkError,
    PreconditionFailedError,
    ReliaDLError,
    StorageError,
    StoragePermissionError,
)
from reliadl.hash_verifier import StreamingHashVerifier
from reliadl.http_errors import encoding_refusal, http_error, parse_int, transport_error
from reliadl.logger import get_logger
from reliadl.models import DownloadConfig
from reliadl.settle import settle_in_thread
from reliadl.telemetry.tracing import NO_SPAN, Span, host_of

logger = get_logger("reliadl.single_stream")


class SingleStreamFetch:
    """One file fetched with one GET at a time; :meth:`run` retries from zero."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: str,
        part_path: Path,
        *,
        config: DownloadConfig,
        algorithms: Collection[str],
        probed_size: Optional[int],
        required_size: Optional[int],
        throttle: Callable[[int], Awaitable[None]],
        backoff: Callable[[int, ReliaDLError], float],
        on_open: Callable[[Optional[int]], None],
        on_progress: Callable[[int], None],
    ) -> None:
        self._client = client
        self._url = url
        self._part_path = part_path
        self._config = config
        self._algorithms = algorithms
        self._probed_size = probed_size
        self._required_size = required_size
        self._throttle = throttle
        self._backoff = backoff
        self._on_open = on_open
        self._on_progress = on_progress
        self._owns_part = False
        self.span: Span = NO_SPAN  # the worker span, set by whoever traces the run
        self.total: Optional[int] = None  # None: nobody declared a length
        self.received = 0
        self.retries = 0
        self.seconds = 0.0  # what the successful attempt took
        self.digests: dict[str, str] = {}

    async def run(self) -> None:
        """Fetch the file, retrying transient failures as chunks are retried."""
        max_attempts = max(1, self._config.max_retries_per_chunk)
        while True:
            try:
                started = time.monotonic()
                await self._attempt()
                self.seconds = time.monotonic() - started
                return
            except ReliaDLError as err:
                if not err.is_retryable or self.retries + 1 >= max_attempts:
                    logger.error("stream.failed", attempts=self.retries + 1, error=str(err))
                    raise
                self.retries += 1
                delay = self._backoff(self.retries, err)
                logger.warning(
                    "stream.retry",
                    attempt=self.retries,
                    delay=round(delay, 2),
                    discarded_bytes=self.received,
                    error=str(err),
                )
            await asyncio.sleep(delay)

    def publish(self, output: Path) -> None:
        """Move the finished file to its final name, replacing any previous one."""
        try:
            os.replace(self._part_path, output)
        except OSError as err:
            raise _storage_error(err, output) from err

    @property
    def wrote_part(self) -> bool:
        """True once the partial file is this transfer's, not an earlier session's."""
        return self._owns_part

    def discard(self) -> None:
        """Remove the partial file, unless it is still that of an earlier session."""
        if not self._owns_part:
            return
        try:
            self._part_path.unlink(missing_ok=True)
        except OSError as err:
            logger.warning("stream.partial_not_removed", path=str(self._part_path), error=str(err))

    async def _attempt(self) -> None:
        self.received = 0
        attributes = {
            "reliadl.chunk.index": 0,
            "reliadl.chunk.attempt": self.retries + 1,
            "server.address": host_of(self._url),
        }
        with self.span.child("download.chunk", attributes) as span:
            try:
                # The original URL, not the one the probe was redirected to: a
                # redirect target may be a signed address that expires between tries.
                async with self._client.stream("GET", self._url) as response:
                    span.set({"http.response.status_code": response.status_code})
                    self.total = self._accept(response)
                    with self._open_part() as part:
                        await self._receive(response, part, span)
            except httpx.HTTPError as err:
                raise transport_error(err, self._url) from err
            finally:
                # Without a declared length, the range is what arrived.
                length = self.total or self.received
                if length:
                    span.set({"reliadl.chunk.byte_range": f"0-{length - 1}"})

    def _accept(self, response: httpx.Response) -> Optional[int]:
        """Check that the reply is the plain file, and return its length if known."""
        if response.status_code != 200:
            if response.is_success:
                raise HTTPError(
                    f"HTTP {response.status_code} from {self._url} is not a complete file",
                    status_code=response.status_code,
                    url=self._url,
                    is_retryable=False,
                )
            raise http_error(response, self._url)
        refusal = encoding_refusal(response, self._url)
        if refusal:
            raise refusal
        declared = None
        if "transfer-encoding" not in response.headers:  # which overrides any length
            declared = parse_int(response.headers.get("content-length"))
        if declared is None:
            declared = self._probed_size
        if self._required_size is None:
            return declared
        if declared is not None and declared != self._required_size:
            raise PreconditionFailedError(
                f"Manifest describes a {self._required_size}-byte file but the server reports "
                f"{declared}; the manifest does not match this payload",
                url=self._url,
            )
        return self._required_size

    def _open_part(self) -> IO[bytes]:
        """Start the partial file afresh and make sure the file will fit."""
        directory = self._part_path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._part_path.unlink(missing_ok=True)
            # Unbuffered, because _receive already coalesces.
            part = open(self._part_path, "wb", buffering=0)
        except OSError as err:
            raise _storage_error(err, self._part_path) from err
        try:
            self._owns_part = True
            self._on_open(self.total)
            if self.total and self._config.pre_check_disk_space:
                try:
                    free = shutil.disk_usage(directory).free
                except OSError:
                    free = self.total  # cannot tell; a full disk fails the write
                if free < self.total:
                    raise DiskFullError(
                        f"Insufficient disk space in {directory}: available {free} bytes, "
                        f"required {self.total} bytes",
                        available_bytes=free,
                        required_bytes=self.total,
                        path=str(directory),
                    )
        except BaseException:
            part.close()
            raise
        return part

    async def _receive(self, response: httpx.Response, part: IO[bytes], span: Span) -> None:
        hashers = {name: StreamingHashVerifier(name) for name in self._algorithms}
        threshold = max(4096, self._config.write_buffer_bytes)
        buffer: list[bytes] = []
        buffered = 0
        self._on_progress(0)
        async for data in response.aiter_raw():
            if self.total is not None and self.received + len(data) > self.total:
                raise HTTPError(
                    f"{self._url} sent more than the expected {self.total} bytes",
                    status_code=response.status_code,
                    url=self._url,
                    is_retryable=False,
                )
            await self._throttle(len(data))
            for hasher in hashers.values():
                hasher.update(data)
            buffer.append(data)
            buffered += len(data)
            self.received += len(data)
            if buffered >= threshold:
                await self._write_block(span, part, b"".join(buffer))
                buffer.clear()
                buffered = 0
            self._on_progress(self.received)
        if self.total is not None and self.received != self.total:
            raise NetworkError(
                f"Transfer from {self._url} truncated: received {self.received} of {self.total} bytes",
                url=self._url,
            )
        await self._write_block(span, part, b"".join(buffer))
        await self._store(os.fsync, part.fileno())
        self.digests = {name: hasher.hexdigest() for name, hasher in hashers.items()}

    async def _write_block(self, span: Span, part: IO[bytes], data: bytes) -> None:
        """Append ``data``, the last bytes received."""
        if not data:
            return
        attributes = {"reliadl.write.offset": self.received - len(data), "reliadl.write.bytes": len(data)}
        with span.child("storage.write", attributes):
            await self._store(_write, part, data)

    async def _store(self, func: Callable[..., Any], *args: Any) -> None:
        try:
            await settle_in_thread(func, *args)
        except OSError as err:
            raise _storage_error(err, self._part_path) from err


def _write(part: IO[bytes], data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[part.write(view):]


def _storage_error(err: OSError, path: Path) -> StorageError:
    message = f"Could not write {path}: {err}"
    if err.errno in (errno.ENOSPC, errno.EDQUOT):
        return DiskFullError(message, path=str(path), cause=err)
    if err.errno in (errno.EACCES, errno.EPERM):
        return StoragePermissionError(message, path=str(path), cause=err)
    return StorageError(message, path=str(path), cause=err)
