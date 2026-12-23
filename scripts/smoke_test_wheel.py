#!/usr/bin/env python3
"""
Install a ReliaDL wheel the way a user would and prove that it downloads.

Tests run against the source tree, so they cannot see a packaging mistake: a
missing dependency, an unshipped data file or a broken console script. This
installs the wheel into a fresh virtual environment outside the checkout and
exercises it there, finishing with a ranged download from a local server.

Usage:
    python scripts/smoke_test_wheel.py [path/to/reliadl-*.whl]

Without an argument the wheel is built first. Dependencies are installed with
plain pip, so the usual PIP_* environment variables apply.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import venv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
CHUNK = 1024 * 1024
PAYLOAD = os.urandom(3 * CHUNK + 1234)  # several chunks and a short tail

# Runs inside the new environment, where only the installed wheel is importable.
INSTALLED_CHECKS = """
import sys
from importlib.metadata import requires, version
from importlib.resources import files
from pathlib import Path

import reliadl
from reliadl.download_engine import DownloadEngine

location = Path(reliadl.__file__).resolve()
assert Path(sys.prefix).resolve() in location.parents, f"imported {location}, not the installed wheel"
assert reliadl.__version__ == version("reliadl"), (reliadl.__version__, version("reliadl"))
assert any(r.startswith("httpx") and "extra ==" not in r for r in requires("reliadl")), "METADATA lacks httpx"
assert files("reliadl").joinpath("default_config.yaml").is_file(), "default_config.yaml was not shipped"
print(version("reliadl"))
"""


class _RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ranges_served: list[str] = []

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_HEAD(self) -> None:
        self._reply(body=False)

    def do_GET(self) -> None:
        self._reply(body=True)

    def _reply(self, body: bool) -> None:
        requested = self.headers.get("Range")
        data = PAYLOAD
        if requested:
            first, _, last = requested.split("=", 1)[1].partition("-")
            start, end = int(first), min(int(last or len(PAYLOAD) - 1), len(PAYLOAD) - 1)
            data = PAYLOAD[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(PAYLOAD)}")
            if body:
                self.ranges_served.append(requested)
        else:
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", '"smoke"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.wfile.write(data)


def _run(command: list[str], cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        raise SystemExit(f"FAILED: {' '.join(command)}\n{result.stdout}{result.stderr}")
    return result.stdout


def _build_wheel(work: Path, env: dict[str, str]) -> Path:
    # Build from a copy: a stale build/ directory in the checkout would otherwise
    # be swept into the wheel and could hide a file the package no longer ships.
    source = work / "source"
    shutil.copytree(
        REPO_ROOT,
        source,
        ignore=shutil.ignore_patterns(".*", "build", "dist", "*.egg-info", "__pycache__", "venv", "env"),
    )
    out = work / "wheel"
    _run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(out), str(source)], work, env)
    return next(out.glob("reliadl-*.whl"))


def _download_through(cli: str, work: Path, env: dict[str, str]) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        output = work / "payload.bin"
        url = f"http://127.0.0.1:{server.server_address[1]}/payload.bin"
        _run(
            [cli, "download", "--url", url, "--output", str(output), "--chunk-size", "1MB",
             "--expected-hash", hashlib.sha256(PAYLOAD).hexdigest()],
            work,
            env,
        )  # fmt: skip
    finally:
        server.shutdown()
        server.server_close()
    if output.read_bytes() != PAYLOAD:
        raise SystemExit("FAILED: downloaded file differs from what the server holds")
    if len(set(_RangeHandler.ranges_served)) < 2:
        raise SystemExit(f"FAILED: expected a multi-range download, saw {_RangeHandler.ranges_served}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke-test a ReliaDL wheel")
    parser.add_argument("wheel", nargs="?", type=Path, help="wheel to test (default: build one)")
    args = parser.parse_args(argv)

    # Anything that could point the new interpreter back at the checkout, change
    # the engine's configuration or proxy the loopback download is removed.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("RELIADL_") and key not in ("PYTHONPATH", "PYTHONHOME")
    }
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"

    with tempfile.TemporaryDirectory(prefix="reliadl-smoke-") as tmp:
        work = Path(tmp).resolve()
        wheel = args.wheel.resolve() if args.wheel else _build_wheel(work, env)
        environment = work / "venv"
        venv.create(environment, with_pip=True)
        scripts = environment / ("Scripts" if os.name == "nt" else "bin")
        python = str(scripts / ("python.exe" if os.name == "nt" else "python"))
        cli = str(scripts / ("reliadl.exe" if os.name == "nt" else "reliadl"))

        _run([python, "-m", "pip", "install", str(wheel)], work, env)
        version = _run([python, "-c", INSTALLED_CHECKS], work, env).strip()
        reported = _run([cli, "--version"], work, env).strip()
        if reported != f"reliadl {version}":
            raise SystemExit(f"FAILED: --version printed {reported!r}, wheel is {version}")
        _download_through(cli, work, env)

    print(f"OK: {wheel.name} installs, reports {version} and completes a ranged download")
    return 0


if __name__ == "__main__":
    sys.exit(main())
