"""
The ``reliadl resume`` command that messages print must survive being pasted.

Each printed command is handed to the platform's own shell, with ``reliadl``
swapped for a program that reports the arguments it was given.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import time
import unittest

from reliadl.download_engine import DownloadEngine, plan_chunks
from reliadl.exceptions import DownloadCancelledError, ReliaDLError, StorageError
from reliadl.models import DownloadState
from reliadl.sparse_writer import SparseFileWriter
from reliadl.state_manager import StateManager
from tests.unit.test_cli_sessions import SessionTestBase, run_cli, save_session
from tests.unit.test_download_engine import DownloadEngineTestBase, _config
from tests.unit.test_failure_reporting import rename_refused

MB = 1024 * 1024


def pasted_arguments(message: str) -> list[str]:
    """The arguments a shell passes on for the command at the end of ``message``."""
    command = message[message.index("reliadl resume") :].splitlines()[0]
    join = subprocess.list2cmdline if os.name == "nt" else shlex.join
    probe = join([sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"])
    run = subprocess.run(
        probe + command[len("reliadl") :], shell=True, capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(run.stdout)


class TestPrintedByTheEngine(DownloadEngineTestBase):
    def setUp(self) -> None:
        super().setUp()
        directory = self.tmp / "with space"
        directory.mkdir()
        self.output = directory / "out file.bin"

    def assert_names_the_state_file(self, message: str) -> None:
        self.assertEqual(
            pasted_arguments(message), ["resume", "--state-file", str(self.state_path.resolve())]
        )

    async def test_after_an_interruption(self) -> None:
        self.server.gate_from = MB
        engine = DownloadEngine(_config())
        task = asyncio.create_task(engine.download(self.server.url, self.output))
        deadline = time.monotonic() + 10
        while not self.state_path.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        engine.request_shutdown()
        with self.assertRaises(DownloadCancelledError) as caught:
            await asyncio.wait_for(task, 10)
        self.assert_names_the_state_file(caught.exception.message)

    async def test_when_the_chunks_do_not_cover_the_file(self) -> None:
        state = DownloadState(
            download_id="x",
            url=self.server.url,
            target_path=str(self.output),
            file_size=2 * MB,
            chunk_size=MB,
            chunks=plan_chunks(MB, MB),
        )
        writer = SparseFileWriter(self.output.with_name("out.part"), 2 * MB)
        with self.assertRaises(ReliaDLError) as caught:
            await DownloadEngine(_config())._finalize(state, self.state_path.resolve(), writer)
        self.assert_names_the_state_file(caught.exception.message)

    async def test_when_the_finished_file_cannot_be_moved(self) -> None:
        with rename_refused(self.output), self.assertRaises(StorageError) as caught:
            await DownloadEngine(_config()).download(self.server.url, self.output)
        self.assert_names_the_state_file(caught.exception.message)


class TestPrintedByStatus(SessionTestBase):
    def test_status(self) -> None:
        directory = self.tmp / "with space"
        directory.mkdir()
        output = directory / "out file.bin"
        save_session(output)
        code, out = run_cli("status", str(output))
        self.assertEqual(code, 0, out)
        expected = str(StateManager().get_state_path(output))
        self.assertEqual(pasted_arguments(out), ["resume", "--state-file", expected])


if __name__ == "__main__":
    unittest.main()
