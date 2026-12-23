"""
Terminal progress for a running download.

On a capable terminal a Rich live region shows the bar, speed, ETA, active
workers and a matrix of chunk states. Anywhere else (pipes, log files,
``TERM=dumb``) a plain line is written now and then, with no control characters.

``update`` is called on the engine's event loop, so it redraws at a bounded rate,
and nothing in here may let a display problem stop a download.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import replace
from functools import partial
from typing import IO, Any, Callable, Mapping, Optional

import structlog

from reliadl.config import format_size
from reliadl.models import ProgressReport

Clock = Callable[[], float]

_PLAIN_INTERVAL = 5.0
_LIVE_INTERVAL = 0.1
# Longer than the gaps of a slow but moving transfer between two reports.
_STALL_SECONDS = 3.0
_MATRIX_MAX_COLUMNS = 64
_MATRIX_ROWS = 4
# Which status a cell shows when it stands for several chunks: a failure must not
# be averaged away, then activity. A cell is complete only if all its chunks are.
_GLYPHS = {"#": "█", ">": "▓", ".": "·", "x": "✗", "-": "▒"}


def _describe(report: ProgressReport) -> list[str]:
    """The text fields; nothing is derived from a size the server never gave."""
    speed = f"{format_size(int(report.current_speed_bps))}/s"
    elapsed = f"elapsed {report.elapsed_seconds:.0f}s"
    if report.total_bytes is None or report.percentage is None:
        return [f"{format_size(report.downloaded_bytes)} (size unknown)", speed, elapsed]
    done = report.downloaded_bytes >= report.total_bytes
    fields = [
        f"{report.percentage:.2f}%" if done else f"{report.percentage:.1f}%",
        f"{format_size(report.downloaded_bytes)} / {format_size(report.total_bytes)}",
    ]
    if done:  # the speed of the last instant means nothing once everything is in
        fields.append(f"avg {format_size(int(report.average_speed_bps))}/s")
    else:
        eta = report.estimated_remaining_seconds
        fields += [speed, f"ETA {f'{eta:.0f}s' if eta is not None else '--'}"]
    fields.append(elapsed)
    if report.total_chunks > 1:
        fields.append(f"chunks {report.chunks_complete}/{report.total_chunks}")
    return fields


def chunk_matrix(chunk_map: str, *, width: int, max_rows: int) -> tuple[list[str], int]:
    """
    Lay out one status character per chunk, merging neighbours to fit.

    Returns:
        At most ``max_rows`` rows of at most ``width`` cells, and how many chunks
        each cell stands for (the last one may stand for fewer).
    """
    per_cell = max(1, -(-len(chunk_map) // (width * max_rows)))
    cells = []
    for start in range(0, len(chunk_map), per_cell):
        group = chunk_map[start:start + per_cell]
        if "x" in group:
            cells.append("x")
        elif ">" in group:
            cells.append(">")
        elif "#" not in group:
            cells.append(".")
        else:
            cells.append("-" if "." in group else "#")
    joined = "".join(cells)
    return [joined[i:i + width] for i in range(0, len(joined), width)], per_cell


class ProgressDisplay:
    """Base: remembers the latest report and draws it at most every ``interval``."""

    interval = 0.0

    def __init__(self, stream: IO[str], clock: Clock = time.monotonic) -> None:
        self._stream = stream
        self._clock = clock
        self._report: Optional[ProgressReport] = None
        self._drawn: Optional[ProgressReport] = None
        self._drawn_at: Optional[float] = None
        self._broken = False

    def update(self, report: ProgressReport) -> None:
        self._report = report
        now = self._clock()
        if self._drawn_at is None or now - self._drawn_at >= self.interval:
            self._drawn_at = now
            self._safely(self._draw)

    def tick(self) -> None:
        """Called between reports; only a display that stays on screen needs it."""

    def close(self) -> None:
        """Show the last report if it has not been drawn, and release the terminal."""
        if self._report is not None and self._report is not self._drawn:
            self._safely(self._draw)
        self._safely(self._release)

    def __enter__(self) -> "ProgressDisplay":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _safely(self, action: Callable[[], None]) -> None:
        if self._broken and action != self._release:
            return
        try:
            action()
        except Exception as err:  # the transfer matters more than its picture
            self._broken = True
            logging.getLogger("reliadl.progress").debug("progress display stopped: %s", err)

    def _draw(self) -> None:
        raise NotImplementedError

    def _release(self) -> None:
        pass


class PlainProgress(ProgressDisplay):
    """One line per report, rarely: readable in a log file."""

    interval = _PLAIN_INTERVAL

    def _draw(self) -> None:
        assert self._report is not None
        self._stream.write(f"progress: {'  '.join(_describe(self._report))}\n")
        self._stream.flush()
        self._drawn = self._report


class LiveProgress(ProgressDisplay):
    """A Rich live region, started at the first report and left on screen."""

    interval = _LIVE_INTERVAL

    def __init__(
        self,
        stream: IO[str],
        clock: Clock = time.monotonic,
        environ: Optional[Mapping[str, str]] = None,
        width: Optional[int] = None,
    ) -> None:
        super().__init__(stream, clock)
        self._environ = os.environ if environ is None else environ
        self._width = width
        self._live: Any = None
        self._console: Any = None
        self._restore: list[Callable[[], Any]] = []
        self._received: Optional[int] = None
        self._received_at = 0.0
        self._shown_stalled = False

    def update(self, report: ProgressReport) -> None:
        if report.downloaded_bytes != self._received:
            self._received = report.downloaded_bytes
            self._received_at = self._clock()
        super().update(report)

    def tick(self) -> None:
        """
        Redraw if the transfer has stalled since the last drawing.

        Reports are driven by arriving data, so a stall sends none and the last
        speed and ETA would stay on screen. Call this now and then.
        """
        if self._live is not None and not self._shown_stalled and self._stalled():
            self._safely(self._draw)

    def _stalled(self) -> bool:
        report = self._report
        if report is None or report.downloaded_bytes == report.total_bytes:
            return False
        return self._clock() - self._received_at >= _STALL_SECONDS

    def _draw(self) -> None:
        if self._live is None:
            self._start()
        self._drawn = self._report
        self._shown_stalled = self._stalled()
        self._live.refresh()

    def _start(self) -> None:
        from rich.console import Console
        from rich.live import Live

        console = Console(
            file=self._stream,
            width=self._width,
            # The caller has checked for a terminal; do not let variables meant
            # for colour decide otherwise.
            force_terminal=True,
            force_interactive=True,
            no_color=bool(self._environ.get("NO_COLOR")),
            _environ=self._environ,
        )
        self._console = console  # Live renders once while it is being built
        live = Live(
            console=console,
            auto_refresh=False,  # no render thread: reports drive the redraws
            redirect_stdout=False,
            redirect_stderr=False,
            get_renderable=self._render,
        )
        self._live = live
        live.start()
        self._redirect_output(console)

    def _redirect_output(self, console: Any) -> None:
        """
        Send anything else aimed at this terminal above the live region.

        ``print`` looks ``sys.stdout`` up each time, but log handlers and
        structlog's default logger hold the original stream, so each is pointed
        at the proxy and back. Output redirected to a file is left alone.
        """
        from rich.file_proxy import FileProxy

        proxies: dict[IO[str], Any] = {}
        for name in ("stdout", "stderr"):
            original = getattr(sys, name)
            if original.isatty():
                proxies[original] = FileProxy(console, original)
                setattr(sys, name, proxies[original])
                self._restore.append(partial(setattr, sys, name, original))
        if not proxies:
            return
        self._restore.extend(proxy.flush for proxy in proxies.values())

        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream in proxies:
                original = handler.setStream(proxies[handler.stream])
                # Not setStream: it flushes first, and a failing flush would
                # leave the handler on the proxy.
                self._restore.append(partial(setattr, handler, "stream", original))

        # structlog's default logger prints to the stdout it saw at import time.
        configured = structlog.is_configured()
        factory = structlog.get_config()["logger_factory"]
        stdout = sys.__stdout__
        if isinstance(factory, structlog.PrintLoggerFactory) and stdout is not None and stdout.isatty():
            structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stdout))
            if configured:
                self._restore.append(lambda: structlog.configure(logger_factory=factory))
            else:
                self._restore.append(structlog.reset_defaults)

    def _render(self) -> Any:
        from rich.console import Group
        from rich.padding import Padding
        from rich.progress_bar import ProgressBar
        from rich.text import Text

        report = self._report
        assert report is not None
        parts: list[Any] = []
        if report.total_bytes is not None:
            bar = ProgressBar(total=report.total_bytes or 1, completed=report.downloaded_bytes)
            parts.append(Padding(bar, 0))  # a bare bar does not end its line
        fields = [f"workers {report.active_workers}"]
        if self._stalled():
            report = replace(report, current_speed_bps=0.0, estimated_remaining_seconds=None)
            fields.append("stalled")
        parts.append(Text("  ".join([*_describe(report), *fields])))
        if report.total_bytes is not None and report.total_chunks > 1 and report.chunk_map:
            columns = max(8, min(_MATRIX_MAX_COLUMNS, self._console.width - 1))
            rows, per_cell = chunk_matrix(report.chunk_map, width=columns, max_rows=_MATRIX_ROWS)
            glyphs = self._glyphs()
            styles = {"#": "green", ">": "yellow", ".": "dim", "x": "bold red", "-": "cyan"}
            for row in rows:
                line = Text()
                for cell in row:
                    line.append(glyphs[cell], style=styles[cell])
                parts.append(line)
            legend = [f"{glyphs['#']} done", f"{glyphs['>']} active", f"{glyphs['.']} waiting"]
            legend.append(f"{glyphs['x']} failed or retrying")
            if per_cell > 1:
                legend.append(f"{glyphs['-']} partly done; 1 cell = {per_cell} chunks")
            parts.append(Text("  ".join(legend), style="dim"))
        return Group(*parts)

    def _glyphs(self) -> Mapping[str, str]:
        try:
            "".join(_GLYPHS.values()).encode(getattr(self._stream, "encoding", None) or "utf-8")
        except (UnicodeEncodeError, LookupError):  # e.g. a legacy Windows code page
            return {cell: cell for cell in _GLYPHS}
        return _GLYPHS

    def _release(self) -> None:
        # Every step is tried: one broken stream must not leave the others redirected.
        steps = [*reversed(self._restore)]
        self._restore = []
        if self._live is not None:
            live, self._live = self._live, None
            steps.append(live.stop)
        for step in steps:
            try:
                step()
            except Exception as err:
                logging.getLogger("reliadl.progress").debug("progress display cleanup: %s", err)


def create_progress_display(
    stream: Optional[IO[str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> ProgressDisplay:
    """The live display on a terminal that can redraw, plain lines otherwise."""
    stream = sys.stderr if stream is None else stream
    environ = os.environ if environ is None else environ
    if stream.isatty() and environ.get("TERM", "").lower() not in ("dumb", "unknown"):
        return LiveProgress(stream, environ=environ)
    return PlainProgress(stream)
