"""
Asynchronous HTTP range download engine for ReliaDL.

Probes the origin for range support, splits the file into fixed-size chunks,
and fetches them concurrently over a pooled ``httpx.AsyncClient``. Each chunk
is streamed straight into a pre-allocated ``<output>.part`` file with
positional writes, hashed on the fly, and checkpointed to the session state
file once its bytes are on disk. An interrupted session (Ctrl+C, SIGTERM, a
chunk that exhausts its retries) leaves a state file that ``resume`` picks up,
re-verifying every chunk it claims to have before trusting it.

An origin that cannot serve ranges is fetched with one plain GET instead (see
``reliadl.single_stream``). That transfer has no state file and cannot be resumed.
"""

from __future__ import annotations

import asyncio
import copy
import errno
import importlib.util
import os
import random
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional, Sequence, Union

import httpx

from reliadl.exceptions import (
    ChunkHashMismatchError,
    DownloadCancelledError,
    FileHashMismatchError,
    HTTPError,
    ManifestError,
    NetworkError,
    PreconditionFailedError,
    RangeNotSupportedError,
    ReliaDLError,
    StorageError,
    SubBlockCorruptedError,
)
from reliadl.fs import exists, is_file, resume_command
from reliadl.hash_verifier import (
    StreamingHashVerifier,
    compute_file_hash,
    constant_time_compare,
    normalize_hash,
)
from reliadl.http_errors import encoding_refusal, http_error, parse_int, transport_error
from reliadl.logger import get_logger
from reliadl.models import (
    ChunkState,
    ChunkStatus,
    DownloadConfig,
    DownloadResult,
    DownloadState,
    DownloadStatus,
    ProgressReport,
)
from reliadl.rate_limiter import TokenBucketRateLimiter
from reliadl.manifest import (
    DEFAULT_SUB_BLOCK_SIZE,
    ChunkManifest,
    SubBlockStreamValidator,
    load_manifest,
)
from reliadl.scheduling import (
    DEFAULT_PLAN_BATCH,
    MirrorSelection,
    SchedulingPolicy,
    TransferScheduler,
    resolve_policy,
    single_stream_policy,
)
from reliadl.session_lock import lock_target_async
from reliadl.settle import settle, settle_in_thread
from reliadl.single_stream import SingleStreamFetch
from reliadl.sparse_writer import SparseFileWriter
from reliadl.state_manager import StateManager
from reliadl.telemetry.metrics import DownloadMetrics, MetricsRecorder
from reliadl.telemetry.tracing import NO_SPAN, Span, host_of, session_span

logger = get_logger("reliadl.download_engine")

# Temporary suffix for in-progress downloads; renamed on completion
PART_SUFFIX = ".part"
# 1 MiB buffer for chunk revalidation during session resume
_REVALIDATE_READ_SIZE = 1024 * 1024

ProgressCallback = Callable[[ProgressReport], None]


# ProgressReport.chunk_map characters.
_CHUNK_MARKS = {
    ChunkStatus.PENDING: ".",
    ChunkStatus.DOWNLOADING: ">",
    ChunkStatus.IN_PROGRESS: ">",
    ChunkStatus.VERIFYING: ">",
    ChunkStatus.COMPLETE: "#",
    ChunkStatus.COMPLETED: "#",
    ChunkStatus.FAILED: "x",
    ChunkStatus.ABANDONED: "x",
}


@dataclass(frozen=True)
class RemoteFileInfo:
    """What a HEAD (or one-byte range) probe learned about the remote file."""

    url: str
    size: Optional[int]
    accepts_ranges: bool
    etag: Optional[str] = None
    last_modified: Optional[str] = None

    @property
    def if_range(self) -> Optional[str]:
        """Validator for ``If-Range`` per RFC 9110 Section 13.1.5; prefers strong ETag."""
        if self.etag and not self.etag.startswith("W/"):
            return self.etag
        return self.last_modified


def _covers_file(chunks: Sequence[ChunkState], file_size: int) -> bool:
    """True when the chunk ranges tile ``[0, file_size)``: no gap, overlap or excess."""
    covered = 0
    for chunk in sorted(chunks, key=lambda c: c.start_byte):
        if chunk.start_byte != covered or chunk.end_byte < chunk.start_byte:
            return False
        covered = chunk.end_byte + 1
    return covered == file_size


def _is_complete(state: DownloadState) -> bool:
    """True only when every byte of the file belongs to a successfully fetched chunk."""
    return all(c.status.is_successful for c in state.chunks) and _covers_file(
        state.chunks, state.file_size
    )


def _drop_conflicting_chunks(state: DownloadState) -> None:
    """
    Discard chunks that overlap an earlier one or fall outside the file.

    Their ranges then count as missing and are planned again; kept as they are,
    the session could never pass the completeness check.
    """
    kept: list[ChunkState] = []
    covered = 0
    for chunk in sorted(state.chunks, key=lambda c: c.start_byte):
        if covered <= chunk.start_byte <= chunk.end_byte < state.file_size:
            kept.append(chunk)
            covered = chunk.end_byte + 1
    if len(kept) != len(state.chunks):
        logger.warning("state.conflicting_chunks_dropped", chunks=len(state.chunks) - len(kept))
        state.chunks = sorted(kept, key=lambda c: c.index)


def _add_missing_chunks(state: DownloadState, chunk_size: int, *, fill_tail: bool) -> int:
    """
    Cover every byte of the file that the state file has no chunk for.

    Lazy (adaptive) planning leaves the tail unplanned, and a session that is
    finalized without it would contain zeros. Returns the first byte still
    uncovered: the file size when ``fill_tail`` is set, otherwise where the
    adaptive planner has to continue from.
    """
    size = max(1, chunk_size)
    next_index = max((c.index for c in state.chunks), default=-1) + 1
    missing: list[tuple[int, int]] = []
    covered = 0
    for chunk in sorted(state.chunks, key=lambda c: c.start_byte):
        if chunk.start_byte > covered:
            missing.append((covered, chunk.start_byte))
        covered = max(covered, chunk.end_byte + 1)
    if fill_tail and covered < state.file_size:
        missing.append((covered, state.file_size))
        covered = state.file_size
    for gap_start, gap_end in missing:
        for start in range(gap_start, gap_end, size):
            state.chunks.append(
                ChunkState(index=next_index, start_byte=start, end_byte=min(start + size, gap_end) - 1)
            )
            next_index += 1
    return covered


def plan_chunks(file_size: int, chunk_size: int) -> list[ChunkState]:
    """Split ``file_size`` bytes into contiguous, non-overlapping chunk states."""
    # chunk_size must be positive to avoid infinite loop in range generation
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    return [
        ChunkState(index=index, start_byte=start, end_byte=min(start + chunk_size, file_size) - 1)
        for index, start in enumerate(range(0, file_size, chunk_size))
    ]


def _parse_content_range(value: Optional[str]) -> Optional[tuple[int, int, Optional[int]]]:
    """Parse ``bytes <start>-<end>/<total|*>`` into ``(start, end, total)``."""
    if not value or not value.lower().startswith("bytes "):
        return None
    try:
        span, _, total = value[6:].strip().partition("/")
        start, _, end = span.partition("-")
        return int(start), int(end), None if total in ("", "*") else int(total)
    except ValueError:
        return None


class DownloadEngine:
    """
    Parallel range downloader bounded by ``config.max_parallel_workers``.

    One engine runs one session at a time. ``request_shutdown`` may be called
    from a signal handler on the engine's event loop to stop the session
    cleanly; the awaiting ``download``/``resume`` call then raises
    ``DownloadCancelledError`` after the state file has been written.

    ``metrics`` is fed as chunks complete; serving it is up to the caller.

    Sessions are traced when ``tracer`` or ``tracer_provider`` is given, or an
    OTLP endpoint is set in the environment; see ``reliadl.telemetry.tracing``.
    """

    def __init__(
        self,
        config: Optional[DownloadConfig] = None,
        *,
        state_manager: Optional[StateManager] = None,
        progress_callback: Optional[ProgressCallback] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        policy_callback: Optional[Callable[[SchedulingPolicy], None]] = None,
        tracer: Any = None,
        tracer_provider: Any = None,
        metrics: Optional[DownloadMetrics] = None,
    ) -> None:
        self._config = config if config is not None else DownloadConfig()
        self._state_manager = state_manager if state_manager is not None else StateManager(
            default_state_dir=self._config.state_directory,
        )
        self._progress_callback = progress_callback
        self._transport = transport
        self._policy_callback = policy_callback
        self._tracer = tracer
        self._tracer_provider = tracer_provider
        self._span = NO_SPAN  # the current session's
        self._metrics = MetricsRecorder(metrics)
        # What the current (or last) session actually does; None before the first.
        self.scheduling_policy: Optional[SchedulingPolicy] = None
        self._shutdown = asyncio.Event()
        self._limiter: Optional[TokenBucketRateLimiter] = None  # one per session
        # -- Per-session progress accounting --
    # Bytes of chunks still in flight are
        # tracked separately so a retried chunk does not count twice.
        self._in_flight: dict[int, int] = {}
        self._state: Optional[DownloadState] = None
        self._total_bytes: Optional[int] = 0  # None while the size is unknown
        # Set only in a single-stream session, whose whole file counts as one chunk.
        self._stream_status: Optional[ChunkStatus] = None
        # -- Checkpointing configuration --
    # Checkpointing is serialized and rate-limited. Serialized because every
        # worker writes the same DownloadState object to the same path, so two
        # concurrent saves would interleave; rate-limited because a checkpoint
        # fsyncs the output file and rewrites the whole state JSON, and doing that
        # once per chunk per worker stalls every other worker behind the I/O.
        self._checkpoint_lock = asyncio.Lock()
        self._chunks_since_checkpoint = 0
        self._last_checkpoint_at = 0.0
        # Indexes of the chunks an fsync has confirmed, and whether one has failed.
        self._durable: set[int] = set()
        self._sync_failed = False
        # How this session's saves went, for whoever reports how it ended.
        self.state_saved = False
        self.save_failure: Optional[StorageError] = None
        # Built per transfer in _run, because it is sized from the file.
        self._scheduler: Optional[TransferScheduler] = None
        # chunk index -> mirrors that already failed this chunk, this session only
        self._failed_mirrors: dict[int, list[str]] = {}
        # chunk index -> per-sub-block SHA-256 digests (SBM-IA localization) from the manifest, when one
        # was supplied. Their presence is what makes localization possible: without
        # them a chunk is verifiable only as a whole.
        self._sub_blocks: dict[int, list[str]] = {}
        self._sub_block_size = DEFAULT_SUB_BLOCK_SIZE
        # chunk index -> bytes at the head of the chunk already verified good, so a
        # retry re-fetches only the remainder instead of the whole range.
        self._verified_prefix: dict[int, int] = {}
        self._reset_progress()

    @property
    def config(self) -> DownloadConfig:
        return self._config

    def request_shutdown(self) -> None:
        """Stop dispatching chunks, abort in-flight ones, and checkpoint state."""
        self._shutdown.set()

    # ── Public entry points ────────────────────────────────────────────────

    async def download(
        self,
        url: str,
        output_path: Union[str, Path],
        expected_hash: Optional[str] = None,
    ) -> DownloadResult:
        """
        Download ``url`` to ``output_path``, starting a fresh session.

        Raises:
            TargetBusyError: another session is working on ``output_path``.
        """
        output = Path(output_path).resolve()

        async def session() -> DownloadResult:
            async with lock_target_async(output):
                return await self._download(url, output, expected_hash)

        return await self._traced({"server.address": host_of(url), "reliadl.download.resumed": False}, session)

    async def _traced(
        self, attributes: dict[str, Any], session: Callable[[], Coroutine[Any, Any, DownloadResult]]
    ) -> DownloadResult:
        async with session_span(attributes, tracer=self._tracer, tracer_provider=self._tracer_provider) as span:
            self._span = span
            try:
                result = await session()
            except FileHashMismatchError:
                span.set({"reliadl.file.hash_verification": "failed"})
                raise
            finally:
                self._span = NO_SPAN
            span.set(
                {
                    "reliadl.file.size": result.file_size,
                    "reliadl.file.hash_verification": "passed" if result.is_verified else "not_checked",
                }
            )
            return result

    async def _download(self, url: str, output: Path, expected_hash: Optional[str]) -> DownloadResult:
        part_path = output.with_name(output.name + PART_SUFFIX)
        expected = normalize_hash(expected_hash) if expected_hash else None

        self._shutdown.clear()
        async with self._build_client() as client:
            info = await self.probe(client, url)
            if not info.accepts_ranges or info.size is None:
                return await self._download_single_stream(client, info, url, output, expected)

            state = DownloadState(
                download_id=uuid.uuid4().hex,
                url=url,
                target_path=str(output),
                file_size=info.size,
                chunk_size=self._config.chunk_size_bytes,
                hash_algorithm=self._config.hash_algorithm,
                expected_file_hash=expected,
                etag=info.etag,
                output_path=str(part_path),
                status=DownloadStatus.DOWNLOADING,
                chunks=[],
            )
            manifest_path = self._config.manifest_path
            self._sub_blocks = {}
            manifest_chunks = self._load_manifest_chunks(info.size, manifest_path)
            policy = resolve_policy(
                origin_url=url,
                adaptive_chunks=self._config.adaptive_chunk_sizing,
                adaptive_mirrors=self._config.adaptive_mirror_routing,
                mirrors=self._config.mirrors,
                manifest=manifest_chunks is not None,
                sub_block_repair=bool(self._sub_blocks),
            )
            self.scheduling_policy = policy
            state.scheduling = self._recorded_scheduling(policy, manifest_path)
            # The scheduler owns the chunk partition from here on. With both
            # policies off it returns the same fixed partition plan_chunks()
            # produced, so the default path is unchanged.
            self._scheduler = self._build_scheduler(url, info.size, policy)
            if manifest_chunks is not None:
                # A manifest fixes the partition and supplies the digests, so it
                # overrides both the fixed size and the adaptive planner: the
                # boundaries must match the ones the hashes were computed over.
                # The policy above keeps the planner off, or it would keep issuing
                # further chunks on top of the manifest's partition as the queue
                # drained and the file would be fetched twice over.
                state.chunks = manifest_chunks
                state.chunk_size = manifest_chunks[0].size if manifest_chunks else state.chunk_size
            else:
                state.chunks = self._scheduler.plan_initial()
            # A leftover .part from an abandoned session holds unrelated bytes.
            part_path.unlink(missing_ok=True)
            writer = SparseFileWriter(
                part_path,
                info.size,
                check_disk_space=self._config.pre_check_disk_space,
            )
            state_path = self._state_manager.get_state_path(output)
            try:
                try:
                    return await self._run(client, info, state, state_path, writer)
                finally:  # also when it fails before there is anything to wind down
                    if not writer.is_closed:
                        await settle_in_thread(writer.close)
            except RangeNotSupportedError as err:
                # Starting over is only right when nothing is lost by it. A
                # finished chunk proves the server can do ranges, so that session
                # stays on disk for resume; and a mirror that ignores ranges says
                # nothing about the origin.
                if err.url not in (url, info.url) or state.completed_chunks:
                    raise
                logger.warning("download.ranges_ignored", url=url, error=str(err))
                part_path.unlink(missing_ok=True)
                self._remove_state(state_path)
                return await self._download_single_stream(client, info, url, output, expected)

    async def _download_single_stream(
        self,
        client: httpx.AsyncClient,
        info: RemoteFileInfo,
        url: str,
        output: Path,
        expected: Optional[str],
    ) -> DownloadResult:
        """Fetch the whole file over one connection, for origins without usable ranges."""
        config = self._config
        manifest = self._open_manifest(config.manifest_path, info.size) if config.manifest_path else None
        self.scheduling_policy = single_stream_policy(
            origin_url=url,
            adaptive_chunks=config.adaptive_chunk_sizing,
            adaptive_mirrors=config.adaptive_mirror_routing,
            mirrors=config.mirrors,
            manifest=manifest is not None,
        )
        # What the finished file has to hash to, per algorithm. The configured
        # algorithm is always computed, because the result reports it.
        required = [(config.hash_algorithm, expected, "expected")] if expected else []
        if manifest is not None:
            required.append(("sha256", manifest.artifact_metadata.file_hash_sha256, "manifest"))

        self._reset_progress()
        self._metrics.session_started(0, 0)
        self._scheduler = None
        self._download_id = uuid.uuid4().hex
        self._stream_status = ChunkStatus.IN_PROGRESS
        self._announce_policy()
        self._span.set({"reliadl.download.id": self._download_id, "reliadl.download.mode": "single-stream"})

        def opened(total: Optional[int]) -> None:
            self._total_bytes = total
            # The .part file an earlier session would resume from is gone now.
            self._remove_state(self._state_manager.get_state_path(output))
            logger.info("download.start", url=url, size=total, mode="single-stream")

        def progressed(received: int) -> None:
            self._in_flight[0] = received
            self._metrics.progress(received, self._total_bytes or 0)
            self._emit_progress()

        def backoff(attempt: int, err: ReliaDLError) -> float:
            self._metrics.retried()
            return self._backoff_delay(attempt, err)

        fetch = SingleStreamFetch(
            client,
            url,
            output.with_name(output.name + PART_SUFFIX),
            config=config,
            algorithms={config.hash_algorithm, *(algorithm for algorithm, _, _ in required)},
            probed_size=info.size,
            required_size=manifest.artifact_metadata.file_size_bytes if manifest else None,
            throttle=self._throttle,
            backoff=backoff,
            on_open=opened,
            on_progress=progressed,
        )
        self._active_workers = 1
        try:
            await self._until_shutdown(self._run_stream(fetch))
            for algorithm, digest, source in required:
                if not constant_time_compare(fetch.digests[algorithm], digest):
                    cut = "" if fetch.total is not None else (
                        " (the server sent no length, so the transfer may have been cut short)"
                    )
                    raise FileHashMismatchError(
                        f"Downloaded file hash {fetch.digests[algorithm]} does not match "
                        f"{source} {digest}{cut}; nothing was kept",
                        expected_hash=digest,
                        computed_hash=fetch.digests[algorithm],
                    )
        except DownloadCancelledError:
            fetch.discard()
            raise DownloadCancelledError(self._stream_interrupted(fetch, output)) from None
        except BaseException:
            fetch.discard()
            raise
        finally:
            self._active_workers = 0

        confirmed = bool(required) or fetch.total is not None
        try:
            fetch.publish(output)
        except ReliaDLError as err:
            # Only the name is wrong, so the file is not discarded like the rest.
            part = output.with_name(output.name + PART_SUFFIX)
            doubt = "" if confirmed else " (the server sent no length, so check that it is complete)"
            raise StorageError(
                f"Could not move the finished download to {output}: {err.__cause__}. It is kept in "
                f"{part}{doubt}; rename it to {output.name} yourself: downloading again would replace it",
                path=str(output),
                cause=err,
            ) from err
        if not confirmed:
            logger.warning(
                "download.completeness_unconfirmed",
                path=str(output),
                size=fetch.received,
                reason="the server sent no length and no expected hash was given",
            )
        self._in_flight = {}
        self._total_bytes = self._completed_bytes = fetch.received
        self._stream_status = ChunkStatus.COMPLETE
        self._emit_progress(force=True)
        elapsed = time.monotonic() - self._started_at
        logger.info("download.complete", path=str(output), size=fetch.received, seconds=round(elapsed, 3))
        return DownloadResult(
            output_path=output,
            file_hash=fetch.digests[config.hash_algorithm],
            is_verified=bool(required),
            file_size=fetch.received,
            total_chunks=1,
            chunks_retried=1 if fetch.retries else 0,
            total_bytes_downloaded=fetch.received,
            elapsed_seconds=elapsed,
            average_speed_bps=fetch.received / elapsed if elapsed > 0 else 0.0,
            download_id=self._download_id,
            single_stream=True,
            completeness_confirmed=confirmed,
        )

    async def _run_stream(self, fetch: SingleStreamFetch) -> None:
        with self._span.child("download.worker", {"reliadl.worker.index": 0}) as span:
            fetch.span = span
            self._metrics.workers(1)
            try:
                await fetch.run()
            finally:
                self._metrics.workers(-1)
            self._metrics.chunk_done(fetch.received, 0, fetch.seconds)
            self._metrics.progress(fetch.received, fetch.received)

    def _stream_interrupted(self, fetch: SingleStreamFetch, output: Path) -> str:
        """What an interrupted single stream left behind, which depends on how far it got."""
        start_over = (
            "The server does not support byte ranges, so it cannot be resumed and a new "
            "download starts from the beginning"
        )
        part = output.with_name(output.name + PART_SUFFIX)
        try:
            if fetch.wrote_part:
                fate = "could not be removed" if exists(part) else "was removed"
                return f"Download interrupted: the partial file {fate}. {start_over}"
            if exists(part) or self._state_manager.exists(self._state_manager.get_state_path(output)):
                return (
                    "Download interrupted before anything was written: the files of an "
                    f"earlier session were kept. {start_over}"
                )
        except StorageError as err:  # this is raised in place of the interruption
            return f"Download interrupted: what is left could not be checked ({err.message}). {start_over}"
        return f"Download interrupted: nothing was written. {start_over}"

    async def _until_shutdown(self, transfer: Coroutine[Any, Any, None]) -> None:
        """Await a single-stream transfer, aborting it if a shutdown is requested first."""
        task = asyncio.create_task(transfer)
        stop = asyncio.create_task(self._shutdown.wait())
        reported = False  # whether the transfer's own outcome reaches the caller
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
            if self._shutdown.is_set() and not task.done():
                raise DownloadCancelledError("Download interrupted")
            reported = True
            await task
        finally:
            stop.cancel()
            # Nothing may still be writing when the caller removes the file.
            task.cancel()
            [outcome] = await settle(asyncio.gather(task, return_exceptions=True))
            if not reported and isinstance(outcome, Exception):
                logger.error("download.stream_error", error=str(outcome), kind=type(outcome).__name__)

    async def resume(self, state_path: Union[str, Path]) -> DownloadResult:
        """
        Continue the session recorded in ``state_path``.

        Raises:
            TargetBusyError: another session is working on the same output.
        """
        path = Path(state_path).resolve()
        return await self._traced({"reliadl.download.resumed": True}, lambda: self._locked_resume(path))

    async def _locked_resume(self, path: Path) -> DownloadResult:
        # Read without repairing anything until the target is this session's.
        target = Path(self._state_manager.load_readonly(path)[0].target_path)
        async with lock_target_async(target):
            return await self._resume(path)

    async def _resume(self, path: Path) -> DownloadResult:
        state = self._state_manager.load(path)
        self._span.set({"server.address": host_of(state.url)})
        self._shutdown.clear()
        part_path = Path(state.output_path or state.target_path + PART_SUFFIX)

        async with self._build_client() as client:
            info = await self.probe(client, state.url)
            if not info.accepts_ranges or info.size is None:
                # Restarting as a single stream would throw away verified chunks
                # over what may be one misbehaving edge, so that is left to the user.
                raise RangeNotSupportedError(
                    f"{state.url} no longer supports byte-range requests, so the saved chunks "
                    "cannot be continued; they were kept in case it recovers, and a new "
                    "download of the same file starts over on a single connection",
                    url=state.url,
                )
            if info.size != state.file_size or (
                state.etag and info.etag and state.etag != info.etag
            ):
                raise PreconditionFailedError(
                    f"Remote file changed since the session started "
                    f"(size {state.file_size} -> {info.size}, "
                    f"ETag {state.etag} -> {info.etag}); start a new download",
                    etag=info.etag,
                    url=state.url,
                )

            if not is_file(part_path):
                for chunk in state.chunks:
                    self._reset_chunk(chunk)
            writer = SparseFileWriter(part_path, state.file_size, check_disk_space=False)
            try:
                await asyncio.to_thread(self._revalidate_chunks, state, writer)
                state.status = DownloadStatus.DOWNLOADING
                _drop_conflicting_chunks(state)
                policy = self._resume_policy(state)
                # A resumed session keeps the boundaries already recorded in the
                # state file; adaptive sizing only applies to the part of the file
                # that was never planned, so the planner starts past what the
                # earlier session covered.
                planned_through = _add_missing_chunks(
                    state, state.chunk_size, fill_tail=not policy.adaptive_chunks
                )
                self._scheduler = self._build_scheduler(state.url, state.file_size, policy)
                self._scheduler.advance_to(
                    planned_through, max((c.index for c in state.chunks), default=-1) + 1
                )
                return await self._run(client, info, state, path, writer)
            finally:
                # Re-hashing can take minutes, so a cancelled resume does not wait
                # for it: closing the writer makes its next read fail instead.
                if not writer.is_closed:
                    await settle_in_thread(writer.close)

    async def probe(self, client: httpx.AsyncClient, url: str) -> RemoteFileInfo:
        """
        Discover size, range support, and validators for ``url``.

        HEAD is tried first. Servers that reject HEAD, do not advertise
        ``Accept-Ranges`` or report a length of zero get a one-byte range GET, whose 206 and
        ``Content-Range`` total settle both questions at once. Any other answer
        means ranges are unusable, which includes the 416 an empty file gets.
        """
        try:
            head = await client.head(url)
        except httpx.HTTPError as err:
            raise transport_error(err, url) from err

        if head.is_success:
            size = parse_int(head.headers.get("content-length"))
            # A zero is not taken from HEAD alone: some servers and proxies send
            # it for any file, and nothing later would notice the empty result.
            if size is not None and size > 0 and head.headers.get("accept-ranges", "").lower() == "bytes":
                return RemoteFileInfo(
                    url=str(head.url),
                    size=size,
                    accepts_ranges=True,
                    etag=head.headers.get("etag"),
                    last_modified=head.headers.get("last-modified"),
                )

        try:
            async with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as response:
                etag = response.headers.get("etag")
                last_modified = response.headers.get("last-modified")
                if response.status_code == 206:
                    parsed = _parse_content_range(response.headers.get("content-range"))
                    total = parsed[2] if parsed else None
                    return RemoteFileInfo(
                        url=str(response.url),
                        size=total,
                        accepts_ranges=total is not None,
                        etag=etag,
                        last_modified=last_modified,
                    )
                unsatisfiable = response.status_code == 416
                if not response.is_success and not unsatisfiable:
                    raise http_error(response, url)
                return RemoteFileInfo(
                    url=str(response.url),
                    # A 416 carries the length of its error page, not of the file.
                    size=None if unsatisfiable else parse_int(response.headers.get("content-length")),
                    accepts_ranges=False,
                    etag=etag,
                    last_modified=last_modified,
                )
        except httpx.HTTPError as err:
            raise transport_error(err, url) from err

    # ── Session orchestration ──────────────────────────────────────────────

    def _resume_policy(self, state: DownloadState) -> SchedulingPolicy:
        """
        Combine what the session recorded with what is configured now.

        ``resume`` takes no scheduling flags, so a configuration can add a policy
        or replace the mirror list but the recorded ones are never dropped.
        """
        recorded = state.scheduling or {}
        mirrors = self._config.mirrors or recorded.get("mirrors", [])
        # Only a manifest session records whole-chunk digests.
        from_manifest = any(c.expected_hash for c in state.chunks)
        manifest_path = self._config.manifest_path or recorded.get("manifest_path")
        self._sub_blocks = {}
        load_error = ""
        if manifest_path:
            try:
                # Digests apply only to the exact ranges they were computed over.
                ranges = {(c.index, c.start_byte, c.end_byte) for c in state.chunks}
                entries = self._load_manifest_chunks(state.file_size, manifest_path) or []
                matching = {c.index for c in entries if (c.index, c.start_byte, c.end_byte) in ranges}
                self._sub_blocks = {i: d for i, d in self._sub_blocks.items() if i in matching}
            except (ReliaDLError, OSError) as err:
                self._sub_blocks = {}  # a rejected manifest may have been partly read
                load_error = f"Manifest {manifest_path} could not be loaded, so localized repair is off: {err}"
        # Sizing can only act on bytes no chunk has been planned for yet.
        unplanned = max((c.end_byte + 1 for c in state.chunks), default=0) < state.file_size
        was_adaptive = bool(recorded.get("adaptive_chunk_sizing"))
        wants_adaptive = was_adaptive or self._config.adaptive_chunk_sizing
        policy = resolve_policy(
            origin_url=state.url,
            # With nothing left to size, report how the layout was planned.
            adaptive_chunks=wants_adaptive if unplanned or from_manifest else was_adaptive,
            adaptive_mirrors=self._config.adaptive_mirror_routing
            or bool(recorded.get("adaptive_mirror_routing")),
            mirrors=mirrors,
            manifest=from_manifest,
            sub_block_repair=bool(self._sub_blocks),
        )
        warnings = list(policy.warnings)
        if wants_adaptive and not unplanned and not from_manifest:
            warnings.append(
                "Adaptive chunk sizing has no effect: the state file already plans every byte, "
                "so its chunk layout is kept."
            )
        if load_error:
            warnings.append(load_error)
        policy = replace(policy, warnings=tuple(warnings), layout_final=not unplanned)
        self.scheduling_policy = policy
        state.scheduling = self._recorded_scheduling(policy, manifest_path if from_manifest else None)
        return policy

    @staticmethod
    def _recorded_scheduling(
        policy: SchedulingPolicy, manifest_path: Optional[str]
    ) -> Optional[dict]:
        recorded: dict = {}
        if policy.adaptive_chunks:
            recorded["adaptive_chunk_sizing"] = True
        if policy.adaptive_mirrors:
            recorded["adaptive_mirror_routing"] = True
            recorded["mirrors"] = list(policy.mirrors)
        if manifest_path:
            # Absolute, so that resume works from another directory.
            recorded["manifest_path"] = str(Path(manifest_path).resolve())
        return recorded or None

    @staticmethod
    def _open_manifest(path: str, file_size: Optional[int]) -> ChunkManifest:
        """Load a manifest and reject one that is inconsistent or describes another file."""
        manifest = load_manifest(path)
        declared = manifest.artifact_metadata.file_size_bytes
        if file_size is not None and declared != file_size:
            raise PreconditionFailedError(
                f"Manifest describes a {declared}-byte file but the server reports "
                f"{file_size}; the manifest does not match this payload",
            )
        # The manifest's own Merkle root is checked against the chunk list it
        # carries, so a manifest whose chunk hashes were altered after signing is
        # rejected before a single byte is fetched.
        if manifest.chunking_topology.merkle_tree_root:
            # Raises ManifestError on mismatch.
            manifest.verify_merkle_root()
        return manifest

    def _load_manifest_chunks(
        self, file_size: int, path: Optional[str]
    ) -> Optional[list[ChunkState]]:
        """
        Load a manifest and adopt its partition and digests.

        Returns None when no manifest is given. A manifest is what makes
        per-chunk and per-sub-block verification possible at all: without one the
        engine can only check the whole file at the end, and a corrupt byte is
        not attributable to any chunk.

        The manifest's own chunk boundaries are adopted verbatim, because its
        hashes were computed over exactly those ranges; re-partitioning the file
        would make every digest meaningless.
        """
        if not path:
            return None
        manifest = self._open_manifest(path, file_size)
        chunks: list[ChunkState] = []
        for entry in manifest.chunks:
            chunks.append(
                ChunkState(
                    index=entry.index,
                    start_byte=entry.start_byte,
                    end_byte=entry.end_byte,
                    expected_hash=entry.sha256,
                )
            )
            if entry.sub_blocks:
                self._sub_blocks[entry.index] = list(entry.sub_blocks)
        if not _covers_file(chunks, file_size):
            raise ManifestError(
                f"Manifest {path} does not cover the {file_size}-byte file exactly: "
                "its chunks leave a gap, overlap or stop short",
                manifest_path=str(path),
            )
        logger.info(
            "manifest.loaded",
            path=str(path),
            chunks=len(chunks),
            with_sub_blocks=len(self._sub_blocks),
        )
        return chunks

    def _build_scheduler(
        self,
        url: str,
        file_size: int,
        policy: SchedulingPolicy,
    ) -> TransferScheduler:
        """Construct the scheduling seam for one transfer."""
        return TransferScheduler(
            origin_url=url,
            file_size=file_size,
            fixed_chunk_size=self._config.chunk_size_bytes,
            adaptive_chunk_sizing=policy.adaptive_chunks,
            adaptive_mirror_routing=policy.adaptive_mirrors,
            mirrors=policy.mirrors,
            hash_algorithm=self._config.hash_algorithm,
            # Never plan fewer chunks per batch than there are workers, or the
            # pool would start partly idle and the first refill would be a
            # thundering herd of workers all finding an empty queue.
            plan_batch=max(DEFAULT_PLAN_BATCH, self._config.max_parallel_workers),
            workers=self._config.max_parallel_workers,
        )

    async def _run(
        self,
        client: httpx.AsyncClient,
        info: RemoteFileInfo,
        state: DownloadState,
        state_path: Path,
        writer: SparseFileWriter,
    ) -> DownloadResult:
        self._reset_progress()
        self._download_id = state.download_id
        self._total_bytes = state.file_size
        self._completed_bytes = sum(c.size for c in state.completed_chunks)
        self._resumed_bytes = self._completed_bytes
        self._state = state
        self._metrics.session_started(self._completed_bytes, state.file_size)
        # What an earlier session recorded was synced before it was recorded.
        self._durable = {c.index for c in state.completed_chunks}
        self._sync_failed = False

        queue: asyncio.Queue[ChunkState] = asyncio.Queue()
        for chunk in state.chunks:
            if not chunk.status.is_successful:
                self._reset_chunk(chunk)
                queue.put_nowait(chunk)
        # A resumed adaptive session may have little or nothing left of what was
        # planned, and the worker count below is taken from the queue.
        while queue.qsize() < self._config.max_parallel_workers and self._refill_queue(queue, state):
            pass

        self._announce_policy()
        self._span.set(
            {
                "reliadl.download.id": state.download_id,
                "reliadl.download.mode": "parallel",
                "reliadl.file.size": state.file_size,
            }
        )
        self._save_state(state, state_path)
        worker_count = min(self._config.max_parallel_workers, max(1, queue.qsize()))
        logger.info(
            "download.start",
            url=state.url,
            size=state.file_size,
            chunks=state.total_chunks,
            pending=queue.qsize(),
            workers=worker_count,
        )

        workers = [
            asyncio.create_task(self._worker(number, client, info, queue, state, state_path, writer))
            for number in range(worker_count if queue.qsize() else 0)
        ]
        shutdown_waiter = asyncio.create_task(self._shutdown.wait())
        try:
            running = set(workers)
            while running:
                waiting = running if shutdown_waiter.done() else {*running, shutdown_waiter}
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                running = {w for w in workers if not w.done()}
                failed = next((w for w in workers if w.done() and not w.cancelled() and w.exception()), None)
                if failed is not None:
                    await settle(
                        self._wind_down(workers, state, state_path, writer, DownloadStatus.FAILED)
                    )
                    raise failed.exception()  # type: ignore[misc]
                # Once every byte is in, let the workers finish on their own.
                if self._shutdown.is_set() and not _is_complete(state):
                    break
            # Also reached when the last worker saw the shutdown and returned
            # before this loop did.
            if self._shutdown.is_set() and not _is_complete(state):
                unsaved = await settle(self._wind_down(workers, state, state_path, writer))
                if unsaved:  # "resume with ..." would promise what is not there
                    raise unsaved
                raise DownloadCancelledError(
                    f"Download interrupted; resume with: {resume_command(state_path)}",
                    state_file=str(state_path),
                )
        except asyncio.CancelledError:
            if not writer.is_closed:  # else cancelled while already winding down
                await settle(self._wind_down(workers, state, state_path, writer))
            raise
        finally:
            shutdown_waiter.cancel()

        return await self._finalize(state, state_path, writer)

    def _announce_policy(self) -> None:
        policy = self.scheduling_policy
        if policy is None:
            return
        logger.info("download.policy", **policy.as_dict())
        for warning in policy.warnings:
            logger.warning("scheduling.no_effect", reason=warning)
        if self._policy_callback is not None:
            self._policy_callback(policy)

    async def _worker(
        self,
        number: int,
        client: httpx.AsyncClient,
        info: RemoteFileInfo,
        queue: asyncio.Queue[ChunkState],
        state: DownloadState,
        state_path: Path,
        writer: SparseFileWriter,
    ) -> None:
        with self._span.child("download.worker", {"reliadl.worker.index": number}) as span:
            while not self._shutdown.is_set():
                try:
                    chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    # With adaptive sizing the file is partitioned lazily, so an
                    # empty queue means "nothing planned yet", not "nothing left".
                    if self._refill_queue(queue, state):
                        continue
                    return
                self._active_workers += 1
                self._metrics.workers(1)
                try:
                    await self._download_chunk_with_retries(
                        client, info, chunk, state.hash_algorithm, writer, span
                    )
                finally:
                    self._active_workers -= 1
                    self._metrics.workers(-1)
                # The state file may only claim bytes that are durable on disk, so a
                # checkpoint always fsyncs before it saves. See _maybe_checkpoint for
                # why this does not happen on every chunk.
                await self._maybe_checkpoint(state, state_path, writer)
            if not _is_complete(state):
                span.cancel()

    async def _download_chunk_with_retries(
        self,
        client: httpx.AsyncClient,
        info: RemoteFileInfo,
        chunk: ChunkState,
        algorithm: str,
        writer: SparseFileWriter,
        worker_span: Span,
    ) -> None:
        max_attempts = max(1, self._config.max_retries_per_chunk)
        scheduler = self._scheduler
        while True:
            chunk.mark_in_progress()
            # A failed mirror is excluded from the retry so the same broken edge
            # is not immediately chosen again; the breaker handles the longer-term
            # demotion, this only avoids wasting the very next attempt.
            selection = await self._select_mirror(exclude=self._failed_mirrors.get(chunk.index, ()))
            started = time.monotonic()
            url = selection.url if selection else info.url
            kept = self._verified_prefix.get(chunk.index, 0)  # not fetched again
            attributes = {
                "reliadl.chunk.index": chunk.index,
                "reliadl.chunk.byte_range": f"{chunk.start_byte}-{chunk.end_byte}",
                "reliadl.chunk.attempt": chunk.retries + 1,
                "server.address": host_of(url),
            }
            try:
                with worker_span.child("download.chunk", attributes) as span:
                    try:
                        digest = await self._fetch_chunk(client, info, chunk, algorithm, writer, url=url, span=span)
                    except (ChunkHashMismatchError, SubBlockCorruptedError):
                        span.set({"reliadl.chunk.hash_verification": "failed"})
                        raise
                    verification = "passed" if chunk.expected_hash else "not_checked"
                    span.set({"reliadl.chunk.hash_verification": verification})
            except ReliaDLError as err:
                elapsed = time.monotonic() - started
                self._in_flight.pop(chunk.index, None)
                self._record_verified_prefix(chunk, err)
                if scheduler is not None:
                    scheduler.record_failure(selection)
                    if selection is not None and selection.mirror_id:
                        self._failed_mirrors.setdefault(chunk.index, []).append(selection.mirror_id)
                if not err.is_retryable or chunk.retries + 1 >= max_attempts:
                    chunk.mark_abandoned(str(err))
                    logger.error("chunk.abandoned", chunk=chunk.index, attempts=chunk.retries + 1, error=str(err))
                    raise
                chunk.mark_failed(str(err))
                self._metrics.retried()
                delay = self._backoff_delay(chunk.retries, err)
                logger.warning(
                    "chunk.retry",
                    chunk=chunk.index,
                    attempt=chunk.retries,
                    delay=round(delay, 2),
                    seconds=round(elapsed, 3),
                    error=str(err),
                )
                await asyncio.sleep(delay)
                continue
            elapsed = time.monotonic() - started
            if scheduler is not None:
                # The measured transfer feeds both policies: the bandit scores the
                # mirror, and the chunk sizer reads the same throughput estimate.
                scheduler.record_success(
                    selection,
                    bytes_transferred=chunk.size,
                    duration_seconds=elapsed,
                )
            chunk.mark_complete(digest)
            self._verified_prefix.pop(chunk.index, None)
            self._failed_mirrors.pop(chunk.index, None)
            self._in_flight.pop(chunk.index, None)
            self._completed_bytes += chunk.size
            self._metrics.chunk_done(chunk.size - kept, kept, elapsed)
            self._metrics.progress(self._completed_bytes, self._total_bytes or 0)
            self._emit_progress(force=True)
            return

    def _record_verified_prefix(self, chunk: ChunkState, err: ReliaDLError) -> None:
        """
        Remember how much of a failed chunk is known good, so the retry is localized.

        Only a sub-block failure carries that information. The validator checks
        each sub-block as it completes and aborts on the first bad one, so every
        sub-block before it matched its manifest digest and its bytes are already
        written. The retry therefore re-requests from the start of the bad block
        rather than the start of the chunk, and the bytes wasted by one corruption
        fall from the chunk size to the sub-block size.

        Any other failure says nothing about which bytes are sound -- a truncated
        or mis-ranged response could have written anything -- so the prefix is
        cleared and the whole chunk is re-fetched.
        """
        if not isinstance(err, SubBlockCorruptedError):
            self._verified_prefix.pop(chunk.index, None)
            return
        already = self._verified_prefix.get(chunk.index, 0)
        good_blocks = already // self._sub_block_size + err.sub_block_index
        prefix = min(good_blocks * self._sub_block_size, chunk.size)
        if prefix <= already:
            # No forward progress: re-fetch the whole chunk rather than loop on
            # the same offset forever.
            self._verified_prefix.pop(chunk.index, None)
            return
        self._verified_prefix[chunk.index] = prefix
        logger.info(
            "chunk.localized",
            chunk=chunk.index,
            bad_sub_block=err.sub_block_index,
            verified_prefix=prefix,
            refetch_bytes=chunk.size - prefix,
            saved_bytes=prefix,
        )

    async def _select_mirror(self, exclude: Sequence[str] = ()) -> Optional[MirrorSelection]:
        """
        Pick a mirror, waiting out breaker cooldown if every one is open.

        The dispatcher returns None when all mirrors are cooling down. That is a
        wait condition, not a failure, so this sleeps for the shortest remaining
        cooldown and asks again rather than failing the chunk.
        """
        scheduler = self._scheduler
        if scheduler is None:
            return None
        deadline = time.monotonic() + self._config.mirror_wait_timeout_seconds
        while not self._shutdown.is_set():
            selection = scheduler.select_mirror(exclude=exclude)
            if selection is not None:
                return selection
            if time.monotonic() >= deadline:
                # Every mirror is in cooldown and has stayed there. Waiting
                # further would hang the transfer indefinitely rather than fail
                # it, which is worse than failing: the caller gets no error, no
                # progress and no way to tell the two apart. Raising a retryable
                # error hands the chunk back to the normal retry and abandon
                # path, so the download ends with a diagnosable failure.
                raise NetworkError(
                    "No mirror became available within "
                    f"{self._config.mirror_wait_timeout_seconds:.0f}s; all are in "
                    "circuit-breaker cooldown",
                    url=scheduler._origin_url,
                )
            wait = max(0.05, min(scheduler.seconds_until_retry, 5.0))
            logger.debug("mirror.cooldown", seconds=round(wait, 2))
            await asyncio.sleep(wait)
        return None

    async def _fetch_chunk(
        self,
        client: httpx.AsyncClient,
        info: RemoteFileInfo,
        chunk: ChunkState,
        algorithm: str,
        writer: SparseFileWriter,
        url: Optional[str] = None,
        span: Span = NO_SPAN,
    ) -> str:
        # The mirror router may send this request somewhere other than the origin
        # the session was opened against; everything else about the request,
        # including the If-Range validator, is unchanged.
        target_url = url or info.url
        # A retry after a localized failure re-requests only the unverified tail.
        # Everything before resume_at was checked against its sub-block digest on
        # the previous attempt and is already durable on disk, so re-fetching it
        # would be pure waste -- which is the entire point of localization.
        resume_at = self._verified_prefix.get(chunk.index, 0)
        range_start = chunk.start_byte + resume_at
        headers = {"Range": f"bytes={range_start}-{chunk.end_byte}"}
        if info.if_range:
            headers["If-Range"] = info.if_range

        hasher = StreamingHashVerifier(algorithm)
        offset = range_start
        self._in_flight[chunk.index] = resume_at
        request_started = time.monotonic()
        validator = self._build_validator(chunk, resume_at)
        try:
            async with client.stream("GET", target_url, headers=headers) as response:
                span.set({"http.response.status_code": response.status_code})
                if response.status_code == 200:
                    # A 200 to a ranged request means the server ignored the
                    # range, or If-Range failed because the file changed. A
                    # reply still carrying the same validator rules out the latter.
                    validators = (response.headers.get("etag"), response.headers.get("last-modified"))
                    if info.if_range and info.if_range not in validators:
                        raise PreconditionFailedError(
                            f"Remote file changed during download (If-Range {info.if_range} no longer matches)",
                            etag=response.headers.get("etag"),
                            url=target_url,
                        )
                    raise RangeNotSupportedError(
                        f"Server ignored the byte range for chunk {chunk.index}",
                        url=target_url,
                    )
                if response.status_code != 206:
                    raise http_error(response, target_url)
                refusal = encoding_refusal(response, target_url)
                if refusal:
                    raise refusal

                parsed = _parse_content_range(response.headers.get("content-range"))
                if parsed is None or parsed[:2] != (range_start, chunk.end_byte):
                    raise HTTPError(
                        f"Chunk {chunk.index}: requested bytes {range_start}-{chunk.end_byte}, "
                        f"server sent Content-Range {response.headers.get('content-range')!r}",
                        status_code=206,
                        url=target_url,
                        is_retryable=False,
                    )

                # Positional writes are offloaded to a thread, because os.pwrite
                # blocks and this loop runs on the event loop that every other
                # worker's socket reads share. Offloading each network block
                # directly would hand the pool a task per few kilobytes, so blocks
                # are coalesced into write_buffer_bytes first: one thread hop per
                # buffer instead of one per block, with per-worker memory still
                # bounded by the buffer size.
                buffer: list[bytes] = []
                buffered = 0
                buffer_start = offset
                flush_threshold = max(4096, self._config.write_buffer_bytes)
                first_byte_seen = False

                async for data in response.aiter_raw():
                    if not first_byte_seen:
                        first_byte_seen = True
                        # Time to first byte stands in for the path RTT. The chunk
                        # sizer needs an RTT to form a bandwidth-delay product, and
                        # measuring it here costs nothing and tracks the path the
                        # request actually took -- which matters once the mirror
                        # router may send successive chunks to different edges.
                        if self._scheduler is not None:
                            self._scheduler.collector.record_rtt(
                                max(1e-6, time.monotonic() - request_started)
                            )
                    if offset + len(data) > chunk.end_byte + 1:
                        raise HTTPError(
                            f"Chunk {chunk.index}: server sent more bytes than the requested range",
                            status_code=206,
                            url=target_url,
                            is_retryable=False,
                        )
                    await self._throttle(len(data))
                    # The digest is computed on the event loop: hashing is CPU-bound
                    # but fast relative to the network, and keeping it here means the
                    # bytes are hashed in arrival order without a second queue.
                    hasher.update(data)
                    if validator is not None:
                        try:
                            # Raises SubBlockCorruptedError the moment a bad
                            # sub-block completes, so the rest of the chunk is
                            # never transferred.
                            validator.update(data)
                        except SubBlockCorruptedError:
                            # The verified bytes ahead of the bad block are what
                            # make the retry cheap, but they are only useful if
                            # they are actually on disk. They may still be sitting
                            # in the coalescing buffer, so flush before unwinding;
                            # otherwise the retry would resume from an offset whose
                            # bytes were never written and fail the re-digest.
                            buffer.append(data)
                            await self._write(span, writer, buffer_start, b"".join(buffer))
                            raise
                    buffer.append(data)
                    buffered += len(data)
                    offset += len(data)
                    if buffered >= flush_threshold:
                        await self._write(span, writer, buffer_start, b"".join(buffer))
                        buffer.clear()
                        buffer_start = offset
                        buffered = 0
                    self._in_flight[chunk.index] = offset - chunk.start_byte
                    self._emit_progress()

                if buffered:
                    await self._write(span, writer, buffer_start, b"".join(buffer))
        except httpx.HTTPError as err:
            raise transport_error(err, target_url) from err

        received = offset - chunk.start_byte
        if received != chunk.size:
            raise NetworkError(
                f"Chunk {chunk.index} truncated: received {received} of {chunk.size} bytes",
                url=target_url,
            )

        if validator is not None:
            # Verifies the trailing partial sub-block; every full one was already
            # checked as it completed.
            validator.finalize()

        if resume_at:
            # The streaming hasher only saw the tail, so the whole-chunk digest is
            # recomputed from disk. This costs one chunk-sized read, and only on a
            # retry that localization already made cheaper than a full re-fetch.
            digest = await asyncio.to_thread(
                self._digest_chunk_from_disk, writer, chunk, algorithm
            )
        else:
            digest = hasher.hexdigest()
        if chunk.expected_hash and not constant_time_compare(digest, chunk.expected_hash):
            raise ChunkHashMismatchError(
                f"Chunk {chunk.index} failed hash verification",
                chunk_index=chunk.index,
                expected_hash=chunk.expected_hash,
                computed_hash=digest,
                start_byte=chunk.start_byte,
                end_byte=chunk.end_byte,
            )
        return digest

    @staticmethod
    async def _write(span: Span, writer: SparseFileWriter, offset: int, data: bytes) -> None:
        """Write in a thread, under a span that includes the wait for one."""
        attributes = {"reliadl.write.offset": offset, "reliadl.write.bytes": len(data)}
        with span.child("storage.write", attributes):
            await asyncio.to_thread(writer.write_at, offset, data)

    def _build_validator(
        self, chunk: ChunkState, resume_at: int
    ) -> Optional[SubBlockStreamValidator]:
        """
        Build a sub-block validator for this chunk, if the manifest supplies one.

        Returns None when no per-sub-block digests are known, in which case the
        chunk is verifiable only as a whole and a failure costs the entire range.
        """
        digests = self._sub_blocks.get(chunk.index)
        if not digests:
            return None
        skip = resume_at // self._sub_block_size
        return SubBlockStreamValidator(
            chunk_index=chunk.index,
            expected_sub_blocks=digests[skip:],
            sub_block_size=self._sub_block_size,
        )

    @staticmethod
    def _digest_chunk_from_disk(
        writer: SparseFileWriter, chunk: ChunkState, algorithm: str
    ) -> str:
        """Re-hash a chunk's full byte range from the part file."""
        hasher = StreamingHashVerifier(algorithm)
        remaining = chunk.size
        offset = chunk.start_byte
        while remaining > 0:
            span = min(_REVALIDATE_READ_SIZE, remaining)
            hasher.update(writer.read_at(offset, span))
            offset += span
            remaining -= span
        return hasher.hexdigest()

    async def _finalize(
        self,
        state: DownloadState,
        state_path: Path,
        writer: SparseFileWriter,
    ) -> DownloadResult:
        await settle_in_thread(self._sync_and_close, writer)
        # The last line of defence, whatever produced the plan: without an
        # expected hash nothing below would notice a missing range.
        if not _is_complete(state):
            state.status = DownloadStatus.FAILED
            self._try_save_state(state, state_path)
            raise ReliaDLError(
                "Fetched chunks do not cover the file exactly, so it was not saved; "
                f"complete it with: {resume_command(state_path)}"
            )
        part_path = writer.target_path
        output = Path(state.target_path)

        file_hash = ""
        verified = False
        if self._config.verify_on_complete or state.expected_file_hash:
            state.status = DownloadStatus.VERIFYING
            try:
                file_hash = await asyncio.to_thread(compute_file_hash, part_path, state.hash_algorithm)
            except (OSError, StorageError) as err:
                problem = f"Could not hash {part_path}: {err}"
                raise self._keep_for_resume(state, state_path, part_path, problem, err) from err
            if state.expected_file_hash:
                if not constant_time_compare(file_hash, state.expected_file_hash):
                    state.status = DownloadStatus.FAILED
                    self._try_save_state(state, state_path)
                    raise FileHashMismatchError(
                        f"Downloaded file hash {file_hash} does not match expected {state.expected_file_hash}",
                        context={"path": str(part_path)},
                    )
                verified = True

        try:
            os.replace(part_path, output)
        except OSError as err:
            problem = f"Could not move the finished download to {output}: {err}"
            raise self._keep_for_resume(state, state_path, part_path, problem, err) from err
        self._remove_state(state_path)
        state.status = DownloadStatus.COMPLETE
        self._emit_progress(force=True)

        elapsed = time.monotonic() - self._started_at
        fetched = state.file_size - self._resumed_bytes
        logger.info("download.complete", path=str(output), size=state.file_size, seconds=round(elapsed, 3))
        return DownloadResult(
            output_path=output,
            file_hash=file_hash,
            is_verified=verified,
            file_size=state.file_size,
            total_chunks=state.total_chunks,
            chunks_retried=sum(1 for c in state.chunks if c.retries),
            total_bytes_downloaded=fetched,
            elapsed_seconds=elapsed,
            average_speed_bps=fetched / elapsed if elapsed > 0 else 0.0,
            download_id=state.download_id,
        )

    def _keep_for_resume(
        self, state: DownloadState, state_path: Path, part_path: Path, problem: str, cause: Exception
    ) -> StorageError:
        """
        Every byte is in and synced, but the session cannot finish: claim it all.

        Returns:
            The error to raise, which says how to finish without fetching again.
        """
        state.status = DownloadStatus.FAILED
        unsaved = self._try_save_state(state, state_path)
        resume = resume_command(state_path)
        advice = (
            f"The state could not be updated ({unsaved.message}), so this may download some "
            f"chunks again: {resume}"
            if unsaved
            else f"Finish it with: {resume}"
        )
        return StorageError(
            f"{problem}. The finished data is kept in {part_path}. {advice}",
            path=str(part_path),
            cause=cause,
        )

    # ── Helpers ────────────────────────────────────────────────────────────

    def _remove_state(self, state_path: Path) -> None:
        self._state_manager.delete(state_path)
        try:
            state_path.parent.rmdir()  # only succeeds when no other session uses it
        except FileNotFoundError:
            pass  # a single stream usually has no earlier session to clean up
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return  # holds this session's lock file, or another session's files
            logger.debug("download.cleanup_state_dir_failed", path=str(state_path.parent), error=str(exc))

    def _build_client(self) -> httpx.AsyncClient:
        cfg = self._config
        return httpx.AsyncClient(
            transport=self._transport,
            http2=cfg.http2 and importlib.util.find_spec("h2") is not None,
            verify=cfg.verify_ssl,
            proxy=cfg.proxy_url,
            follow_redirects=True,
            max_redirects=cfg.max_redirects,
            timeout=httpx.Timeout(
                connect=cfg.connect_timeout_seconds,
                read=cfg.read_timeout_seconds,
                write=cfg.read_timeout_seconds,
                pool=None,
            ),
            limits=httpx.Limits(
                max_connections=cfg.max_parallel_workers,
                max_keepalive_connections=cfg.max_parallel_workers,
            ),
            # Content-Length and byte offsets must describe the stored bytes,
            # not a compressed encoding of them.
            headers={"User-Agent": cfg.user_agent, "Accept-Encoding": "identity"},
        )

    def _refill_queue(self, queue: "asyncio.Queue[ChunkState]", state: DownloadState) -> bool:
        """
        Plan the next batch of chunks and enqueue them.

        Returns True when at least one chunk was added. Planning is delegated to
        the scheduler, which is itself lock-guarded, so concurrent refills from
        several workers hand out disjoint ranges rather than duplicating them.
        """
        scheduler = self._scheduler
        if scheduler is None or not scheduler.adaptive_chunks:
            return False
        planned = scheduler.plan_more()
        if not planned:
            return False
        for chunk in planned:
            state.chunks.append(chunk)
            queue.put_nowait(chunk)
        logger.debug(
            "download.planned",
            chunks=len(planned),
            first=planned[0].index,
            sizes=sorted({c.size for c in planned}),
        )
        return True

    async def _maybe_checkpoint(
        self,
        state: DownloadState,
        state_path: Path,
        writer: SparseFileWriter,
        *,
        force: bool = False,
    ) -> None:
        """
        Checkpoint the resume state if the chunk or time threshold has been reached.

        A checkpoint is an fsync of the output file followed by a full rewrite of
        the state JSON. Both are blocking, and the state object grows with the chunk
        count, so performing one after every chunk in every worker serializes the
        whole transfer behind disk I/O on the event loop. Instead a checkpoint runs
        at most once per ``checkpoint_interval_chunks`` completed chunks or once per
        ``checkpoint_interval_seconds``, whichever comes first, and always on
        completion or interruption.

        The cost of the looser cadence is bounded and is paid only after a crash:
        chunks completed since the last checkpoint are re-downloaded on resume. No
        chunk is ever recorded as complete before its bytes are durable, so the
        state file never over-claims.
        """
        self._chunks_since_checkpoint += 1
        now = time.monotonic()
        due = (
            force
            or self._chunks_since_checkpoint >= max(1, self._config.checkpoint_interval_chunks)
            or (now - self._last_checkpoint_at) >= self._config.checkpoint_interval_seconds
        )
        if not due:
            return

        async with self._checkpoint_lock:
            # Re-check under the lock: another worker may have just checkpointed,
            # in which case this one has nothing left to record.
            if not force and self._chunks_since_checkpoint == 0:
                return
            self._chunks_since_checkpoint = 0
            self._last_checkpoint_at = time.monotonic()
            # Never abandoned: a save that outlived the session could bring back a
            # state file that was removed, or overwrite that of the next session.
            # What the save will claim is copied before the fsync starts: a chunk
            # finishing during it may not be on disk, so it waits for the next one.
            claimed = replace(state, chunks=[copy.copy(c) for c in state.chunks])
            await settle_in_thread(self._checkpoint_sync, claimed, state_path, writer)

    def _checkpoint_sync(
        self,
        claimed: DownloadState,
        state_path: Path,
        writer: SparseFileWriter,
    ) -> None:
        """Blocking half of a checkpoint; always called through a worker thread."""
        if self._sync_failed:
            return  # the session is failing; see _wind_down for what it may claim
        try:
            writer.sync()
        except StorageError:
            self._sync_failed = True
            raise
        self._durable = {c.index for c in claimed.completed_chunks}
        self._save_state(claimed, state_path)

    def _save_state(self, state: DownloadState, state_path: Path) -> None:
        """Save, remembering how it went for whoever reports the end of the session."""
        try:
            self._state_manager.save(state, state_path)
        except (StorageError, OSError) as err:
            self.save_failure = err if isinstance(err, StorageError) else StorageError(
                f"Could not save {state_path}: {err}", path=str(state_path), cause=err
            )
            raise
        self.state_saved, self.save_failure = True, None

    def _try_save_state(self, state: DownloadState, state_path: Path) -> Optional[StorageError]:
        """Save where something else is already being reported: log a failure, do not raise it."""
        try:
            self._save_state(state, state_path)
        except (StorageError, OSError) as err:
            logger.error("download.save_failed", state_file=str(state_path), error=str(err))
            return self.save_failure
        return None

    async def _wind_down(
        self,
        workers: list[asyncio.Task[None]],
        state: DownloadState,
        state_path: Path,
        writer: SparseFileWriter,
        status: DownloadStatus = DownloadStatus.CANCELLED,
    ) -> Optional[StorageError]:
        """
        Stop the workers, then close the file and save the state for a resume.

        Writes that the cancelled workers left running in threads are waited for
        by ``writer.close()``; those not yet started fail on the closed writer.

        A failed fsync or state save is logged, not raised, so that whatever ended
        the session is what gets reported. After a failed fsync the state claims
        only what an earlier one confirmed.

        Returns:
            Why the state was not saved, for a caller with nothing else to report.
        """
        for worker in workers:
            worker.cancel()
        # Logged before anything below can fail or be cancelled and take their place.
        for outcome in await asyncio.gather(*workers, return_exceptions=True):
            if isinstance(outcome, Exception) and not isinstance(outcome, DownloadCancelledError):
                logger.error("download.worker_failed", error=str(outcome), kind=type(outcome).__name__)
        for chunk in state.chunks:
            if chunk.status in (ChunkStatus.IN_PROGRESS, ChunkStatus.DOWNLOADING, ChunkStatus.FAILED):
                chunk.status = ChunkStatus.PENDING
        state.status = status
        try:
            await asyncio.to_thread(self._sync_and_close, writer)
        except StorageError as err:
            self._sync_failed = True
            logger.error("download.sync_failed", path=str(writer.target_path), error=str(err))
        # An fsync that succeeds after one that failed proves nothing: the error
        # is reported once and the unwritten pages may already have been dropped.
        if self._sync_failed:
            for chunk in state.chunks:
                if chunk.status.is_successful and chunk.index not in self._durable:
                    self._reset_chunk(chunk)
        unsaved = await asyncio.to_thread(self._try_save_state, state, state_path)
        if unsaved:
            return unsaved
        logger.info("download.checkpoint", state_file=str(state_path), status=status.value)
        return None

    @staticmethod
    def _sync_and_close(writer: SparseFileWriter) -> None:
        try:
            writer.sync()  # unlike close(), reports a failure
        finally:
            writer.close()

    def _revalidate_chunks(self, state: DownloadState, writer: SparseFileWriter) -> None:
        """Re-hash chunks the state file calls complete; only matching ones are kept."""
        for chunk in state.chunks:
            if not chunk.status.is_successful:
                continue
            if not chunk.computed_hash:
                self._reset_chunk(chunk)
                continue
            hasher = StreamingHashVerifier(state.hash_algorithm)
            for offset in range(chunk.start_byte, chunk.end_byte + 1, _REVALIDATE_READ_SIZE):
                hasher.update(writer.read_at(offset, min(_REVALIDATE_READ_SIZE, chunk.end_byte + 1 - offset)))
            if not hasher.verify(chunk.computed_hash):
                logger.warning("chunk.revalidation_failed", chunk=chunk.index)
                self._reset_chunk(chunk)

    @staticmethod
    def _reset_chunk(chunk: ChunkState) -> None:
        if chunk.status == ChunkStatus.ABANDONED:
            chunk.retries = 0
        chunk.status = ChunkStatus.PENDING
        chunk.hash_verified = False
        chunk.computed_hash = None

    def _backoff_delay(self, attempt: int, err: ReliaDLError) -> float:
        cfg = self._config
        delay = min(
            cfg.retry_max_delay_seconds,
            cfg.retry_base_delay_seconds * cfg.retry_backoff_factor ** max(0, attempt - 1),
        )
        delay += random.uniform(0.0, cfg.retry_jitter_factor * delay)
        retry_after = getattr(err, "retry_after", None)
        if retry_after is not None:
            delay = max(delay, min(float(retry_after), cfg.retry_max_delay_seconds))
        return delay

    async def _throttle(self, amount: int) -> None:
        if self._limiter is None:
            return
        # A single read can exceed the bucket when the rate is very low.
        step = max(1, int(self._limiter.capacity_bytes))
        while amount > 0:
            take = min(step, amount)
            await self._limiter.acquire(take)
            amount -= take

    def _reset_progress(self) -> None:
        self._started_at = time.monotonic()
        self.state_saved, self.save_failure = False, None
        # A new bucket, and an empty one: the limit holds over the whole transfer,
        # so nothing is saved up before it starts or while the engine is idle.
        rate = self._config.max_bandwidth_bytes_per_sec
        self._limiter = TokenBucketRateLimiter(float(rate), start_full=False) if rate > 0 else None
        self._chunks_since_checkpoint = 0
        self._last_checkpoint_at = time.monotonic()
        self._failed_mirrors = {}
        self._verified_prefix = {}
        self._total_bytes = 0
        self._completed_bytes = 0
        self._resumed_bytes = 0
        self._in_flight = {}
        self._active_workers = 0
        self._last_emit = 0.0
        self._last_emit_bytes = 0
        self._state = None
        self._download_id = ""
        self._stream_status = None

    def _emit_progress(self, force: bool = False) -> None:
        if self._progress_callback is None:
            return
        if self._stream_status is not None:
            statuses = [self._stream_status]
        elif self._state is not None:
            statuses = [c.status for c in self._state.chunks]
        else:
            return
        now = time.monotonic()
        if not force and now - self._last_emit < self._config.progress_update_interval_seconds:
            return

        downloaded = self._completed_bytes + sum(self._in_flight.values())
        elapsed = now - self._started_at
        interval = now - self._last_emit if self._last_emit else elapsed
        fetched = downloaded - self._resumed_bytes
        current_speed = (downloaded - self._last_emit_bytes) / interval if self._last_emit and interval > 0 else (
            fetched / elapsed if elapsed > 0 else 0.0
        )
        average_speed = fetched / elapsed if elapsed > 0 else 0.0
        total = self._total_bytes
        percentage: Optional[float] = None
        eta: Optional[float] = None
        if total is not None:
            percentage = 100.0 * downloaded / total if total else 100.0
            eta = (total - downloaded) / average_speed if average_speed > 0 else None
        self._last_emit = now
        self._last_emit_bytes = downloaded

        self._progress_callback(
            ProgressReport(
                download_id=self._download_id,
                timestamp=datetime.now(timezone.utc),
                total_bytes=total,
                downloaded_bytes=downloaded,
                percentage=percentage,
                total_chunks=len(statuses),
                chunks_complete=sum(1 for s in statuses if s.is_successful),
                chunks_in_progress=statuses.count(ChunkStatus.IN_PROGRESS),
                chunks_failed=statuses.count(ChunkStatus.FAILED) + statuses.count(ChunkStatus.ABANDONED),
                chunks_pending=statuses.count(ChunkStatus.PENDING),
                chunk_map="".join(map(_CHUNK_MARKS.__getitem__, statuses)),
                # A retry gives bytes back, which is not a negative speed.
                current_speed_bps=max(0.0, current_speed),
                average_speed_bps=average_speed,
                elapsed_seconds=elapsed,
                estimated_remaining_seconds=eta,
                active_workers=self._active_workers,
            )
        )
