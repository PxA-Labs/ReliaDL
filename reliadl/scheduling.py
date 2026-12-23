"""
Scheduling seam between the download engine and the algorithm modules.

The algorithms in ``reliadl.algorithms`` were written as standalone, unit-tested
libraries with no dependency on the transfer engine. This module is the one place
that knows about both, so the engine stays readable and each policy can be turned
off independently -- which is also what makes the policies measurable, since an
ablation is just a different ``TransferScheduler`` configuration.

Two policies are offered, and both default to off:

``adaptive_chunk_sizing``
    Chunk boundaries are issued lazily by ``DynamicChunkPlanner`` from the
    measured network state instead of being fixed at ``chunk_size_bytes`` for the
    whole transfer. Boundaries must be decided *during* the transfer for this to
    mean anything, so the engine refills its queue in batches rather than planning
    the file up front.

``adaptive_mirror_routing``
    When the same payload is available from several URLs, each range request is
    routed by ``MirrorDispatcher`` (EXP3.S plus a circuit breaker) rather than
    always going to the origin.

With both off, ``TransferScheduler`` is inert: ``plan_initial`` returns the same
fixed-size partition the engine has always produced, and ``select_mirror``
returns the origin URL. That is deliberate -- the no-policy path is the control
condition every measurement is compared against, so it must not change.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Optional, Sequence
from urllib.parse import urlsplit

from reliadl.algorithms.adaptive_chunker import (
    MIN_CHUNK_SIZE,
    BLDCSController,
    DynamicChunkPlanner,
)
from reliadl.algorithms.metrics_collector import (
    NetworkMetricsCollector,
    NetworkStateSnapshot,
    TransferSample,
)
from reliadl.algorithms.mirror_bandit import (
    DispatchedRequest,
    MirrorDispatcher,
    MirrorEndpoint,
)
from reliadl.models import ChunkSpec, ChunkState

# How many chunks to plan per refill when sizing adaptively. Planning one at a
# time would consult the controller for every request, which is cheap, but it
# also means the queue is empty whenever a worker finishes; planning the whole
# file at once would defeat adaptivity entirely. A batch keeps workers fed while
# still re-reading the network state several times over a transfer.
DEFAULT_PLAN_BATCH = 8

# Floor on how many chunks must remain queued before a refill is triggered.
DEFAULT_REFILL_THRESHOLD = 2


@dataclass(frozen=True)
class MirrorSelection:
    """A routing decision, and the handle needed to report its outcome."""

    url: str
    request: Optional[DispatchedRequest] = None

    @property
    def mirror_id(self) -> Optional[str]:
        return None if self.request is None else self.request.mirror


@dataclass(frozen=True)
class SchedulingPolicy:
    """
    What a session will actually do, as opposed to what was asked for.

    ``warnings`` names every setting that was supplied but cannot apply, so no
    front end has to work that out again. Mirror URLs are left out of
    :meth:`as_dict` because signed URLs carry credentials in their query string.
    """

    adaptive_chunks: bool = False
    mirrors: tuple[str, ...] = ()  # alternatives to the origin that are routed to
    manifest: bool = False
    sub_block_repair: bool = False
    warnings: tuple[str, ...] = ()
    # A resume whose state file already plans every byte: nothing is left to size.
    layout_final: bool = False
    # The origin has no usable byte ranges: one plain GET, nothing to schedule.
    single_stream: bool = False

    @property
    def adaptive_mirrors(self) -> bool:
        return bool(self.mirrors)

    @property
    def chunk_plan(self) -> str:
        if self.single_stream:
            return "single-stream"
        if self.manifest:
            return "manifest"
        return "adaptive" if self.adaptive_chunks else "fixed"

    def describe(self) -> str:
        routing = (
            f"routed across {len(self.mirrors) + 1} endpoints" if self.mirrors else "origin only"
        )
        repair = "on" if self.sub_block_repair else "off"
        return f"chunks={self.chunk_plan}, mirrors={routing}, sub-block repair={repair}"

    def as_dict(self) -> dict:
        return {
            "chunk_plan": self.chunk_plan,
            "adaptive_mirrors": self.adaptive_mirrors,
            "endpoints": len(self.mirrors) + 1,
            "sub_block_repair": self.sub_block_repair,
        }


def alternative_mirrors(origin_url: str, mirrors: Sequence[str]) -> tuple[str, ...]:
    """The configured URLs that offer somewhere other than the origin to go."""
    return tuple(m for m in mirrors if m and m != origin_url)


def resolve_policy(
    *,
    origin_url: str,
    adaptive_chunks: bool,
    adaptive_mirrors: bool,
    mirrors: Sequence[str],
    manifest: bool = False,
    sub_block_repair: bool = False,
) -> SchedulingPolicy:
    """Reduce requested settings to the ones that can have an effect."""
    others = alternative_mirrors(origin_url, mirrors)
    warnings = []
    if adaptive_chunks and manifest:
        warnings.append(
            "Adaptive chunk sizing has no effect with a manifest: "
            "its digests fix the chunk boundaries."
        )
    if adaptive_mirrors and not others:
        warnings.append(
            "Adaptive mirror routing has no effect: no mirror other than the source URL is configured."
        )
    if others and not adaptive_mirrors:
        warnings.append(
            "Configured mirrors are ignored because adaptive mirror routing is off."
        )
    return SchedulingPolicy(
        adaptive_chunks=bool(adaptive_chunks) and not manifest,
        mirrors=others if adaptive_mirrors else (),
        manifest=manifest,
        sub_block_repair=sub_block_repair,
        warnings=tuple(warnings),
    )


def single_stream_policy(
    *,
    origin_url: str,
    adaptive_chunks: bool,
    adaptive_mirrors: bool,
    mirrors: Sequence[str],
    manifest: bool,
) -> SchedulingPolicy:
    """The policy left when the origin cannot serve byte ranges, naming what is lost."""
    warnings = [
        "The server does not offer usable byte ranges: downloading over a single connection, "
        "so worker and chunk-size settings do not apply and an interrupted download cannot be resumed."
    ]
    if adaptive_chunks:
        warnings.append("Adaptive chunk sizing has no effect on a single stream.")
    if adaptive_mirrors or alternative_mirrors(origin_url, mirrors):
        warnings.append("Configured mirrors are not used: a single stream comes from the source URL only.")
    if manifest:
        warnings.append(
            "The manifest is used only to check the size and SHA-256 of the whole file; "
            "a corrupt block cannot be located or repaired."
        )
    return SchedulingPolicy(manifest=manifest, single_stream=True, warnings=tuple(warnings))


def derive_mirror_id(url: str, index: int) -> str:
    """
    Stable identifier for a mirror URL.

    The host is used rather than the full URL so that learned weights survive a
    path or query change on the same edge, which is the distinction
    ``MirrorEndpoint`` exists to preserve. The index disambiguates two URLs on
    one host and guarantees uniqueness, which the bandit requires of its arms.
    """
    host = urlsplit(url).hostname or "origin"
    return f"{index}:{host}"


class TransferScheduler:
    """
    Owns the chunk planner, the mirror router, and the metrics they both read.

    Thread-safe: the engine's workers run on one event loop today, but the
    planner and dispatcher are themselves lock-guarded and this class is the
    shared mutable state between them, so it takes its own lock rather than
    relying on the absence of an await in any particular method.
    """

    def __init__(
        self,
        *,
        origin_url: str,
        file_size: int,
        fixed_chunk_size: int,
        adaptive_chunk_sizing: bool = False,
        adaptive_mirror_routing: bool = False,
        mirrors: Sequence[str] = (),
        hash_algorithm: str = "sha256",
        plan_batch: int = DEFAULT_PLAN_BATCH,
        workers: int = 1,
        seed: Optional[int] = None,
    ) -> None:
        self._origin_url = origin_url
        self._file_size = file_size
        self._fixed_chunk_size = fixed_chunk_size
        self._adaptive_chunks = bool(adaptive_chunk_sizing)
        self._plan_batch = max(1, plan_batch)
        self._workers = max(1, workers)
        self._lock = threading.RLock()

        # The collector is always created: the mirror router and the chunk sizer
        # read the same estimates, and recording samples is cheap enough that
        # doing it unconditionally keeps one code path in the engine.
        self._collector = NetworkMetricsCollector()

        self._planner: Optional[DynamicChunkPlanner] = None
        if self._adaptive_chunks:
            self._planner = DynamicChunkPlanner(
                file_size=file_size,
                controller=BLDCSController(default_chunk_size=fixed_chunk_size),
            )

        self._dispatcher: Optional[MirrorDispatcher] = None
        urls = [origin_url, *alternative_mirrors(origin_url, mirrors)]
        # Routing needs somewhere to route to. With a single endpoint the bandit
        # would degenerate harmlessly, but the circuit breaker would not: it
        # exists to divert traffic away from an unhealthy mirror, and with no
        # alternative it diverts the transfer into a stall instead. A pool of one
        # is therefore served directly, which still records every metric because
        # those come from the collector rather than the dispatcher.
        if adaptive_mirror_routing and len(urls) > 1:
            endpoints = [
                MirrorEndpoint(mirror_id=derive_mirror_id(url, i), url=url)
                for i, url in enumerate(urls)
            ]
            self._dispatcher = MirrorDispatcher(endpoints=endpoints, seed=seed)
        self._routing_requested = bool(adaptive_mirror_routing)
        self._single_mirror = len(urls) <= 1

    # ---------------------------------------------------------------- state

    @property
    def adaptive_chunks(self) -> bool:
        return self._adaptive_chunks

    @property
    def dispatcher(self) -> Optional[MirrorDispatcher]:
        return self._dispatcher

    @property
    def collector(self) -> NetworkMetricsCollector:
        return self._collector

    def snapshot(self) -> NetworkStateSnapshot:
        return self._collector.snapshot()

    # ---------------------------------------------------------------- chunks

    def plan_initial(self) -> list[ChunkState]:
        """
        Produce the first batch of chunks for a fresh transfer.

        With adaptive sizing off this is the whole file, matching the engine's
        historical behaviour exactly. With it on this is one batch; the engine
        calls :meth:`plan_more` as the queue drains.
        """
        if not self._adaptive_chunks:
            return _fixed_partition(self._file_size, self._fixed_chunk_size)
        return self.plan_more(self._plan_batch)

    def plan_more(self, count: Optional[int] = None) -> list[ChunkState]:
        """
        Issue up to ``count`` further chunks from the current network state.

        Returns an empty list once the file is fully covered. Each call re-reads
        the smoothed network state, so a transfer that speeds up or starts losing
        chunks changes the boundaries it plans from that point on.
        """
        if not self._adaptive_chunks or self._planner is None:
            return []
        wanted = self._plan_batch if count is None else max(1, count)
        state = self._collector.snapshot()
        # Until the estimators are primed there is nothing to adapt to, so the
        # planner is handed None and falls back to the configured default rather
        # than sizing from a half-formed estimate.
        effective = state if state.is_primed else None

        planned: list[ChunkState] = []
        with self._lock:
            for _ in range(wanted):
                spec = self._planner.next_chunk(effective)
                if spec is None:
                    break
                spec = self._apply_concurrency_floor(spec)
                planned.append(
                    ChunkState(
                        index=spec.index,
                        start_byte=spec.start_byte,
                        end_byte=spec.end_byte,
                    )
                )
        return planned

    def _apply_concurrency_floor(self, spec: ChunkSpec) -> ChunkSpec:
        """
        Shrink a chunk that would starve the worker pool.

        The BL-DCS cost model, `tau*mu/S + p_seg*S/MSS`, describes a single
        sequential stream: it trades per-request overhead against bytes lost to a
        failed request, and concludes that a clean fast path should use very large
        chunks. Nothing in it mentions concurrency.

        That omission dominates in practice. Aggregate throughput here is
        (workers in flight) x (per-connection rate), so a chunk large enough that
        fewer than `workers` of them remain leaves workers idle, and the
        parallelism lost costs far more than the request overhead saved. Measured
        on a clean bandwidth-capped origin, the unconstrained controller grew
        chunks to 32 MB, left 9 chunks for 4 workers, and ran at 30 MB/s against
        50 MB/s for fixed 4 MB chunks -- and on a mirror that degraded
        mid-transfer, a single 32 MB chunk landing on the slow side took the
        transfer to 3.6 MB/s against 8.6.

        So the planner caps the chunk at `remaining / workers`: never larger than
        the share each worker would need for all of them to stay busy. The cap
        only ever shrinks a chunk, so the loss-driven lower bound the controller
        computes is untouched -- this constrains the solution, it does not replace
        the model.
        """
        if self._planner is None:
            return spec
        # remaining *including* this chunk, since it has already been issued
        remaining = self._planner.remaining_bytes + spec.size
        ceiling = max(MIN_CHUNK_SIZE, remaining // self._workers)
        if spec.size <= ceiling:
            return spec
        shrunk = ChunkSpec(
            index=spec.index,
            start_byte=spec.start_byte,
            end_byte=spec.start_byte + ceiling - 1,
        )
        # Rewind the planner so the bytes this chunk gave up are planned next,
        # rather than silently dropped out of the partition.
        self._planner.rewind_to(shrunk.end_byte + 1, spec.index + 1)
        return shrunk

    def advance_to(self, offset: int, next_index: int) -> None:
        """
        Start planning where an earlier session's partition ends.

        Resume must not re-plan bytes the state file already describes. The
        cursor is set exactly rather than replayed: the earlier boundaries were
        chosen from measurements that are gone, so a replay would overshoot them
        and leave a hole in the file.
        """
        if self._planner is None:
            return
        with self._lock:
            self._planner = DynamicChunkPlanner(
                file_size=self._file_size,
                controller=self._planner.controller,
                start_offset=offset,
                start_index=next_index,
            )

    @property
    def planning_exhausted(self) -> bool:
        if not self._adaptive_chunks or self._planner is None:
            return True
        return self._planner.is_exhausted

    # ---------------------------------------------------------------- mirrors

    def select_mirror(self, exclude: Sequence[str] = ()) -> Optional[MirrorSelection]:
        """
        Choose where to send the next range request.

        Returns the origin when routing is disabled. When routing is enabled,
        returns None if every mirror is currently in breaker cooldown -- a wait
        condition, not a failure; the caller should sleep for
        ``seconds_until_retry`` and ask again.
        """
        if self._dispatcher is None:
            return MirrorSelection(url=self._origin_url)
        request = self._dispatcher.dispatch(exclude=exclude)
        if request is None:
            return None
        return MirrorSelection(url=self._dispatcher.url_for(request.mirror), request=request)

    @property
    def seconds_until_retry(self) -> float:
        return 0.0 if self._dispatcher is None else self._dispatcher.seconds_until_retry

    # ---------------------------------------------------------------- outcomes

    def record_success(
        self,
        selection: Optional[MirrorSelection],
        *,
        bytes_transferred: int,
        duration_seconds: float,
        rtt_seconds: Optional[float] = None,
    ) -> None:
        """Score a completed range request for both the sizer and the router."""
        if duration_seconds > 0 and bytes_transferred > 0:
            self._collector.record_transfer(
                TransferSample(
                    bytes_transferred=bytes_transferred,
                    duration_seconds=duration_seconds,
                    success=True,
                )
            )
        if rtt_seconds is not None and rtt_seconds > 0:
            self._collector.record_rtt(rtt_seconds)
        if self._dispatcher is not None and selection is not None and selection.request is not None:
            self._dispatcher.complete(
                selection.request,
                bytes_transferred=bytes_transferred,
                duration_seconds=duration_seconds,
            )

    def record_failure(self, selection: Optional[MirrorSelection]) -> None:
        """
        Score a failed range request.

        A failure feeds the chunk sizer too, not only the router: the drop
        probability it reads is exactly this ratio, and it is what shrinks the
        chunk when a path starts losing requests.
        """
        self._collector.record_failure()
        if self._dispatcher is not None and selection is not None and selection.request is not None:
            self._dispatcher.fail(selection.request)

    def abandon(self, selection: Optional[MirrorSelection]) -> None:
        """Retire an in-flight request that was cancelled rather than failed."""
        if self._dispatcher is not None and selection is not None and selection.request is not None:
            self._dispatcher.abandon(selection.request)

    def stats(self) -> dict:
        state = self._collector.snapshot()
        out: dict = {
            "adaptive_chunks": self._adaptive_chunks,
            "adaptive_mirrors": self._dispatcher is not None,
            "routing_requested": self._routing_requested,
            "single_mirror_pool": self._single_mirror,
            "rtt_seconds": state.rtt_seconds,
            "throughput_bps": state.throughput_bps,
            "drop_probability": state.drop_probability,
            "samples": state.samples,
            "failures": state.failures,
        }
        if self._dispatcher is not None:
            out["mirrors"] = self._dispatcher.stats()
        return out


def _fixed_partition(file_size: int, chunk_size: int) -> list[ChunkState]:
    """Equal-sized partition; the engine's behaviour when no policy is enabled."""
    if file_size <= 0:
        return []
    size = max(1, chunk_size)
    return [
        ChunkState(
            index=index,
            start_byte=start,
            end_byte=min(start + size, file_size) - 1,
        )
        for index, start in enumerate(range(0, file_size, size))
    ]
